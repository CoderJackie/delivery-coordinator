r"""一次性迁移脚本：把本工具快照推送到指定的 GitHub 私有仓库。

用法（需先在 GitHub 上创建好私有仓库，凭据从 ~/.ssh/.github_pat 读取）：

    py -3 evidence\import_to_private_repo.py --owner <O> --repo <R> --confirm-live-push

设计约束：
- 只读源目录，不修改本 worktree 的任何文件，也不改原仓库的 remote。
- 排除 SKILL.md（原 skill 仓库继承物）、__pycache__/pyc、本地状态与凭据类文件。
- Token 只经环境变量传给本次 git push 的内联 credential helper，不写 remote URL、不写配置、不进日志。
- 不做 force push，不创建 PR / Issue / 评论。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

EXCLUDE_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
EXCLUDE_FILES = {"SKILL.md", "cfg.json"}
EXCLUDE_SUFFIXES = {
    ".pyc", ".pyo", ".pat", ".pem", ".ppk", ".key", ".db", ".sqlite",
    ".sqlite3", ".log", ".env",
}
def source_provenance(src: pathlib.Path) -> tuple[str, str, list[str]]:
    """来源信息全部从源仓库的 Git 元数据读取，不硬编码账号/路径/SHA。"""
    try:
        remote = git(["remote", "get-url", "origin"], src).strip()
    except RuntimeError:
        remote = "(no origin remote)"
    try:
        branch = git(["branch", "--show-current"], src).strip()
        commits = [x.strip() for x in
                   git(["log", "--oneline", "main..HEAD"], src).splitlines() if x.strip()]
    except RuntimeError:
        branch, commits = "(unknown)", []
    return remote, branch, commits


def copy_snapshot(src: pathlib.Path, dst: pathlib.Path) -> list[str]:
    copied: list[str] = []

    def walk(s: pathlib.Path, d: pathlib.Path) -> None:
        for item in sorted(s.iterdir()):
            if item.name in EXCLUDE_DIRS:
                continue
            if item.is_dir():
                sub = d / item.name
                sub.mkdir(parents=True, exist_ok=True)
                walk(item, sub)
                if not any(sub.iterdir()):
                    sub.rmdir()
            elif item.is_file():
                if item.name in EXCLUDE_FILES or item.suffix.lower() in EXCLUDE_SUFFIXES:
                    continue
                shutil.copy2(item, d / item.name)
                copied.append(str((d / item.name).relative_to(dst)).replace("\\", "/"))

    walk(src, dst)
    return copied


def git(args: list[str], cwd: pathlib.Path, env: dict | None = None,
        secret: str | None = None) -> str:
    p = subprocess.run(
        ["git"] + args, cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    if p.returncode != 0:
        redacted = p.stdout or ""
        if secret:
            redacted = redacted.replace(secret, "<redacted>")
        raise RuntimeError("git %s 失败 (rc=%s): %s" % (args[0], p.returncode, redacted[:600]))
    return p.stdout or ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--confirm-live-push", action="store_true",
                    help="必须显式给出才会真的推送")
    ap.add_argument("--keep-workdir", action="store_true")
    args = ap.parse_args()

    src = pathlib.Path(__file__).resolve().parent.parent
    remote_url, source_branch, source_commits = source_provenance(src)
    pat = pathlib.Path.home() / ".ssh" / ".github_pat"
    if not pat.is_file():
        print("凭据文件不存在：%s" % pat.name)
        return 2
    token = pat.read_text(encoding="utf-8").strip().splitlines()[0].strip()

    # 只读核实目标仓库存在且为私有
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "User-Agent": "dotq-repo-import",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    url = "https://api.github.com/repos/%s/%s" % (args.owner, args.repo)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
            info = json.load(r)
    except urllib.error.HTTPError as e:
        print("目标仓库不可访问：HTTP %s" % e.code)
        return 2
    if not info.get("private"):
        print("拒绝：目标仓库不是私有仓库")
        return 2
    print("目标仓库：%s（private=%s, default_branch=%s）" %
          (info["full_name"], info["private"], info.get("default_branch")))

    work = pathlib.Path(tempfile.mkdtemp(prefix="dotq-repo-import-"))
    files = copy_snapshot(src, work)
    print("快照文件数：%d（临时目录 %s）" % (len(files), work))

    # 迁移前再扫一次凭据泄漏
    hits = [f for f in files if token.encode("utf-8") in (work / f).read_bytes()]
    if hits:
        print("拒绝：快照中发现真实凭据：%s" % hits)
        return 3

    git(["init", "-b", "main"], work)
    git(["add", "-A"], work)
    tracked = [x for x in git(["ls-files"], work).splitlines() if x.strip()]
    print("纳入版本控制：%d 个文件" % len(tracked))

    msg = ["导入 dotq 工具快照（Python3 标准库 + SQLite 的 Windows 本地 CLI 派单与通知工具）", ""]
    msg += ["来源远端：%s" % remote_url, "来源分支：%s" % source_branch, ""]
    msg += ["来源提交（按时间）："] + ["  " + c for c in source_commits]
    msg += ["", "说明：剔除 SKILL.md（原 skill 仓库继承物）、__pycache__、本地状态与凭据类文件；",
            "Token 未写入任何仓库文件；本提交不含真实 GitHub 评论试发结果。"]
    git(["commit", "-m", "\n".join(msg)], work)
    sha = git(["rev-parse", "HEAD"], work).strip()

    if not args.confirm_live_push:
        print("dry-run：未推送。本地 commit = %s" % sha)
        return 0

    remote = "https://github.com/%s/%s.git" % (args.owner, args.repo)
    git(["remote", "add", "origin", remote], work)
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["DOTQ_IMPORT_TOKEN"] = token
    # GitHub 的 git HTTPS 端点不接受 Bearer extraHeader；改用内联 credential helper。
    # Token 只经环境变量传入本次 push，不写 remote URL、不写 .git/config、不进日志。
    helper = "!f() { echo username=x-access-token; echo password=$DOTQ_IMPORT_TOKEN; }; f"
    git(["-c", "credential.helper=" + helper, "push", "-u", "origin", "main"],
        work, env=env, secret=token)
    print("已推送 main -> %s" % remote)
    print("commit SHA = %s" % sha)

    out = {
        "repository": info["full_name"],
        "html_url": info["html_url"],
        "private": info["private"],
        "default_branch": "main",
        "commit_sha": sha,
        "tracked_files": tracked,
        "excluded": ["SKILL.md", "__pycache__/", "*.pyc", "cfg.json", "*.pat/*.pem/*.ppk",
                     "*.db/*.sqlite*", "*.log", ".git"],
        "token_in_snapshot": False,
        "github_comment_sent": False,
        "dot_acked_at": None,
    }
    print(json.dumps({k: v for k, v in out.items() if k != "tracked_files"},
                     ensure_ascii=False, indent=2))
    if not args.keep_workdir:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
