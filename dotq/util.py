"""dotq 通用工具：时间、原子写、脱敏、进程树终止。

只使用 Python 3 标准库。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1


def now() -> float:
    return time.time()


def iso(ts: float | None) -> str | None:
    """本地时区 ISO8601（秒精度）。"""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def event_id_for(task_id: str, kind: str = "execution_finished") -> str:
    """确定性事件 ID。同一任务的同一类事件恒定，用于幂等与去重。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "dotq/v1/%s/%s" % (kind, task_id)))


def short_id(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:12]


def atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + fsync + os.replace，保证回执落盘是原子的。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


_REDACT = [
    re.compile(r"(?i)\b(authorization|bearer|token|api[_-]?key|secret|password|passwd|cookie|credential)\b(\s*[:=]\s*)([^\s,;\"']+)"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\b(?:sk|ghp|gho|ghu|ghs|ghr|xox[baprs])[-_][A-Za-z0-9]{16,}\b"),
]


def redact(text: str) -> str:
    """本地日志脱敏：清掉常见凭据形态。回执/通知走白名单，根本不带日志。"""
    if not text:
        return ""
    out = _REDACT[0].sub(lambda m: m.group(1) + m.group(2) + "<redacted>", text)
    out = _REDACT[1].sub("<jwt-redacted>", out)
    out = _REDACT[2].sub("<key-redacted>", out)
    return out


def safe_endpoint(url: str) -> str:
    """记录通知目标时去掉 userinfo 与 query，避免把 URL 里的密钥写进数据库。"""
    from urllib.parse import urlsplit, urlunsplit
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        if p.port:
            host += ":" + str(p.port)
        return urlunsplit((p.scheme, host, p.path, "", ""))
    except Exception:
        return "<invalid-url>"


_MACHINE_PATHS = [
    re.compile(r"[A-Za-z]:[\\/][^\s,;\"'<>|]*"),
    re.compile(r"\\\\[^\s,;\"'<>|]+"),
    re.compile(r"(?<![\w])(?:/Users/|/home/|/mnt/[a-z]/)[^\s,;\"'<>|]*"),
    re.compile(r"file:///[^\s,;\"'<>|]+", re.I),
]


def strip_machine_paths(text: str) -> str:
    """对外回执/评论里不出现本机路径。"""
    out = text or ""
    for pat in _MACHINE_PATHS:
        out = pat.sub("<path-omitted>", out)
    return out


def short_reason(text: str | None, limit: int = 180) -> str:
    """回执里的原因必须是短分类，不能塞日志/正文/本机路径。"""
    if not text:
        return ""
    one = " ".join(str(text).split())
    return strip_machine_paths(redact(one[:limit]))


def scrub_log_file(path: Path, max_bytes: int = 262144) -> str:
    """进程结束后就地脱敏并截断日志，返回可用于分类的尾部文本。"""
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(raw.encode("utf-8", errors="replace")) > max_bytes:
        raw = raw[-max_bytes:]
    clean = redact(raw)
    atomic_write_text(Path(path), clean)
    return clean


def kill_process_tree(proc: subprocess.Popen) -> None:
    """Windows 下用 taskkill /T /F 连同子进程一起终止，避免孤儿 CLI 继续写文件。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def normalize_key(path: str) -> str:
    """worktree 归一化：Windows 大小写不敏感，作为互斥锁的键。"""
    return os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(str(path)))))


def argv_for_log(argv: list[str], prompt: str) -> str:
    """日志里记录命令时隐藏任务正文（含 --print=<prompt> 这种附加式）。"""
    parts = []
    for a in argv:
        if not prompt:
            parts.append(redact(a))
            continue
        if a == prompt:
            parts.append("<prompt-omitted>")
        elif "=" in a and a.split("=", 1)[1] == prompt:
            parts.append(a.split("=", 1)[0] + "=<prompt-omitted>")
        elif prompt in a:
            parts.append(redact(a.replace(prompt, "<prompt-omitted>")))
        else:
            parts.append(redact(a))
    return " ".join(parts)
