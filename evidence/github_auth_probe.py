#!/usr/bin/env python3
"""只读核实本机 GitHub 凭据，生成 evidence/github-auth-probe.json。

只发一次 GET /user；不创建/修改任何 GitHub 对象、不发 PR 评论、不输出 Token。
用法：
    py -3 evidence\\github_auth_probe.py
    py -3 evidence\\github_auth_probe.py "<凭据文件路径>"
    set DOTQ_GITHUB_PAT_FILE=<凭据文件路径> && py -3 evidence\\github_auth_probe.py

证据文件里只记录路径占位与探测元数据，绝不记录凭据内容或本机绝对路径。
"""
from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotq.cli import main  # noqa: E402


def main_entry() -> int:
    pat = (sys.argv[1] if len(sys.argv) > 1
           else os.environ.get("DOTQ_GITHUB_PAT_FILE", "~/.ssh/.github_pat"))
    td = Path(tempfile.mkdtemp(prefix="dotq-probe-"))
    cfg = {
        "state_dir": None,
        "notify": {
            "adapter": "github-pr-comment",
            "github_pr": {
                "owner": None,
                "repo": None,
                "pr_number": None,
                "auth": {"method": "token_file", "token_file": pat, "sender_login": None},
            },
        },
    }
    cp = td / "cfg.json"
    cp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main(["--config", str(cp), "--state-dir", str(td / "state"),
                   "doctor", "--probe-github", "--json"])
    if rc != 0:
        print("doctor 失败 rc=%s: %s" % (rc, buf.getvalue()), file=sys.stderr)
        return 1
    d = json.loads(buf.getvalue())
    g = d["notify"]["github_pr"]
    p = g.get("auth_probe") or {}
    scopes = p.get("scopes") or []
    out = {
        "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "purpose": "只读核实本机 PAT 可用性与发送账号；未创建/修改任何 GitHub 对象，未输出 Token",
        "api_base_url": g["api_base_url"],
        "auth_method": "token_file",
        "token_file_recorded": "仅路径占位；文件内容从未写入任何交付物",
        "target_configured": g["target_configured"],
        "owner": None,
        "repo": None,
        "pr_number": None,
        "probe": {k: p.get(k) for k in (
            "token_present", "http_status", "login", "pat_kind",
            "token_length", "note", "error")},
        "scope_count": len(scopes),
        "scope_flags": {
            "repo": "repo" in scopes,
            "admin_org": "admin:org" in scopes,
            "delete_repo": "delete_repo" in scopes,
            "workflow": "workflow" in scopes,
        },
        "excess_permissions_warning": bool(
            {"admin:org", "delete_repo", "workflow"} & set(scopes)
        ),
        "github_comment_sent": False,
        "dot_acked_at": None,
    }
    dest = ROOT / "evidence" / "github-auth-probe.json"
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print("证据已写入：%s" % dest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_entry())
