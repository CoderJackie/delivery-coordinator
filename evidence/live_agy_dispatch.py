#!/usr/bin/env python3
"""工具链路级真实 agy 试单：由 dotq 自己组装非交互命令并调用真实 CLI。

- 只在一个全新的临时 Git 仓库/worktree 中进行，不读任何项目目录。
- --mode plan（只规划不落盘）+ 无害提示词；前后核对 worktree 文件清单。
- 按单 --effort low，验证「请求的等级 / 实际确认的等级」在工具→真实 CLI 的链路上分开记录。
- 再按单 --effort minimal（agy 1.5.25 原生无此档），验证明确显示「不支持」且不调用 CLI。
- notify.adapter=null，不发送任何外部通知。
- 复跑：DOTQ_EXTRA_PATH="D:\\AI\\agy-cli" py -3 evidence\\live_agy_dispatch.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_extra = os.environ.get("DOTQ_EXTRA_PATH", "").strip()
if _extra and _extra not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _extra + os.pathsep + os.environ.get("PATH", "")

from dotq.cli import main as cli_main  # noqa: E402
from dotq.util import redact  # noqa: E402


def run(args, cwd=None):
    p = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError("%s -> %s" % (args, p.stderr))
    return (p.stdout or "").strip()


def files(d: Path) -> list[str]:
    return sorted(str(p.relative_to(d)) for p in d.rglob("*") if ".git" not in p.parts)


def main() -> int:
    td = Path(tempfile.mkdtemp(prefix="dotq-live-agy-"))
    repo, wt = td / "repo", td / "wt"
    repo.mkdir()
    run(["git", "init", "-q"], str(repo))
    run(["git", "-C", str(repo), "config", "user.name", "dotq-live-test"])
    run(["git", "-C", str(repo), "config", "user.email", "dotq-live@example.invalid"])
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    run(["git", "-C", str(repo), "add", "."])
    run(["git", "-C", str(repo), "commit", "-q", "-m", "init"])
    sha = run(["git", "-C", str(repo), "rev-parse", "HEAD"])
    run(["git", "-C", str(repo), "worktree", "add", "--detach", str(wt), sha])

    cfg = {
        "state_dir": str(td / "state"),
        "executors": {
            "agy": {
                "command": "agy",
                "base_args": [],
                "version_args": ["--version"],
                "help_args": ["--help"],
                "print_flag": "--print",
                "output_format_flag": "--output-format",
                "output_format": "json",
                "extra_args": ["--mode", "plan"],
                "prompt_via": "attached",
            }
        },
        "notify": {"adapter": "null", "auto_send": True},
        "limits": {"heartbeat_sec": 2, "lease_grace_sec": 30, "max_log_bytes": 262144,
                   "default_timeout_sec": 120, "git_timeout_sec": 20},
    }
    cp = td / "cfg.json"
    cp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    base = ["--config", str(cp), "--state-dir", str(td / "state")]
    spec = "只回复 OK。不要使用任何工具，不要读写文件，不要执行命令。这是工具链路连通性试单。"

    before = files(wt)
    t0 = time.time()
    rc1 = cli_main(base + ["submit", "--task-id", "LIVE-AGY-1", "--executor", "agy",
                       "--repo", str(repo), "--branch", "feat/live-smoke",
                       "--base-sha", sha, "--worktree", str(wt), "--spec", spec,
                       "--timeout", "120", "--effort", "low", "--json"])
    rc2 = cli_main(base + ["worker", "--once", "--quiet", "--json"])
    # 第二单用 agy 原生不支持的 minimal：应当在 worker 里直接收口，不调用 CLI。
    rc3 = cli_main(base + ["submit", "--task-id", "LIVE-AGY-2", "--executor", "agy",
                       "--repo", str(repo), "--branch", "feat/live-smoke",
                       "--base-sha", sha, "--worktree", str(wt), "--spec", spec,
                       "--timeout", "120", "--effort", "minimal", "--json"])
    rc4 = cli_main(base + ["worker", "--once", "--quiet", "--json"])
    after = files(wt)
    from dotq.config import load_config
    from dotq.core import Core
    core = Core(load_config(str(cp), str(td / "state")))
    st = core.status("LIVE-AGY-1")
    st2 = core.status("LIVE-AGY-2")
    log = (Path(cfg["state_dir"]) / "logs" / "LIVE-AGY-1.log")
    log_head = redact(log.read_text(encoding="utf-8", errors="replace")[:600]) if log.exists() else ""
    unsupported_log = Path(cfg["state_dir"]) / "logs" / "LIVE-AGY-2.log"

    def effort_of(task: dict, receipt: dict) -> dict:
        return {
            "requested_effort": task.get("requested_effort"),
            "confirmed_effort": task.get("confirmed_effort"),
            "effort_status": task.get("effort_status"),
            "effort_label": task.get("effort_label"),
            "effort_note": task.get("effort_note"),
            "receipt_requested_effort": (receipt or {}).get("requested_effort"),
            "receipt_confirmed_effort": (receipt or {}).get("confirmed_effort"),
            "receipt_effort_label": (receipt or {}).get("effort_label"),
        }

    out = {
        "trial_type": "tool_mediated_real_agy_dispatch",
        "performed_at_local": time.strftime("%Y-%m-%d %H:%M:%S%z"),
        "extra_path_used": _extra or None,
        "executor": "agy",
        "prompt_via": "attached",
        "requested_effort": "low",
        "safety": "--mode plan 只规划不落盘；全新临时 Git worktree；notify.adapter=null 不外发；无 -y/--dangerously-skip-permissions",
        "project_dirs_read": False,
        "project_files_modified": False,
        "submit_rc": rc1,
        "worker_rc": rc2,
        "unsupported_submit_rc": rc3,
        "unsupported_worker_rc": rc4,
        "duration_sec": round(time.time() - t0, 2),
        "task_state": st["task"]["state"],
        "task_effort": st["task"]["effort"],
        "receipt_effort": (st["receipt"] or {}).get("effort"),
        "effort_in_log": "--effort low" in log_head,
        "effort": effort_of(st["task"], st["receipt"]),
        "unsupported_case": {
            "task_state": st2["task"]["state"],
            "reason": st2["task"]["reason"],
            "cli_exit_code": st2["task"]["cli_exit_code"],
            "cli_not_called": not unsupported_log.exists(),
            "effort": effort_of(st2["task"], st2["receipt"]),
        },
        "cli_exit_code": st["task"]["cli_exit_code"],
        "cli_version": st["task"]["cli_version"],
        "reason": st["task"]["reason"],
        "commit_sha": st["task"]["commit_sha"],
        "stages": st["stages"],
        "notification_state": (st["notification"] or {}).get("state"),
        "worktree_files_before": before,
        "worktree_files_after": after,
        "worktree_unchanged": before == after,
        "log_head": log_head,
    }
    dest = ROOT / "evidence" / "live-agy-dispatch.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
