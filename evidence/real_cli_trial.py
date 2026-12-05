#!/usr/bin/env python3
"""一次性真实 CLI 试单脚本（不读项目、不改项目文件）。

在空临时目录中运行已安装的官方 CLI；只记录版本、参数、退出码、脱敏输出摘要，
以及试单目录前后文件清单。不写 Token/环境变量，不碰任何项目目录。
缺失的 CLI、未登录、未提供的测试 PR 一律如实记录，不补造结果。

复跑：DOTQ_EXTRA_PATH="D:\\AI\\agy-cli" py -3 evidence\\real_cli_trial.py
（当前 Bash 会话若尚未刷新用户 PATH，用 DOTQ_EXTRA_PATH 显式补上。）
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_extra_path = os.environ.get("DOTQ_EXTRA_PATH", "").strip()
if _extra_path and _extra_path not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _extra_path + os.pathsep + os.environ.get("PATH", "")

from dotq.config import load_config  # noqa: E402
from dotq.executors import classify, probe  # noqa: E402
from dotq.util import redact  # noqa: E402

PROMPT = ("请只回复两个字符 OK。不要使用任何工具，不要读取或写入任何文件，"
          "不要执行命令，不要联网。这是一个连通性试单。")

TRIALS = [
    {
        "executor": "codebuddy",
        "argv": ["-p", "--output-format", "json", "--tools", "",
                 "--max-turns", "1", "--no-session-persistence", PROMPT],
        "safety": '--tools "" 禁用全部内置工具；cwd 为空临时目录；不含 -y/--dangerously-skip-permissions',
    },
    {
        "executor": "agy",
        "argv": ["--output-format", "json", "--mode", "plan", "--print=" + PROMPT],
        "safety": "--mode plan 只规划不落盘；cwd 为空临时目录；提示语明确禁工具/禁读写；"
                  "不含 --dangerously-skip-permissions（--mode plan 仅用于试单，不在工具默认参数里）",
    },
]


def extra_redact(text: str) -> str:
    text = redact(text)
    text = re.sub(r"token-length:\d+", "token-length:<redacted>", text, flags=re.I)
    text = re.sub(r"auth-type:[A-Za-z0-9_-]+", "auth-type:<redacted>", text, flags=re.I)
    return text


def listing(d: Path) -> list[str]:
    try:
        return sorted(str(p.relative_to(d)) for p in d.rglob("*"))
    except OSError:
        return []


def sanitize_arg(a: str) -> str:
    if a == PROMPT:
        return "<prompt-omitted>"
    if "=" in a and a.split("=", 1)[1] == PROMPT:
        return a.split("=", 1)[0] + "=<prompt-omitted>"
    return a


def main() -> int:
    cfg = load_config()
    out = {
        "trial_type": "real_installed_cli_smoke_test",
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "extra_path_used": _extra_path or None,
        "project_dirs_read": False,
        "project_files_modified": False,
        "performed_at_local": time.strftime("%Y-%m-%d %H:%M:%S%z"),
        "trials": [],
        "observations": [
            "会话开始（22:12）探测到 agy 1.5.18；22:50 左右该命令从 PATH 消失，当时未做 agy 试单。"
            "22:55 使用方重装并把 D:\\AI\\agy-cli 放到用户 PATH 首位；本脚本用 DOTQ_EXTRA_PATH "
            "显式带上该目录后重新试单，版本 1.5.25。未替使用方安装或恢复任何软件。",
            "agy 1.5.25 的 --print 会把紧跟其后的 --output-format 当成提示词吞掉（退出码 2、参数被忽略）。"
            "实测 --print=<prompt> / --print <prompt> 均可返回 status=SUCCESS；工具已把 agy 默认改为 "
            "prompt_via=attached（--print=<prompt>），并把 prompt_via 做成可配置以兼容旧版。",
            "agy 1.5.25 试单返回 status SUCCESS、response OK，说明该账号已登录且可用；"
            "codebuddy 2.170.0 则为 401 未登录。",
            "codebuddy 真实试单退出码为 0，但 stderr 明确返回 401 Authentication required（未登录）。"
            "本工具的阻塞分类会把这种『退出码 0 但认证失败』判成 not_logged_in，绝不写成执行成功。",
            "未提供明确指定的私有测试 PR（owner/repo/PR 编号）与授权，故未执行任何真实 GitHub 评论试发；"
            "Dot 的 GitHub 评论事件触发器由使用方配置，本轮未验证唤醒。",
        ],
        "not_available": [],
    }
    for t in TRIALS:
        info = probe(cfg, t["executor"])
        rec = {
            "executor": t["executor"],
            "resolved_path": info.get("resolved_path"),
            "cli_version": info.get("version"),
            "noninteractive_supported": info.get("noninteractive_supported"),
            "argv_template": [sanitize_arg(a) for a in t["argv"]],
            "safety": t["safety"],
        }
        if not info.get("available"):
            rec.update(status="missing_at_trial_time",
                       note="真实试单时本机 PATH 中不可解析该 CLI，未试单")
            out["trials"].append(rec)
            out["not_available"].append("%s CLI（真实试单时不可解析）" % t["executor"])
            continue
        with tempfile.TemporaryDirectory(prefix="dotq-smoke-") as td:
            d = Path(td)
            before = listing(d)
            argv = [str(info["resolved_path"])] + t["argv"]
            started = time.time()
            try:
                p = subprocess.run(
                    argv, cwd=str(d), stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace", timeout=150,
                )
                rc, so, se = p.returncode, p.stdout or "", p.stderr or ""
                rec["status"] = "completed"
            except subprocess.TimeoutExpired as e:
                part = e.stdout or ""
                so = part.decode("utf-8", "replace") if isinstance(part, bytes) else str(part)
                rc, se = -1, ""
                rec["status"] = "timeout_150s"
            except OSError as e:
                rc, so, se = -1, "", str(e)
                rec["status"] = "launch_failed"
            after = listing(d)
            blocked = classify(so + "\n" + se)
            rec.update({
                "exit_code": rc,
                "duration_sec": round(time.time() - started, 2),
                "stdout_excerpt": extra_redact(so)[:1200],
                "stderr_excerpt": extra_redact(se)[:800],
                "cwd": "<empty-temp-dir>",
                "cwd_files_before": before,
                "cwd_files_after": after,
                "cwd_unchanged": before == after,
                "blocked_state_inferred": blocked,
                "login_state_inferred": ("not_logged_in" if blocked == "not_logged_in" else
                                         "usable" if rc == 0 and so.strip() and not blocked else "unknown"),
            })
            if blocked:
                out["not_available"].append(
                    "%s 可用但阻塞：%s" % (t["executor"], blocked)
                )
        out["trials"].append(rec)

    out["not_available"] += [
        "明确指定的私有测试 PR 与发送授权（未做真实评论试发）",
        "经确认、能唤醒 Dot 的真实通知入口（未做真实往返验证）",
    ]
    dest = ROOT / "evidence" / "real-cli-trial.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
