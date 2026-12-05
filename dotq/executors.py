"""执行器：版本/非交互参数探测、模型清单、命令构建、阻塞分类。

不自动登录、不注入全权限跳过确认、不调用 login/auth/install。
模型限量单独归为 model_quota_exceeded，便于「换模型」而不是「盲目重跑」。
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from .config import ConfigError, assert_safe_argv
from .util import redact, short_reason

# 顺序敏感：先判认证，再判额度，最后判权限。
BLOCK_PATTERNS: dict[str, list[str]] = {
    "not_logged_in": [
        r"not logged in", r"please (?:log|sign) in", r"log ?in (?:first|required)",
        r"unauthori[sz]ed", r"\b401\b", r"authentication (?:required|failed)",
        r"invalid (?:api )?key", r"session expired", r"未登录", r"请先登录", r"登录已过期",
        r"凭据无效", r"账号未登录",
    ],
    "quota_exceeded": [
        r"quota", r"rate.?limit", r"\b429\b", r"insufficient (?:credits|quota|balance)",
        r"out of credits", r"usage limit", r"credit balance", r"no remaining",
        r"额度不足", r"余额不足", r"配额", r"用量超限",
    ],
    "permission_denied": [
        r"permission denied", r"\b403\b", r"eacces", r"not permitted", r"forbidden",
        r"tool .{0,30}not allowed", r"权限不足", r"没有权限", r"无权限",
    ],
}
BLOCK_ORDER = ("not_logged_in", "quota_exceeded", "permission_denied")
_COMPILED = {k: [re.compile(p, re.I) for p in v] for k, v in BLOCK_PATTERNS.items()}

# 「某个模型限量」与「账号整体额度不足」是两回事。默认关键词可在配置里覆盖，
# 绝不臆造某个 CLI 的确切报错文本；识别不到就按普通额度不足处理。
DEFAULT_MODEL_QUOTA_PATTERNS = [
    r"model\s+(?:quota|limit|capacity|usage).{0,50}(?:exceeded|reached|depleted|exhausted|full)",
    r"(?:quota|limit|usage).{0,40}(?:for|of|on)\s+(?:the\s+)?model",
    r"(?:switch|change|try|use).{0,30}(?:another|a different|other|different)\s+model",
    r"please\s+switch\s+(?:to\s+another\s+)?model",
    r"model\s+.{0,20}(?:unavailable|overloaded|at capacity)",
    r"(?:模型|该模型).{0,20}(?:额度|用量|配额|限量|次数).{0,20}(?:不足|用尽|已达|耗尽|超限|用完)",
    r"请(?:切换|更换|改用)(?:其他|别的)?模型",
    r"切换模型",
]
DEFAULT_SUGGEST_PATTERNS = [
    r"(?:switch to|change to|fallback to|try|use|切换到|改用|换成|使用)\s*"
    r"(?:model\s*)?([A-Za-z0-9][A-Za-z0-9._-]{2,60})",
]


def classify(text: str) -> str | None:
    """从 CLI 输出识别阻塞类别。只回传类别码，不回传原始文本。"""
    if not text:
        return None
    sample = redact(text)
    for kind in BLOCK_ORDER:
        for pat in _COMPILED[kind]:
            if pat.search(sample):
                return kind
    return None


def classify_detail(text: str, cfg: dict, known_models=()) -> tuple[str | None, str | None]:
    """返回 (阻塞类别, 建议切换到的模型 ID)。

    基础认证/权限问题优先；模型限量比账号级 quota_exceeded 更具体，单独成态。
    建议模型只在命中已知模型清单时才给出，绝不猜测或编造 ID。
    """
    base = classify(text)
    if base in ("not_logged_in", "permission_denied"):
        return base, None
    m = cfg.get("models", {})
    pats = [re.compile(p, re.I) for p in
            (m.get("model_quota_patterns") or DEFAULT_MODEL_QUOTA_PATTERNS)]
    clean = redact(text or "")
    if any(p.search(clean) for p in pats):
        return "model_quota_exceeded", _suggest_model(clean, cfg, known_models)
    return base, None


def _suggest_model(text: str, cfg: dict, known_models) -> str | None:
    known = {str(x).strip().lower() for x in (known_models or ()) if x}
    if not known:
        return None
    pats = [re.compile(p, re.I) for p in
            ((cfg.get("models", {}).get("suggested_model_patterns")) or DEFAULT_SUGGEST_PATTERNS)]
    for pat in pats:
        for m in pat.finditer(text or ""):
            cand = m.group(1).strip().rstrip(".,;:)\"'").lower()
            if cand in known:
                return cand
    return None


def _parse_help_models(help_text: str) -> list[str]:
    """从 `--model <id> ... (id1, id2, ...)` 形态的帮助文本里抽取模型 ID。"""
    m = re.search(r"--model[^\n]*?\(([^)]+)\)", help_text or "", re.I)
    if not m:
        return []
    return [x for x in (s.strip() for s in m.group(1).split(","))
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,60}", x)]


def _parse_help_efforts(help_text: str) -> list[str]:
    """从 --effort 帮助行的括号清单里抽取档位。

    两种真实形态：
      codebuddy: `--effort <level>  Reasoning effort level (minimal, low, ... max)`
      agy:      `--effort          Reasoning effort ... (low|medium|high|xhigh|max)`
    解析不到就返回空列表，绝不臆造档位。
    """
    for line in (help_text or "").splitlines():
        if "--effort" not in line:
            continue
        m = re.search(r"\(([^)]+)\)", line)
        if not m:
            continue
        vals = [x.strip().lower() for x in re.split(r"[,|/]", m.group(1))]
        out = [v for v in vals if re.fullmatch(r"[a-z][a-z0-9_-]{0,20}", v)]
        if out:
            return out
    return []


def parse_quota(text: str) -> list[dict]:
    """解析 agy usage 的制表符输出：族 / 窗口 / 剩余百分比 / 重置时间。"""
    out: list[dict] = []
    for line in (text or "").splitlines():
        cols = [c.strip() for c in line.split("\t")]
        if len(cols) < 3 or not re.fullmatch(r"\d+(?:\.\d+)?%", cols[2]):
            continue
        out.append({
            "group": cols[0],
            "window": cols[1],
            "remaining_pct": float(cols[2].rstrip("%")),
            "resets_at": cols[3] if len(cols) > 3 else None,
        })
    return out


def _run_capture(resolved: str, args: list[str], timeout: int = 20) -> str:
    try:
        assert_safe_argv([resolved] + args)
        p = subprocess.run(
            [resolved] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        return p.stdout or ""
    except Exception:
        return ""


def probe(cfg: dict, executor: str, with_models: bool = False) -> dict:
    """先核本机版本和支持的非交互参数，再决定是否真的派单。

    登录态刻意标 unknown：工具不自动登录，也不通过文字猜测账号状态。
    with_models=True 才额外跑只读的 models/usage 子命令，避免每次执行都联网。
    """
    spec = cfg["executors"].get(executor)
    if not spec:
        return {"executor": executor, "available": False, "error": "executor_not_configured"}
    cmd = str(spec["command"])
    resolved = shutil.which(cmd)
    if not resolved and Path(cmd).is_file():
        resolved = str(Path(cmd).resolve())
    info: dict = {
        "executor": executor,
        "command": cmd,
        "resolved_path": resolved,
        "available": bool(resolved),
        "login_state": "unknown_not_probed_by_design",
        "available_models": [],
        "available_efforts": [],
        "quota": [],
    }
    if not resolved:
        info["error"] = "command_not_found"
        return info
    prefix = [resolved] + [str(x) for x in spec.get("base_args", [])]
    try:
        p = subprocess.run(
            prefix + [str(x) for x in spec.get("version_args", ["--version"])],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", timeout=20,
        )
        info["version"] = (p.stdout or "").strip().splitlines()[0] if (p.stdout or "").strip() else ""
        info["version_rc"] = p.returncode
    except Exception as e:
        info["version"] = ""
        info["version_rc"] = -1
        info["version_error"] = short_reason(str(e))
    try:
        h = subprocess.run(
            prefix + [str(x) for x in spec.get("help_args", ["--help"])],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", timeout=20,
        )
        help_text = h.stdout or ""
    except Exception:
        help_text = ""
    info["print_flag_supported"] = str(spec.get("print_flag")) in help_text
    info["output_format_supported"] = str(spec.get("output_format_flag")) in help_text
    info["noninteractive_supported"] = bool(
        info["print_flag_supported"] and info["output_format_supported"]
    )
    info["available_models"] = _parse_help_models(help_text)
    eff_flag = str(spec.get("effort_flag") or "--effort")
    info["available_efforts"] = _parse_help_efforts(help_text)
    info["effort_flag_supported"] = eff_flag in help_text
    fb_flag = str(spec.get("fallback_model_flag") or "")
    info["supports_fallback_model"] = bool(
        spec.get("supports_fallback_model") and fb_flag and fb_flag in help_text
    )
    if with_models:
        mc = [str(x) for x in (spec.get("models_command") or [])]
        if mc:
            raw = _run_capture(resolved, mc)
            # agy models 的真实条目是 `id<TAB>名称`；"Fetching ..." 之类的提示行
            # 没有制表符，必须跳过，否则会被误当成模型 ID。
            def valid(tok: str) -> bool:
                return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,60}", tok))

            ids = [ln.split("\t", 1)[0].strip() for ln in raw.splitlines() if "\t" in ln]
            ids = [t for t in ids if valid(t)]
            if not ids:  # 兼容纯空格分隔的清单
                ids = [t for t in (ln.strip().split(" ")[0] for ln in raw.splitlines())
                       if valid(t)]
            if ids:
                info["available_models"] = ids
        qc = [str(x) for x in (spec.get("quota_command") or [])]
        if qc:
            info["quota"] = parse_quota(_run_capture(resolved, qc))
    return info


def _strip_effort(extra: list[str], flag: str) -> list[str]:
    """去掉 extra_args 里旧式手写的 --effort，避免与一等公民参数重复注入。"""
    out: list[str] = []
    i = 0
    while i < len(extra):
        a = str(extra[i])
        if a == flag:
            i += 1
            if i < len(extra) and not str(extra[i]).startswith("-"):
                i += 1  # 跳过它紧跟的取值
            continue
        if a.startswith(flag + "="):
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def build_argv(cfg: dict, executor: str, prompt: str,
               model: str | None = None,
               fallback_model: str | None = None,
               effort: str | None = None) -> tuple[list[str], bool]:
    """构造非交互命令。

    按单 model / fallback_model / effort 覆盖执行器配置里的默认值。
    `--fallback-model` 只对声明了 supports_fallback_model 的执行器注入：
    切换发生在同一次 CLI 执行内部，不是工具重跑任务。
    """
    spec = cfg["executors"][executor]
    head: list[str] = [str(spec["command"])] + [str(x) for x in spec.get("base_args", [])]
    fmt: list[str] = [str(spec["output_format_flag"]), str(spec["output_format"])]
    eff_flag_cfg = spec.get("effort_flag", "--effort")
    eff_flag = str(eff_flag_cfg) if eff_flag_cfg else ""
    flags: list[str] = _strip_effort(
        [str(x) for x in spec.get("extra_args", [])], eff_flag or "--effort"
    )
    chosen = model if model is not None else spec.get("model")
    if chosen:
        flags += [str(spec.get("model_flag") or "--model"), str(chosen)]
    fb = fallback_model if fallback_model is not None else spec.get("fallback_model")
    if fb and spec.get("supports_fallback_model") and spec.get("fallback_model_flag"):
        flags += [str(spec["fallback_model_flag"]), str(fb)]
    chosen_effort = effort if effort is not None else spec.get("effort")
    if chosen_effort:
        if not eff_flag:
            raise ConfigError("执行器 %s 未声明 effort_flag，无法传思考等级" % executor)
        flags += [eff_flag, str(chosen_effort)]
    via = spec.get("prompt_via", "argv")
    via_stdin = via == "stdin"
    if via == "attached":
        argv = head + fmt + flags + [str(spec["print_flag"]) + "=" + prompt]
    elif via == "stdin":
        argv = head + [str(spec["print_flag"])] + fmt + flags
    else:
        argv = head + [str(spec["print_flag"])] + fmt + flags + [prompt]
    try:
        assert_safe_argv(argv)
    except ConfigError as e:
        raise ConfigError("[%s] %s" % (executor, e)) from e
    return argv, via_stdin


def build_prompt(task: dict) -> str:
    """派单正文只传给 CLI，不写进回执/通知。"""
    import json
    delivery = json.loads(task["delivery_json"]) if isinstance(task["delivery_json"], str) else task["delivery_json"]
    return (
        "任务说明：\n%s\n\n"
        "工作上下文：\n"
        "- 目标分支：%s\n"
        "- 起点 SHA：%s\n"
        "- 当前工作树：%s\n"
        "- 交付要求：%s\n\n"
        "硬性边界：不要自动合并 main，不要部署 TEST，不要改动测试数据；"
        "不要执行登录或安装操作；只在当前工作树内完成约定范围。\n"
    ) % (
        task["spec"], task["branch"], task["base_sha"], task["worktree"],
        json.dumps(delivery, ensure_ascii=False, sort_keys=True),
    )
