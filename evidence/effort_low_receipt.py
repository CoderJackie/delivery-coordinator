#!/usr/bin/env python3
"""生成「真实 agy --effort low 单」的完整回执样例。

默认：真实跑一单，把 submit / worker / status --json / 本地回执 / PR 评论体预览
      写进 evidence/effort-low-receipt-sample.json（复跑会更新该样例）。
--from-raw <path>：把已有的原始全量输出转成样例，保留原 event_id 与时间戳，
      用于留存某一次真实结果而不重跑 CLI。

安全边界与 live_agy_dispatch.py 一致：
- 全新临时 Git worktree，--mode plan 只规划不落盘，不读任何项目目录；
- notify.adapter=null，绝不外发通知/评论；无 -y / --dangerously-skip-permissions；
- 样例入库前把本机临时目录路径统一替换为 <TEMP_DIR>，不含凭据、提示词、日志。

复跑：
  DOTQ_EXTRA_PATH="D:\\AI\\agy-cli" py -3 evidence\\effort_low_receipt.py
  py -3 evidence\\effort_low_receipt.py --from-raw <原始输出.json>
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DEST = ROOT / "evidence" / "effort-low-receipt-sample.json"

TASK_ID = "EFFORT-LOW-DEMO"
SPEC = "只回复 OK。不要使用任何工具，不要读写文件，不要执行命令。这是工具链路连通性试单。"


def scrub(obj, td: str):
    """把本机临时目录（含大小写/斜杠变体）统一脱敏成 <TEMP_DIR>。"""
    variants = {td, td.lower(), td.replace("\\", "/"), td.lower().replace("\\", "/")}
    variants.discard("")

    def walk(v):
        if isinstance(v, str):
            s = v
            for x in variants:
                s = s.replace(x, "<TEMP_DIR>")
            return s
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v

    return walk(obj)


def to_sample(raw: dict, td: str) -> dict:
    """原始全量输出 -> 可入库样例：脱敏、去掉绝对状态目录、补齐说明。"""
    sample = scrub(raw, td)
    sample.pop("state_dir", None)
    sample.pop("receipt_file", None)
    sample["receipt_file_relative"] = "state/receipts/%s.json" % TASK_ID
    sample["generated_by"] = "evidence/effort_low_receipt.py"
    sample["note"] = (
        "本机真实 agy 运行结果；本机临时目录已替换为 <TEMP_DIR>；"
        "PR 评论体仅为离线预览，未发送；通知停在 pending，Dot 已收到为空。"
    )
    return sample


def as_json(s):
    try:
        return json.loads(s)
    except Exception:
        return s


def run_live() -> tuple[dict, str]:
    """真实跑一单 --effort low，返回 (原始全量输出, 临时目录)。"""
    import subprocess

    from dotq.cli import main as cli_main
    from dotq.notify import GithubPrCommentAdapter

    _extra = os.environ.get("DOTQ_EXTRA_PATH", r"D:\AI\agy-cli").strip()
    if _extra and _extra not in os.environ.get("PATH", ""):
        os.environ["PATH"] = _extra + os.pathsep + os.environ.get("PATH", "")

    def run(args, cwd=None):
        p = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, encoding="utf-8", errors="replace")
        if p.returncode != 0:
            raise RuntimeError("%s -> %s" % (args, p.stderr))
        return (p.stdout or "").strip()

    def files(d: Path) -> list[str]:
        return sorted(str(p.relative_to(d)) for p in d.rglob("*") if ".git" not in p.parts)

    def capture(argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(argv)
        return rc, buf.getvalue().strip()

    td = Path(tempfile.mkdtemp(prefix="dotq-effort-low-"))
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

    before = files(wt)
    t0 = time.time()
    rc_s, s_out = capture(base + ["submit", "--task-id", TASK_ID, "--executor", "agy",
                                  "--repo", str(repo), "--branch", "feat/live-smoke",
                                  "--base-sha", sha, "--worktree", str(wt), "--spec", SPEC,
                                  "--timeout", "120", "--effort", "low", "--json"])
    rc_w, w_out = capture(base + ["worker", "--once", "--quiet", "--json"])
    rc_st, st_out = capture(base + ["status", "--task-id", TASK_ID, "--json"])
    rc_h, h_out = capture(base + ["status", "--task-id", TASK_ID])
    after = files(wt)

    status = json.loads(st_out)
    receipt = status.get("receipt")
    rf = Path(cfg["state_dir"]) / "receipts" / (TASK_ID + ".json")
    receipt_on_disk = json.loads(rf.read_text(encoding="utf-8")) if rf.is_file() else None
    ad = GithubPrCommentAdapter({"notify": {"github_pr": {"comment_prefix": "[DOT-JOB-RESULT v1]"}}})
    body, machine = ad.build_comment(dict(receipt or {}))

    raw = {
        "trial": "real agy dispatch with --effort low (full receipt)",
        "performed_at_local": time.strftime("%Y-%m-%d %H:%M:%S%z"),
        "safety": {
            "mode": "--mode plan 只规划不落盘",
            "worktree": "全新临时 Git worktree，未读任何项目目录",
            "notify": "adapter=null，未发任何外部通知/评论",
            "permissions": "无 -y / --dangerously-skip-permissions",
            "repo_files_modified": False,
        },
        "duration_sec": round(time.time() - t0, 2),
        "state_dir": str(td / "state"),
        "submit": {"rc": rc_s, "json": as_json(s_out)},
        "worker": {"rc": rc_w, "json": as_json(w_out)},
        "human_status": {"rc": rc_h, "text": h_out},
        "status_json": status,
        "receipt": receipt,
        "receipt_file": str(rf),
        "receipt_on_disk_same_as_status": receipt_on_disk == receipt,
        "pr_comment_preview_NOT_SENT": {"body": body, "machine": machine},
        "worktree_files_before": before,
        "worktree_files_after": after,
        "worktree_unchanged": before == after,
    }
    return raw, str(td)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--from-raw", help="已有原始全量输出 JSON；转成样例但不重跑 CLI")
    args = ap.parse_args()

    if args.from_raw:
        raw = json.loads(Path(args.from_raw).read_text(encoding="utf-8"))
        td = str(Path(raw["state_dir"]).parent)
        sample = to_sample(raw, td)
    else:
        raw, td = run_live()
        sample = to_sample(raw, td)

    DEST.parent.mkdir(parents=True, exist_ok=True)
    DEST.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("已写入 %s" % DEST)
    print(json.dumps({k: sample[k] for k in
                      ("trial", "performed_at_local", "receipt_file_relative",
                       "receipt_on_disk_same_as_status", "worktree_unchanged")},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
