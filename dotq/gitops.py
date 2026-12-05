"""Git 只读核验与可选 worktree 创建。

工具只调用只读 git 命令；唯一可能的写操作是显式开启 --create-worktree 时
的 `git worktree add`。绝不 merge / push / 部署 / 改测试数据。
"""
from __future__ import annotations

import subprocess
from typing import Any


def git(args: list[str], cwd: str | None = None, timeout: float = 30) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            ["git"] + args,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return -1, "", "git command timed out"
    except OSError as e:
        return -1, "", str(e)


def verify_repo(repo: str, timeout: float = 30) -> None:
    rc, out, err = git(["-C", repo, "rev-parse", "--git-dir"], timeout=timeout)
    if rc != 0:
        raise ValueError("仓库不可用：%s (%s)" % (repo, err or "not a git repo"))


def verify_commit(repo: str, sha: str, timeout: float = 30) -> None:
    rc, _, err = git(["-C", repo, "cat-file", "-e", sha + "^{commit}"], timeout=timeout)
    if rc != 0:
        raise ValueError("起点 SHA 在该仓库不存在：%s (%s)" % (sha, err or "not found"))


def worktree_info(worktree: str, timeout: float = 30) -> dict:
    rc, top, err = git(["-C", worktree, "rev-parse", "--show-toplevel"], timeout=timeout)
    if rc != 0:
        raise ValueError("worktree 不是可用 Git 工作树：%s (%s)" % (worktree, err or "invalid"))
    rc2, head, _ = git(["-C", worktree, "rev-parse", "HEAD"], timeout=timeout)
    rc3, br, _ = git(["-C", worktree, "symbolic-ref", "--short", "HEAD"], timeout=timeout)
    return {
        "toplevel": top,
        "head": head if rc2 == 0 else None,
        "branch": br if rc3 == 0 else None,  # detached 时为 None
    }


def create_worktree(repo: str, worktree: str, branch: str, base_sha: str, timeout: float = 60) -> dict:
    """仅当 submit 显式带 --create-worktree 才调用。"""
    rc, _, _ = git(["-C", repo, "rev-parse", "--verify", "refs/heads/" + branch], timeout=timeout)
    if rc == 0:
        rc2, out, err = git(["-C", repo, "worktree", "add", worktree, branch], timeout=timeout)
    else:
        rc2, out, err = git(
            ["-C", repo, "worktree", "add", "-b", branch, worktree, base_sha], timeout=timeout
        )
    if rc2 != 0:
        raise ValueError("创建 worktree 失败：%s" % (err or out or "unknown error"))
    return worktree_info(worktree, timeout)


def delivery_check(worktree: str, base_sha: str, delivery: dict, timeout: float = 30) -> dict:
    """核对是否真有约定交付。CLI 退出码 0 只代表执行结束，不代表已交付。"""
    rc, head, err = git(["-C", worktree, "rev-parse", "HEAD"], timeout=timeout)
    if rc != 0:
        return {"ok": False, "commit_sha": None, "new_commits": 0, "subjects": [],
                "reason": "git_head_unreadable"}
    rng = base_sha + "..HEAD"
    rc2, cnt, _ = git(["-C", worktree, "rev-list", "--count", rng], timeout=timeout)
    try:
        new_commits = int(cnt) if rc2 == 0 else 0
    except ValueError:
        new_commits = 0
    subjects: list[str] = []
    if new_commits > 0:
        rc3, logs, _ = git(["-C", worktree, "log", "--format=%s", rng], timeout=timeout)
        if rc3 == 0:
            subjects = [x for x in logs.splitlines() if x.strip()]

    require = bool(delivery.get("require_commit", False))
    min_commits = int(delivery.get("min_commits", 1) or 1)
    marker = delivery.get("commit_message_contains")
    reason = ""
    ok = True
    if require:
        if head == base_sha:
            ok, reason = False, "head_unchanged"
        elif new_commits < min_commits:
            ok, reason = False, "required_delivery_commit_missing"
        elif marker and not any(str(marker) in s for s in subjects):
            ok, reason = False, "commit_message_marker_missing"

    return {
        "ok": ok,
        "reason": reason,
        "head": head,
        "commit_sha": head if new_commits > 0 else None,
        "new_commits": new_commits,
        "subjects": subjects,
    }


def parse_delivery(raw: str | None, require_commit: bool) -> dict[str, Any]:
    import json
    d: dict[str, Any] = {"require_commit": False, "min_commits": 1}
    if raw:
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("delivery 必须是 JSON 对象")
            d.update(parsed)
        except json.JSONDecodeError as e:
            raise ValueError("delivery 不是合法 JSON：%s" % e) from e
    if require_commit:
        d["require_commit"] = True
    return d
