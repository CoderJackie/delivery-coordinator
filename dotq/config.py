"""配置加载与安全护栏。

原则：所有目录、仓库、分支、账号都由参数/配置传入，代码里不硬编码任何
用户的目录、项目或账号。默认值只用通用位置（用户主目录下的 .dotq）。
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

DEFAULT_CONFIG: dict = {
    "state_dir": None,  # None -> 环境变量 DOTQ_STATE_DIR 或 ~/.dotq
    "executors": {
        "codebuddy": {
            "command": "codebuddy",
            "base_args": [],
            "version_args": ["--version"],
            "help_args": ["--help"],
            "print_flag": "-p",
            "output_format_flag": "--output-format",
            "output_format": "json",
            "extra_args": ["--max-turns", "1", "--no-session-persistence"],
            "prompt_via": "argv",  # argv | stdin | attached
            "model": None,
            "fallback_model": None,
            "model_flag": "--model",
            # codebuddy 原生支持过载时在同一次 CLI 执行内自动切换，不需要工具重跑。
            "fallback_model_flag": "--fallback-model",
            "supports_fallback_model": True,
            "models_command": [],      # 模型 ID 从 --help 的 --model 行解析
            "quota_command": [],
            # 思考等级只按单指定（submit --effort，可不填），没有执行器级默认值。
            # codebuddy --help 列出 6 档（含 minimal）。
            "effort_flag": "--effort",
            "supported_efforts": ["minimal", "low", "medium", "high", "xhigh", "max"],
        },
        "agy": {
            "command": "agy",
            "base_args": [],
            "version_args": ["--version"],
            "help_args": ["--help"],
            "print_flag": "--print",
            "output_format_flag": "--output-format",
            "output_format": "json",
            # agy 1.5.25 起 --print 会把紧跟的下一个参数当提示词吞掉，
            # 所以默认用 --print=<prompt> 附加式；旧版可改回 "argv"。
            "extra_args": [],
            "prompt_via": "attached",
            "model": None,
            "fallback_model": None,
            "model_flag": "--model",
            "fallback_model_flag": None,   # agy 没有 --fallback-model
            "supports_fallback_model": False,
            "models_command": ["models"], # agy models：列出当前账号可用模型
            "quota_command": ["usage"],   # agy usage：按模型族给出剩余额度
            # agy 1.5.25 --help 只有 5 档，没有 minimal；按单传 minimal 会标为不支持。
            "effort_flag": "--effort",
            "supported_efforts": ["low", "medium", "high", "xhigh", "max"],
        },
    },
    "models": {
        # 模型限量处理策略。默认绝不因为 CLI 失败而自动重跑代码任务。
        "auto_switch_on_model_quota": False,
        "fallback_models": [],
        "max_auto_switches": 1,
        "quota_low_threshold_pct": 20,
        "known_models": [],               # 可选：用于校验 --model 与解析「建议切换的模型」
        "model_quota_patterns": [
            r"model\s+(?:quota|limit|capacity|usage).{0,50}(?:exceeded|reached|depleted|exhausted|full)",
            r"(?:quota|limit|usage).{0,40}(?:for|of|on)\s+(?:the\s+)?model",
            r"(?:switch|change|try|use).{0,30}(?:another|a different|other|different)\s+model",
            r"please\s+switch\s+(?:to\s+another\s+)?model",
            r"model\s+.{0,20}(?:unavailable|overloaded|at capacity)",
            r"请(?:切换|更换|改用)(?:其他|别的)?模型",
            r"切换模型",
        ],
        "suggested_model_patterns": [
            r"(?:switch to|change to|fallback to|try|use|切换到|改用|换成|使用)\s*"
            r"(?:model\s*)?([a-z0-9][A-Za-z0-9._-]{2,60})",
        ],
    },
    "notify": {
        # null = 未配置已确认入口，只进本地待发送队列；file/http/exec 为可配置适配器
        "adapter": "null",
        "auto_send": True,
        "http": {
            "url": None,          # 必须由 Dot 明确提供，工具不猜测、不伪造
            "method": "POST",
            "headers": {},
            "timeout": 10,
            # 只有显式打开，才把对端返回的 X-Dot-Ack 视为「Dot 已收到」
            "trust_ack_header": False,
        },
        "file": {"outbox_dir": None},   # None -> <state_dir>/outbox
        "exec": {"command": None, "args": []},
        # GitHub 私有 PR 评论适配器：默认全部为空，未配置时只留待发送回执。
        # 绝不把 Token 写进配置文件（会被提交进 Git），只从已授权的登录/环境读取。
        "github_pr": {
            "api_base_url": "https://api.github.com",
            "owner": None,
            "repo": None,
            "pr_number": None,
            "comment_prefix": "[DOT-JOB-RESULT v1]",
            "auth": {
                # token_file 只填凭据文件的路径（支持 ~ 与环境变量），内容只在内存读取。
                "method": "git_credential",   # token_file | gh_cli | git_credential | env | command
                "token_file": None,
                "gh_command": "gh",
                "env_var": "DOTQ_GITHUB_TOKEN",
                "command": None,
                "command_args": [],
                "git_remote": "https://github.com",
                "sender_login": None,          # 无法调用 /user 时显式指定发送账号
            },
            "timeout": 15,
            "per_page": 100,
            "max_scan_pages": 10,
            "precheck": True,
        },
    },
    "limits": {
        "heartbeat_sec": 15,
        "lease_grace_sec": 120,
        "max_log_bytes": 262144,
        "default_timeout_sec": 1800,
        "git_timeout_sec": 30,
    },
}

VALID_ADAPTERS = {"null", "file", "http", "exec", "github-pr-comment"}
ADAPTER_ALIASES = {"github_pr_comment": "github-pr-comment", "github-pr": "github-pr-comment"}

# 明确的「全权限跳过确认」类参数：工具自身绝不注入，配置里出现也直接拒绝。
FORBIDDEN_FLAGS = {
    "-y",
    "--dangerously-skip-permissions",
    "--dangerously-load-development-channels",
}
FORBIDDEN_PERMISSION_MODES = {"bypassPermissions"}
FORBIDDEN_SUBCOMMANDS = {"login", "auth", "install", "update", "daemon", "serve"}


class ConfigError(ValueError):
    pass


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def assert_safe_argv(argv: list[str]) -> None:
    """拒绝全权限跳过确认、登录/安装类子命令。"""
    for i, a in enumerate(argv):
        if a in FORBIDDEN_FLAGS:
            raise ConfigError("拒绝执行：配置了全权限跳过确认参数 %s" % a)
        if a in FORBIDDEN_SUBCOMMANDS and i > 0:
            raise ConfigError("拒绝执行：不允许自动调用 CLI 子命令 %s（不自动登录/安装）" % a)
        if a == "--permission-mode" and i + 1 < len(argv):
            if argv[i + 1] in FORBIDDEN_PERMISSION_MODES:
                raise ConfigError("拒绝执行：--permission-mode bypassPermissions 属于全权限跳过")
        if a.startswith("--permission-mode=") and a.split("=", 1)[1] in FORBIDDEN_PERMISSION_MODES:
            raise ConfigError("拒绝执行：--permission-mode bypassPermissions 属于全权限跳过")
        if a == "--settings" and i + 1 < len(argv) and "bypassPermissions" in str(argv[i + 1]):
            raise ConfigError("拒绝执行：settings 中不得包含 bypassPermissions")


def load_config(path: str | None = None, state_dir: str | None = None) -> dict:
    p = path or os.environ.get("DOTQ_CONFIG")
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if p:
        fp = Path(p).expanduser()
        if not fp.is_file():
            raise ConfigError("配置文件不存在：%s" % fp)
        try:
            over = json.loads(fp.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ConfigError("配置文件不是合法 JSON：%s" % e) from e
        if not isinstance(over, dict):
            raise ConfigError("配置文件顶层必须是 JSON 对象")
        cfg = _deep_merge(cfg, over)

    sd = state_dir or cfg.get("state_dir") or os.environ.get("DOTQ_STATE_DIR") or str(Path.home() / ".dotq")
    cfg["state_dir"] = str(Path(sd).expanduser().resolve())

    # 校验
    cfg["notify"]["adapter"] = ADAPTER_ALIASES.get(
        cfg["notify"]["adapter"], cfg["notify"]["adapter"]
    )
    if cfg["notify"]["adapter"] not in VALID_ADAPTERS:
        raise ConfigError("notify.adapter 必须是 %s 之一" % sorted(VALID_ADAPTERS))
    if cfg["notify"]["adapter"] == "github-pr-comment":
        gp = cfg["notify"]["github_pr"]
        # Token 绝不落配置文件（会进 Git），也绝不落任务/日志。
        for section in (gp, gp.get("auth", {})):
            for k in section:
                if k.lower() in {"token", "secret", "password", "api_key", "apikey", "credential"}:
                    raise ConfigError(
                        "github_pr 配置里不允许出现 %s；请用 auth.method 复用已授权登录或环境变量" % k
                    )
        valid_methods = {"token_file", "gh_cli", "git_credential", "env", "command"}
        if gp["auth"].get("method") not in valid_methods:
            raise ConfigError("github_pr.auth.method 只支持 %s" % "/".join(sorted(valid_methods)))
        if gp["auth"].get("method") == "token_file" and not gp["auth"].get("token_file"):
            raise ConfigError(
                "auth.method=token_file 需要 auth.token_file 指定凭据文件路径（不是 Token 明文）"
            )
        # owner/repo/pr_number 允许为空：此时只保留待发送回执，不默认发到任何仓库。
        if gp.get("pr_number") is not None:
            try:
                int(gp["pr_number"])
            except (TypeError, ValueError) as e:
                raise ConfigError("github_pr.pr_number 必须是整数") from e
    m = cfg["models"]
    for key in ("fallback_models", "known_models", "model_quota_patterns",
                "suggested_model_patterns"):
        if not isinstance(m.get(key, []), list):
            raise ConfigError("models.%s 必须是列表" % key)
    if not isinstance(m.get("auto_switch_on_model_quota", False), bool):
        raise ConfigError("models.auto_switch_on_model_quota 必须是布尔值")
    try:
        if int(m.get("max_auto_switches", 1)) < 0:
            raise ConfigError("models.max_auto_switches 不能为负数")
    except (TypeError, ValueError) as e:
        raise ConfigError("models.max_auto_switches 必须是整数") from e
    if cfg["notify"]["adapter"] == "http":
        url = cfg["notify"]["http"].get("url")
        if not url or not str(url).startswith(("http://", "https://")):
            raise ConfigError(
                "http 适配器需要 Dot 明确提供的 notify.http.url；"
                "未确认通知入口时请改用 null（本地待发送队列）或 file（本地模拟）"
            )
    if cfg["notify"]["adapter"] == "exec" and not cfg["notify"]["exec"].get("command"):
        raise ConfigError("exec 适配器需要 notify.exec.command")
    if not cfg["notify"]["file"].get("outbox_dir"):
        cfg["notify"]["file"]["outbox_dir"] = str(Path(cfg["state_dir"]) / "outbox")

    for name, spec in cfg["executors"].items():
        if not spec.get("command"):
            raise ConfigError("执行器 %s 缺少 command" % name)
        if spec.get("effort") is not None:
            # 不静默忽略旧配置：思考等级改为「按单指定、可不填」，隐藏默认会造成
            # 「请求的等级」和「实际确认的等级」对不上。
            raise ConfigError(
                "executors.%s.effort 已废弃：思考等级只按单用 submit --effort 指定（可不填）；"
                "请删除该默认档位，避免工具悄悄给没填的单注入参数" % name
            )
        if spec.get("prompt_via", "argv") not in ("argv", "stdin", "attached"):
            raise ConfigError(
                "执行器 %s 的 prompt_via 必须是 argv / stdin / attached 之一" % name
            )
        se = spec.get("supported_efforts")
        if se is not None:
            if not isinstance(se, list) or not all(
                isinstance(x, str) and x.strip() for x in se
            ):
                raise ConfigError("执行器 %s 的 supported_efforts 必须是字符串列表" % name)
            spec["supported_efforts"] = [str(x).strip().lower() for x in se]
        assert_safe_argv(
            [spec["command"]] + list(spec.get("base_args", [])) + list(spec.get("extra_args", []))
        )
    return cfg
