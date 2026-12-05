#!/usr/bin/env python3
"""离线测试用假 CLI：模拟 codebuddy / agy 的非交互运行。

通过环境变量控制行为：
  DOTQ_FAKE_MODE        ok | fail | quota | not_logged_in | permission | commit | slow
  DOTQ_FAKE_SLEEP       秒（用于互斥/并行/超时测试）
  DOTQ_FAKE_TRACE_DIR   每次调用写一个独立 JSON 轨迹文件（含起止时间、cwd、执行器）
  DOTQ_FAKE_COMMIT_MSG  自定义提交信息
仅用于测试，绝不接触真实项目代码。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

USAGE = """Usage: fake-cli [options] [prompt]
  -p, --print              Run a single prompt non-interactively
  --output-format <fmt>    text | json | stream-json
  --max-turns <n>          Limit turns
  --no-session-persistence
  --model <model>          Model ID. Supported: (fake-model-a, fake-model-b, fake-model-c)
  --fallback-model <model> Fallback model for this session
  --effort <level>         Reasoning effort (low, medium, high, xhigh, max)
  --version                Show version
  --help                   Show help
"""


def trace(record: dict) -> None:
    d = os.environ.get("DOTQ_FAKE_TRACE_DIR")
    if not d:
        return
    try:
        Path(d).mkdir(parents=True, exist_ok=True)
        (Path(d) / (uuid.uuid4().hex + ".json")).write_text(
            json.dumps(record, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


def main() -> int:
    argv = sys.argv[1:]
    if "--version" in argv or "-V" in argv:
        print("fake-cli 1.0.0")
        return 0
    if "--help" in argv or "-h" in argv:
        print(USAGE)
        return 0

    executor = "unknown"
    if "--fake-executor" in argv:
        i = argv.index("--fake-executor")
        if i + 1 < len(argv):
            executor = argv[i + 1]

    mode = os.environ.get("DOTQ_FAKE_MODE", "ok")
    # 允许按 worktree 目录名给不同任务指定不同模式（同一批并行测试用）。
    mode_map = os.environ.get("DOTQ_FAKE_MODE_MAP")
    if mode_map:
        try:
            mode = json.loads(mode_map).get(Path(cwd).name, mode)
        except (json.JSONDecodeError, AttributeError):
            pass
    sleep_s = float(os.environ.get("DOTQ_FAKE_SLEEP", "0"))
    start = time.time()
    cwd = os.getcwd()
    if sleep_s > 0:
        time.sleep(sleep_s)

    if mode == "commit":
        try:
            (Path(cwd) / "delivery.txt").write_text("fake delivery\n", encoding="utf-8")
            msg = os.environ.get("DOTQ_FAKE_COMMIT_MSG") or "delivery: fake cli commit"
            subprocess.run(["git", "add", "delivery.txt"], cwd=cwd, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(
                ["git", "-c", "user.name=dotq-test", "-c", "user.email=dotq-test@example.invalid",
                 "commit", "-m", msg],
                cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            print("fake-cli commit failed: %s" % e)
            trace({"executor": executor, "mode": mode, "cwd": cwd,
                   "start": start, "end": time.time(), "error": "commit_failed"})
            return 9

    trace({"executor": executor, "mode": mode, "cwd": cwd,
           "start": start, "end": time.time(), "pid": os.getpid()})

    print("fake-cli executor=%s mode=%s cwd=%s" % (executor, mode, cwd))
    if mode in ("ok", "commit", "slow"):
        return 0
    if mode == "fail":
        print("ERROR: build failed (exit 3)")
        return 3
    if mode == "quota":
        print("ERROR: quota exceeded (429) rate limit reached")
        return 4
    if mode == "model_quota":
        print("ERROR: model quota exceeded for this model, please switch to model fake-model-b")
        return 7
    if mode == "not_logged_in":
        print("ERROR: not logged in (401) authentication required")
        return 5
    if mode == "permission":
        print("ERROR: permission denied (403) tool not allowed")
        return 6
    print("ERROR: unknown fake mode")
    return 99


if __name__ == "__main__":
    raise SystemExit(main())
