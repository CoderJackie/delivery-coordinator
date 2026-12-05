"""执行器：版本/非交互参数探测、命令构建、阻塞分类。

不自动登录、不注入全权限跳过确认、不调用 login/auth/install。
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


def probe(cfg: dict, executor: str) -> dict:
    """先核本机版本和支持的非交互参数，再决定是否真的派单。

    登录态刻意标 unknown：工具不自动登录，也不通过文字猜测账号状态，
    真正的登录可用性由一次真实试单的退出码/输出证明。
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
    return info


def build_argv(cfg: dict, executor: str, prompt: str) -> tuple[list[str], bool]:
    """构造非交互命令。

    argv      : 常规位置参数（codebuddy：`-p --output-format json ... <prompt>`）
    attached  : 提示词绑在 print 参数上（agy 1.5.25：`--print=<prompt>`），
                避免 --print 把后面的 --output-format 误当成提示词。
    stdin     : 提示词走 stdin。
    """
    spec = cfg["executors"][executor]
    head: list[str] = [str(spec["command"])] + [str(x) for x in spec.get("base_args", [])]
    fmt: list[str] = [str(spec["output_format_flag"]), str(spec["output_format"])]
    flags: list[str] = [str(x) for x in spec.get("extra_args", [])]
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
