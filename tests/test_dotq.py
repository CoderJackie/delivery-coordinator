#!/usr/bin/env python3
"""dotq 离线验收测试套件（假 CLI + 本地假 GitHub API + 本地模拟通知端）。

运行：python tests/run_tests.py
所有路径都在临时目录，不读取也不修改任何真实项目代码。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotq.cli import main  # noqa: E402
from dotq.config import load_config  # noqa: E402
from dotq.core import Core  # noqa: E402
from dotq.util import event_id_for, now  # noqa: E402

FAKE_CLI = ROOT / "tests" / "fake_cli.py"
FAKE_GH = ROOT / "tests" / "fake_github_server.py"
PREFIX = "[DOT-JOB-RESULT v1]"


def sh(args: list[str], cwd: str | None = None) -> str:
    p = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError("cmd failed %s: %s" % (args, p.stderr))
    return (p.stdout or "").strip()


def make_repo(root: Path, n_worktrees: int = 3):
    repo = root / "repo"
    repo.mkdir(parents=True)
    sh(["git", "init", "-q"], str(repo))
    sh(["git", "-C", str(repo), "config", "user.name", "dotq-test"])
    sh(["git", "-C", str(repo), "config", "user.email", "dotq-test@example.invalid"])
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    sh(["git", "-C", str(repo), "add", "."])
    sh(["git", "-C", str(repo), "commit", "-q", "-m", "init"])
    sha = sh(["git", "-C", str(repo), "rev-parse", "HEAD"])
    wts = []
    for i in range(n_worktrees):
        wt = root / ("wt%d" % i)
        sh(["git", "-C", str(repo), "worktree", "add", "--detach", str(wt), sha])
        wts.append(wt)
    return repo, sha, wts


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.port_file = Path(cls._tmp.name) / "gh.port"
        cls.gh_proc = subprocess.Popen(
            [sys.executable, str(FAKE_GH), str(cls.port_file)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            if cls.port_file.exists() and cls.port_file.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("假 GitHub 服务未启动")
        cls.base = "http://127.0.0.1:" + cls.port_file.read_text(encoding="utf-8").strip()
        os.environ["DOTQ_GITHUB_TOKEN"] = "offline-fake-token-not-a-real-credential"

    @classmethod
    def tearDownClass(cls):
        cls.gh_proc.terminate()
        try:
            cls.gh_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.gh_proc.kill()
        cls._tmp.cleanup()
        os.environ.pop("DOTQ_GITHUB_TOKEN", None)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = str(self.root / "state")
        self.trace_dir = str(self.root / "trace")
        Path(self.trace_dir).mkdir(parents=True, exist_ok=True)
        self.repo, self.sha, self.wts = make_repo(self.root, 3)
        os.environ["DOTQ_FAKE_TRACE_DIR"] = self.trace_dir
        os.environ["DOTQ_FAKE_MODE"] = "ok"
        os.environ.pop("DOTQ_FAKE_SLEEP", None)
        os.environ.pop("DOTQ_FAKE_MODE_MAP", None)
        for k in ("DOTQ_FAKE_EFFORT_REPORT", "DOTQ_FAKE_EFFORT_REJECT",
                  "DOTQ_FAKE_EFFORT_HELP_NO_LEVELS", "DOTQ_FAKE_NO_EFFORT_HELP"):
            os.environ.pop(k, None)
        self.reset_server()
        self.cfg_path = self.write_config()

    def tearDown(self):
        for k in ("DOTQ_FAKE_MODE", "DOTQ_FAKE_SLEEP", "DOTQ_FAKE_MODE_MAP", "DOTQ_FAKE_TRACE_DIR",
                  "DOTQ_FAKE_EFFORT_REPORT", "DOTQ_FAKE_EFFORT_REJECT",
                  "DOTQ_FAKE_EFFORT_HELP_NO_LEVELS", "DOTQ_FAKE_NO_EFFORT_HELP"):
            os.environ.pop(k, None)
        self.tmp.cleanup()

    # ------------------------------------------------------------ 服务控制
    def _post(self, path: str, obj: dict | None = None):
        data = json.dumps(obj or {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def reset_server(self):
        return self._post("/reset")

    def set_mode(self, mode: str):
        return self._post("/control", {"mode": mode})

    def stats(self) -> dict:
        with urllib.request.urlopen(self.base + "/stats", timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def seed_comment(self, body: str, pr: int = 1, login: str = "dotq-bot"):
        return self._post("/seed", {"body": body, "pr": pr, "login": login})

    # ------------------------------------------------------------ 配置 / 调用
    def write_config(self, *, adapter: str = "github-pr-comment", target: bool = True,
                     precheck: bool = True, name: str = "cfg.json") -> str:
        ex = {}
        for nm, flag in (("codebuddy", "-p"), ("agy", "--print")):
            ex[nm] = {
                "command": sys.executable,
                "base_args": [str(FAKE_CLI), "--fake-executor", nm],
                "version_args": ["--version"],
                "help_args": ["--help"],
                "print_flag": flag,
                "output_format_flag": "--output-format",
                "output_format": "json",
                "extra_args": ["--max-turns", "1"],
                # 真实 agy 1.5.25 用 --print=<prompt> 附加式；离线测试同形状覆盖。
                "prompt_via": "attached" if nm == "agy" else "argv",
            }
        gp = {
            "api_base_url": self.base,
            "owner": "offline-owner" if target else None,
            "repo": "offline-private-repo" if target else None,
            "pr_number": 1 if target else None,
            "comment_prefix": PREFIX,
            "auth": {"method": "env", "env_var": "DOTQ_GITHUB_TOKEN", "sender_login": None},
            "timeout": 10, "per_page": 100, "max_scan_pages": 5, "precheck": precheck,
        }
        cfg = {
            "state_dir": None,
            "executors": ex,
            "notify": {"adapter": adapter, "auto_send": True, "github_pr": gp},
            "limits": {"heartbeat_sec": 1, "lease_grace_sec": 5, "max_log_bytes": 262144,
                       "default_timeout_sec": 30, "git_timeout_sec": 15},
        }
        p = self.root / name
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(p)

    def call(self, *args, cfg_path: str | None = None, state: str | None = None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["--config", cfg_path or self.cfg_path,
                       "--state-dir", state or self.state] + [str(a) for a in args])
        return rc, out.getvalue(), err.getvalue()

    def jcall(self, *args, **kw):
        rc, out, err = self.call(*args, **kw)
        if rc != 0:
            raise AssertionError("命令失败 rc=%s args=%s err=%s out=%s" % (rc, args, err, out))
        try:
            return json.loads(out)
        except json.JSONDecodeError as e:
            raise AssertionError("输出不是 JSON：%s / %s" % (out, e)) from e

    def submit(self, tid: str, executor: str = "codebuddy", wt: int = 0, extra=()):
        return self.jcall(
            "submit", "--task-id", tid, "--executor", executor,
            "--repo", str(self.repo), "--branch", "feat/dotq-test",
            "--base-sha", self.sha, "--worktree", str(self.wts[wt]),
            "--spec", "SECRET_SPEC_MARKER ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 C:\\private\\path",
            *extra, "--json",
        )

    def run_one(self, executor: str = "codebuddy", mode: str = "ok", wt: int = 0, extra=()):
        os.environ["DOTQ_FAKE_MODE"] = mode
        tid = "t-" + uuid.uuid4().hex[:8]
        self.submit(tid, executor, wt, extra)
        self.jcall("worker", "--once", "--quiet", "--json")
        return tid, self.jcall("status", "--task-id", tid, "--json")

    def traces(self) -> list[dict]:
        p = Path(self.trace_dir)
        return [json.loads(f.read_text(encoding="utf-8")) for f in p.glob("*.json")] if p.exists() else []


class TestExecution(Base):
    """两个执行器 × 成功/失败/额度阻塞、互斥、并行、超时、交付核验、恢复、取消。"""

    def test_two_executors_success_failure_quota(self):
        for ex in ("codebuddy", "agy"):
            for mode, expected in (("ok", "succeeded"), ("fail", "failed"), ("quota", "quota_exceeded")):
                with self.subTest(executor=ex, mode=mode):
                    self.reset_server()
                    tid, st = self.run_one(ex, mode)
                    self.assertEqual(st["task"]["state"], expected, st["task"])
                    self.assertEqual(st["receipt"]["executor"], ex)
                    self.assertIsNotNone(st["stages"]["local_receipt_saved_at"])
                    self.assertEqual(st["stages"]["dot_acked_at"], None)
        self.assertEqual(len(self.traces()), 6)

    def test_blocked_states_not_logged_in_and_permission(self):
        for mode, expected in (("not_logged_in", "not_logged_in"), ("permission", "permission_denied")):
            with self.subTest(mode=mode):
                _, st = self.run_one("agy", mode)
                self.assertEqual(st["task"]["state"], expected)

    def test_same_worktree_mutex(self):
        os.environ["DOTQ_FAKE_MODE"] = "ok"
        os.environ["DOTQ_FAKE_SLEEP"] = "0.5"
        t1, t2 = "mutex-a", "mutex-b"
        self.submit(t1, "codebuddy", 0)
        self.submit(t2, "agy", 0)
        res = self.jcall("worker", "--max-parallel", "2", "--quiet", "--json")
        self.assertEqual(sorted(res["claimed"]), [t1, t2])
        tr = self.traces()
        self.assertEqual(len(tr), 2)
        tr.sort(key=lambda x: x["start"])
        self.assertGreaterEqual(tr[1]["start"], tr[0]["end"] - 0.05, "同一 worktree 出现时间重叠")
        for t in (t1, t2):
            self.assertEqual(self.jcall("status", "--task-id", t, "--json")["task"]["state"], "succeeded")

    def test_different_worktrees_parallel(self):
        os.environ["DOTQ_FAKE_MODE"] = "ok"
        os.environ["DOTQ_FAKE_SLEEP"] = "0.8"
        self.submit("par-a", "codebuddy", 0)
        self.submit("par-b", "agy", 1)
        res = self.jcall("worker", "--max-parallel", "2", "--quiet", "--json")
        self.assertEqual(len(res["claimed"]), 2)
        tr = sorted(self.traces(), key=lambda x: x["start"])
        self.assertEqual(len(tr), 2)
        self.assertLess(tr[1]["start"], tr[0]["end"], "不同 worktree 未并行")

    def test_nonzero_exit_no_auto_rerun(self):
        tid, st = self.run_one("codebuddy", "fail")
        self.assertEqual(st["task"]["state"], "failed")
        self.assertEqual(st["task"]["attempt"], 1)
        after = self.jcall("worker", "--once", "--quiet", "--json")
        self.assertEqual(after["claimed"], [])
        self.assertEqual(len(self.traces()), 1, "CLI 失败后被擅自重跑")

    def test_timeout(self):
        os.environ["DOTQ_FAKE_MODE"] = "slow"
        os.environ["DOTQ_FAKE_SLEEP"] = "6"
        tid = "timeout-1"
        self.submit(tid, "codebuddy", 0, ("--timeout", "1"))
        self.jcall("worker", "--once", "--quiet", "--json")
        st = self.jcall("status", "--task-id", tid, "--json")
        self.assertEqual(st["task"]["state"], "timeout")

    def test_delivery_requires_real_commit(self):
        _, st = self.run_one("codebuddy", "ok", 0, ("--require-commit",))
        self.assertEqual(st["task"]["state"], "failed")
        self.assertIsNone(st["receipt"]["commit_sha"])
        _, st2 = self.run_one("agy", "commit", 1, ("--delivery", '{"require_commit": true, "commit_message_contains": "delivery:"}'))
        self.assertEqual(st2["task"]["state"], "succeeded", st2["task"])
        self.assertIsNotNone(st2["receipt"]["commit_sha"])
        self.assertEqual(st2["receipt"]["new_commits"], 1)

    def test_cancel_queued(self):
        tid = "cancel-1"
        self.submit(tid)
        r = self.jcall("cancel", "--task-id", tid, "--reason", "operator cancel", "--json")
        self.assertEqual(r["status"], "cancelled")
        st = self.jcall("status", "--task-id", tid, "--json")
        self.assertEqual(st["task"]["state"], "cancelled")
        self.assertIsNotNone(st["receipt"])
        self.assertEqual(self.traces(), [])

    def test_interrupt_recovery(self):
        tid = "crash-1"
        self.submit(tid)
        core = Core(load_config(self.cfg_path, self.state))
        core.store.execute(
            "UPDATE tasks SET state='running', started_at=?, lease_until=?, attempt=1 WHERE id=?",
            (now() - 100, now() - 10, tid),
        )
        core.store.execute(
            "INSERT OR IGNORE INTO worktree_locks(worktree_key, task_id, owner, acquired_at) VALUES (?,?,?,?)",
            (str(self.wts[0]).lower(), tid, "dead-worker", now() - 100),
        )
        r = self.jcall("worker", "--recover-only", "--quiet", "--json")
        self.assertIn(tid, r["recovered"])
        st = self.jcall("status", "--task-id", tid, "--json")
        self.assertEqual(st["task"]["state"], "interrupted")
        self.assertIsNotNone(st["receipt"])
        self.assertEqual(self.traces(), [], "恢复时擅自重跑了代码任务")
        again = self.jcall("worker", "--once", "--quiet", "--json")
        self.assertEqual(again["claimed"], [])
        self.assertEqual(core.store.one("SELECT COUNT(*) c FROM worktree_locks")["c"], 0)

    def test_receipt_and_comment_whitelist(self):
        tid, st = self.run_one("codebuddy", "ok")
        body = self.stats()["comments"][0]["body"]
        for banned in ("SECRET_SPEC_MARKER", "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
                       "C:\\private", "path-omitted", "DOTQ_GITHUB_TOKEN", "offline-fake-token"):
            self.assertNotIn(banned, body, "评论泄漏了禁止内容：%s" % banned)
            self.assertNotIn(banned, json.dumps(st["receipt"], ensure_ascii=False))
        log = (Path(self.state) / "logs" / (tid + ".log")).read_text(encoding="utf-8")
        self.assertNotIn("SECRET_SPEC_MARKER", log, "日志里出现了任务正文")

    def test_agy_attached_prompt_shape_and_no_log_leak(self):
        from dotq.config import load_config
        from dotq.executors import build_argv
        cfg = load_config(self.cfg_path, self.state)
        argv, via_stdin = build_argv(cfg, "agy", "MARKER_PROMPT_BODY")
        self.assertFalse(via_stdin)
        self.assertIn("--print=MARKER_PROMPT_BODY", argv)
        self.assertLess(argv.index("--output-format"),
                        [i for i, a in enumerate(argv) if a.startswith("--print=")][0])
        _, st = self.run_one("agy", "ok")
        self.assertEqual(st["task"]["state"], "succeeded")

    def test_attached_prompt_not_written_to_log(self):
        tid, st = self.run_one("agy", "ok")
        log = (Path(self.state) / "logs" / (tid + ".log")).read_text(encoding="utf-8")
        self.assertNotIn("SECRET_SPEC_MARKER", log, "附加式参数把任务正文写进了日志")
        self.assertIn("<prompt-omitted>", log)

    def test_status_json_polling(self):
        self.set_mode("down")
        tid, st = self.run_one("agy", "ok")
        self.assertEqual(st["notification"]["state"], "failed")
        agg = self.jcall("status", "--json")
        self.assertGreaterEqual(agg["counts"]["pending_notifications"], 1)
        self.assertTrue(any(n["task_id"] == tid for n in agg["pending_notifications"]))
        self.assertFalse(agg["dot_channel_confirmed"] is True)


class TestGithubNotify(Base):
    """评论体、评论 ID/链接、三阶段、去重、断线补发、响应丢失、试发命令。"""

    def test_comment_body_machine_readable(self):
        tid, st = self.run_one("codebuddy", "ok")
        body = self.stats()["comments"][0]["body"]
        self.assertTrue(body.startswith(PREFIX + "\n"))
        machine = json.loads(body.split("\n", 1)[1])
        expected = {"schema_version", "event_id", "job_id", "executor", "status",
                    "branch", "commit_sha", "ended_at", "reason",
                    "model", "suggested_model",
                    "requested_effort", "confirmed_effort", "effort_status",
                    "effort_label", "effort_note", "effort"}
        self.assertEqual(set(machine), expected)
        self.assertEqual(machine["event_id"], event_id_for(tid))
        self.assertEqual(machine["job_id"], tid)
        self.assertEqual(machine["executor"], "codebuddy")
        self.assertEqual(machine["status"], "succeeded")
        self.assertEqual(machine["branch"], "feat/dotq-test")
        self.assertIsNone(machine["commit_sha"])
        self.assertTrue(machine["reason"])
        self.assertTrue(machine["ended_at"])

    def test_comment_id_url_and_three_stages(self):
        tid, st = self.run_one("agy", "ok")
        n = st["notification"]
        self.assertEqual(n["state"], "sent")
        self.assertIsNotNone(n["github_comment_id"])
        self.assertIn("offline/comments/", n["github_comment_url"])
        self.assertEqual(n["github_sender"], "dotq-bot")
        self.assertIsNotNone(st["stages"]["local_receipt_saved_at"])
        self.assertIsNotNone(st["stages"]["github_comment_accepted_at"])
        self.assertIsNone(st["stages"]["dot_acked_at"], "本地回执/GitHub 收到不得冒充 Dot 已收到")
        kinds = [e["kind"] for e in st["events"]]
        self.assertIn("execution_finished", kinds)
        self.assertIn("notify_sent", kinds)
        self.assertNotIn("dot_acked", kinds)

    def test_simulated_success_cannot_be_acked_as_dot(self):
        tid, st = self.run_one("codebuddy", "ok")
        eid = event_id_for(tid)
        for src in ("local", "test", "mock", "simulate"):
            rc, _, err = self.call("ack", "--event-id", eid, "--source", src,
                                   "--proof", "fake", "--json")
            self.assertEqual(rc, 1, "本地模拟来源不应能登记 Dot 已收到：%s" % err)
        self.assertIsNone(self.jcall("status", "--task-id", tid, "--json")["stages"]["dot_acked_at"])

    def test_all_terminal_states_send_comment(self):
        expected = []
        for mode, state in (("ok", "succeeded"), ("fail", "failed"), ("quota", "quota_exceeded")):
            os.environ["DOTQ_FAKE_MODE"] = mode
            tid = "all-" + mode
            self.submit(tid)
            self.jcall("worker", "--once", "--quiet", "--json")
            expected.append((tid, state))
        tid = "all-cancel"
        self.submit(tid)
        self.jcall("cancel", "--task-id", tid, "--json")
        expected.append((tid, "cancelled"))
        bodies = [c["body"] for c in self.stats()["comments"]]
        self.assertEqual(len(bodies), 4)
        parsed = {json.loads(b.split("\n", 1)[1])["job_id"]: json.loads(b.split("\n", 1)[1])
                  for b in bodies}
        for tid, state in expected:
            self.assertEqual(parsed[tid]["status"], state)
            self.assertIn("event_id", parsed[tid])

    def test_duplicate_comment_dedupe_by_event_id_and_sender(self):
        tid = "dup-1"
        eid = event_id_for(tid)
        seed_body = PREFIX + "\n" + json.dumps({
            "schema_version": 1, "event_id": eid, "job_id": tid, "executor": "codebuddy",
            "status": "succeeded", "branch": "feat/dotq-test", "commit_sha": None,
            "ended_at": "2026-01-01T00:00:00+08:00", "reason": "already_posted",
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.seed_comment(seed_body)
        seeded = self.stats()
        self.assertEqual(seeded["created_count"], 1)
        self.submit(tid)
        self.jcall("worker", "--once", "--quiet", "--json")
        st = self.jcall("status", "--task-id", tid, "--json")
        self.assertEqual(st["notification"]["state"], "sent")
        self.assertEqual(st["notification"]["github_comment_id"],
                         str(seeded["comments"][0]["id"]), "应复用既有评论 ID")
        self.assertEqual(self.stats()["post_count"], 0, "查重命中后不应再 POST")
        self.assertEqual(self.stats()["created_count"], 1, "出现重复评论")
        r = self.jcall("retry-notify", "--event-id", eid, "--include-sent", "--force", "--json")
        self.assertEqual(r["results"][0]["status"], "sent")
        self.assertEqual(self.stats()["post_count"], 0, "强制补发仍被 event_id 去重")

    def test_dedupe_ignores_other_sender(self):
        """同一 event_id 但别的账号评论，不算本发送账号已发，应正常发一条。"""
        tid = "dup-other"
        eid = event_id_for(tid)
        self.seed_comment(PREFIX + "\n" + json.dumps({"event_id": eid}), login="someone-else")
        self.submit(tid)
        self.jcall("worker", "--once", "--quiet", "--json")
        self.assertEqual(self.stats()["created_count"], 2)
        self.assertEqual(self.stats()["post_count"], 1)

    def test_network_outage_resend_without_cli_rerun(self):
        self.set_mode("down")
        tid, st = self.run_one("codebuddy", "ok")
        eid = event_id_for(tid)
        self.assertEqual(st["task"]["state"], "succeeded")
        self.assertIsNotNone(st["stages"]["local_receipt_saved_at"])
        self.assertIsNone(st["stages"]["github_comment_accepted_at"])
        self.assertEqual(st["notification"]["state"], "failed")
        self.assertEqual(self.stats()["created_count"], 0)
        self.set_mode("normal")
        r = self.jcall("retry-notify", "--event-id", eid, "--json")
        self.assertEqual(r["results"][0]["status"], "sent")
        st2 = self.jcall("status", "--task-id", tid, "--json")
        self.assertIsNotNone(st2["stages"]["github_comment_accepted_at"])
        self.assertIsNone(st2["stages"]["dot_acked_at"])
        self.assertEqual(self.stats()["created_count"], 1)
        self.assertEqual(len(self.traces()), 1, "补发通知导致 CLI 重跑")

    def test_response_lost_then_precheck_recovers_comment_id(self):
        self.set_mode("response_lost")
        tid, st = self.run_one("agy", "fail")
        eid = event_id_for(tid)
        self.assertEqual(st["notification"]["state"], "failed")
        self.assertEqual(self.stats()["created_count"], 1, "服务端应已写入评论")
        self.assertIsNone(st["notification"]["github_comment_id"])
        self.set_mode("normal")
        r = self.jcall("retry-notify", "--event-id", eid, "--json")
        self.assertEqual(r["results"][0]["status"], "sent")
        self.assertTrue(r["results"][0]["deduped"])
        st2 = self.jcall("status", "--task-id", tid, "--json")
        self.assertEqual(st2["notification"]["github_comment_id"],
                         str(self.stats()["comments"][0]["id"]))
        self.assertEqual(self.stats()["created_count"], 1, "响应丢失后补发产生了重复评论")
        self.assertEqual(self.stats()["post_count"], 1)
        self.assertEqual(len(self.traces()), 1)

    def test_unconfigured_target_keeps_local_receipt_only(self):
        cfg = self.write_config(target=False, name="no-target.json")
        tid = "no-target"
        os.environ["DOTQ_FAKE_MODE"] = "ok"
        self.submit(tid)
        self.jcall("worker", "--once", "--quiet", "--json", cfg_path=cfg)
        st = self.jcall("status", "--task-id", tid, "--json", cfg_path=cfg)
        self.assertIsNotNone(st["receipt"])
        self.assertEqual(st["notification"]["state"], "pending")
        self.assertEqual(self.stats()["post_count"], 0, "未配置目标却发了评论")
        agg = self.jcall("status", "--json", cfg_path=cfg)
        self.assertTrue(any(n["task_id"] == tid for n in agg["pending_notifications"]))

    def test_local_file_adapter_simulated_success_not_dot_acked(self):
        cfg = self.write_config(adapter="file", name="file-cfg.json")
        tid = "file-1"
        os.environ["DOTQ_FAKE_MODE"] = "ok"
        self.submit(tid)
        self.jcall("worker", "--once", "--quiet", "--json", cfg_path=cfg)
        st = self.jcall("status", "--task-id", tid, "--json", cfg_path=cfg)
        self.assertEqual(st["notification"]["state"], "sent")
        self.assertIsNone(st["stages"]["dot_acked_at"], "本地模拟不得写成 Dot 已收到")

    def test_test_comment_dry_run_no_network(self):
        r = self.jcall("test-comment", "--pr", "4242", "--owner", "explicit-owner",
                       "--repo", "explicit-private", "--json")
        self.assertEqual(r["mode"], "dry_run")
        self.assertFalse(r["sent"])
        self.assertTrue(r["comment_body"].startswith(PREFIX))
        self.assertTrue(r["machine"]["test"])
        self.assertEqual(self.stats()["post_count"], 0, "dry-run 不应发任何请求")

    def test_test_comment_live_requires_explicit_pr_and_authorization(self):
        cases = [
            ("test-comment", "--confirm-live-send", "--authorized-by", "suite", "--json"),
            ("test-comment", "--pr", "1", "--owner", "o", "--repo", "r",
             "--confirm-live-send", "--json"),
        ]
        for argv in cases:
            rc, _, err = self.call(*argv)
            self.assertEqual(rc, 1, "缺少明确 PR 或授权时应拒绝：%s" % (argv,))
        self.assertEqual(self.stats()["post_count"], 0)

    def test_test_comment_live_one_offline_receipt(self):
        r = self.jcall(
            "test-comment", "--pr", "1", "--owner", "offline-owner",
            "--repo", "offline-private-repo", "--confirm-live-send",
            "--authorized-by", "offline-test-suite", "--json",
        )
        self.assertEqual(r["mode"], "live_send")
        self.assertTrue(r["sent"])
        self.assertTrue(r["event_id"])
        self.assertTrue(r["github_comment_id"])
        self.assertTrue(r["github_comment_url"])
        self.assertIsNone(r["dot_acked_at"])
        self.assertEqual(self.stats()["created_count"], 1)
        self.assertEqual(self.stats()["post_count"], 1)
        self.assertTrue(json.loads(self.stats()["comments"][0]["body"].split("\n", 1)[1])["test"])
        # 同一 event_id 再补发，不得产生第二条评论
        self.jcall("retry-notify", "--event-id", r["event_id"], "--include-sent", "--force", "--json")
        self.assertEqual(self.stats()["created_count"], 1)

    def test_config_rejects_token_in_file(self):
        p = self.root / "bad.json"
        raw = json.loads(Path(self.cfg_path).read_text(encoding="utf-8"))
        raw["notify"]["github_pr"]["auth"]["token"] = "MUST-NOT-BE-IN-GIT"
        p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        rc, _, err = self.call("doctor", "--json", cfg_path=str(p))
        self.assertEqual(rc, 2)
        self.assertIn("不允许出现", err)


OFFLINE_PAT = "ghp_OFFLINE_DUMMY_CREDENTIAL_MUST_NOT_LEAK"


class TestTokenFileAuth(Base):
    """token_file 认证：凭据只在内存、缺失只留待发送回执、只读核实不产生写操作。"""

    def _auth_cfg(self, auth: dict, name: str = "cfg-tokenfile.json") -> str:
        raw = json.loads(Path(self.cfg_path).read_text(encoding="utf-8"))
        raw["notify"]["github_pr"]["auth"] = auth
        p = self.root / name
        p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return str(p)

    def _pat(self, content: str) -> str:
        p = self.root / "offline.pat"
        p.write_text(content, encoding="utf-8")
        return str(p)

    def _assert_no_secret_on_disk(self, secret: str, extra_files=()) -> None:
        files = ([f for f in Path(self.state).rglob("*") if f.is_file()]
                 if Path(self.state).exists() else [])
        files += [Path(p) for p in extra_files]
        for f in files:
            self.assertNotIn(secret.encode("utf-8"), f.read_bytes(),
                             "Token 泄漏到落盘文件：%s" % f.name)

    @contextlib.contextmanager
    def _using(self, cfg_path: str):
        """临时换配置并移除 env 兜底，确保测的确实是 token_file。"""
        old_cfg, old_tok = self.cfg_path, os.environ.get("DOTQ_GITHUB_TOKEN")
        self.cfg_path = cfg_path
        os.environ.pop("DOTQ_GITHUB_TOKEN", None)
        try:
            yield
        finally:
            self.cfg_path = old_cfg
            if old_tok is not None:
                os.environ["DOTQ_GITHUB_TOKEN"] = old_tok

    def test_token_file_auth_sends_and_never_persists_token(self):
        pat = self._pat("# offline test credential only\n" + OFFLINE_PAT + "\n")
        cfg = self._auth_cfg({"method": "token_file", "token_file": pat})
        with self._using(cfg):
            tid, st = self.run_one("codebuddy", "ok")
        self.assertEqual(st["task"]["state"], "succeeded")
        self.assertIsNotNone(st["stages"]["github_comment_accepted_at"])
        self.assertIsNone(st["stages"]["dot_acked_at"])
        self.assertEqual(self.stats()["created_count"], 1)
        body = self.stats()["comments"][0]["body"]
        self.assertNotIn(OFFLINE_PAT, body)
        self.assertNotIn("offline.pat", body)
        self._assert_no_secret_on_disk(OFFLINE_PAT, [cfg])

    def test_token_file_missing_defers_to_local_queue(self):
        cfg = self._auth_cfg({"method": "token_file",
                              "token_file": str(self.root / "does-not-exist.pat")})
        with self._using(cfg):
            tid, st = self.run_one("agy", "ok")
        self.assertEqual(st["task"]["state"], "succeeded", "通知失败不得改变执行结果")
        self.assertIsNotNone(st["receipt"], "本地回执必须先保存")
        self.assertEqual(st["notification"]["state"], "pending")
        self.assertEqual(st["notification"].get("last_error"), "github_auth_unavailable")
        self.assertIsNone(st["stages"]["notify_sent_at"])
        self.assertIsNone(st["stages"]["github_comment_accepted_at"])
        self.assertEqual(self.stats()["post_count"], 0)

    def test_config_requires_token_file_path(self):
        cfg = self._auth_cfg({"method": "token_file"})
        rc, _, err = self.call("doctor", "--json", cfg_path=cfg)
        self.assertEqual(rc, 2)
        self.assertIn("token_file", err)

    def test_config_still_rejects_plaintext_token(self):
        raw = json.loads(Path(self.cfg_path).read_text(encoding="utf-8"))
        raw["notify"]["github_pr"]["auth"] = {
            "method": "token_file", "token_file": "placeholder", "token": OFFLINE_PAT,
        }
        p = self.root / "bad.json"
        p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        rc, _, err = self.call("doctor", "--json", cfg_path=str(p))
        self.assertEqual(rc, 2)
        self.assertIn("不允许出现", err)

    def test_token_file_expands_env_var(self):
        pat = self._pat(OFFLINE_PAT + "\n")
        cfg = self._auth_cfg({"method": "token_file",
                              "token_file": "$DOTQ_OFFLINE_PAT_FILE"})
        os.environ["DOTQ_OFFLINE_PAT_FILE"] = pat
        try:
            r = self.jcall("doctor", "--probe-github", "--json", cfg_path=cfg)
        finally:
            os.environ.pop("DOTQ_OFFLINE_PAT_FILE", None)
        self.assertTrue(r["notify"]["github_pr"]["auth_probe"]["token_present"])

    def test_doctor_probe_github_is_readonly(self):
        pat = self._pat(OFFLINE_PAT + "\n")
        cfg = self._auth_cfg({"method": "token_file", "token_file": pat})
        plain = self.jcall("doctor", "--json", cfg_path=cfg)
        self.assertIsNone(plain["notify"]["github_pr"]["auth_probe"])
        r = self.jcall("doctor", "--probe-github", "--json", cfg_path=cfg)
        p = r["notify"]["github_pr"]["auth_probe"]
        self.assertTrue(p["token_present"])
        self.assertEqual(p["http_status"], 200)
        self.assertEqual(p["login"], "dotq-bot")
        self.assertEqual(p["pat_kind"], "classic")
        self.assertIn("repo", p["scopes"])
        self.assertEqual(p["token_length"], len(OFFLINE_PAT))
        self.assertNotIn(OFFLINE_PAT, json.dumps(r, ensure_ascii=False))
        self.assertEqual(self.stats()["post_count"], 0)
        self.assertEqual(self.stats()["created_count"], 0)

    def test_retry_with_token_file_finds_lost_comment_without_rerun(self):
        pat = self._pat(OFFLINE_PAT + "\n")
        cfg = self._auth_cfg({"method": "token_file", "token_file": pat})
        self.set_mode("response_lost")
        with self._using(cfg):
            tid, st = self.run_one("codebuddy", "ok")
        self.assertEqual(self.stats()["created_count"], 1, "GitHub 实际已写入评论")
        self.assertIsNone(st["stages"]["github_comment_accepted_at"], "响应丢失不得臆造成功")
        self.set_mode("normal")
        with self._using(cfg):
            self.jcall("retry-notify", "--json")
            st2 = self.jcall("status", "--task-id", tid, "--json")
        self.assertIsNotNone(st2["stages"]["github_comment_accepted_at"])
        self.assertEqual(self.stats()["created_count"], 1, "补发不得产生第二条评论")
        self.assertEqual(len(self.traces()), 1, "补发不得重跑 CLI")


class TestModelSupport(Base):
    """按单模型、CLI 内置备用模型、模型限量阻塞与显式换模型。"""

    def _models_cfg(self, patch: dict, name: str = "cfg-models.json") -> str:
        raw = json.loads(Path(self.cfg_path).read_text(encoding="utf-8"))
        m = raw.setdefault("models", {})
        m.update(patch)
        p = self.root / name
        p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return str(p)

    @contextlib.contextmanager
    def _using(self, cfg_path: str):
        old = self.cfg_path
        self.cfg_path = cfg_path
        try:
            yield
        finally:
            self.cfg_path = old

    def _submit_model(self, tid: str, executor: str = "codebuddy", *extra):
        return self.submit(tid, executor, 0, extra)

    def _run_worker(self):
        return self.jcall("worker", "--once", "--quiet", "--json")

    def _log(self, tid: str) -> str:
        return (Path(self.state) / "logs" / (tid + ".log")).read_text(encoding="utf-8")

    def _machine(self, index: int = 0) -> dict:
        return json.loads(self.stats()["comments"][index]["body"].split("\n", 1)[1])

    def test_submit_model_reaches_cli_receipt_and_comment(self):
        tid = "model-a-1"
        r = self._submit_model(tid, "codebuddy", "--model", "fake-model-a")
        self.assertEqual(r["model"], "fake-model-a")
        self._run_worker()
        st = self.jcall("status", "--task-id", tid, "--json")
        self.assertEqual(st["task"]["state"], "succeeded")
        self.assertEqual(st["task"]["model"], "fake-model-a")
        self.assertEqual(st["receipt"]["model"], "fake-model-a")
        self.assertEqual(self._machine()["model"], "fake-model-a")
        self.assertIn("--model fake-model-a", self._log(tid))
        self.assertIn("<prompt-omitted>", self._log(tid))

    def test_fallback_model_only_injected_for_supported_executor(self):
        tid1 = "fb-cb"
        self._submit_model(tid1, "codebuddy", "--model", "fake-model-a",
                           "--fallback-model", "fake-model-c")
        self._run_worker()
        self.assertIn("--fallback-model fake-model-c", self._log(tid1))
        self.reset_server()
        tid2 = "fb-agy"
        self._submit_model(tid2, "agy", "--model", "fake-model-a",
                           "--fallback-model", "fake-model-c")
        self._run_worker()
        self.assertIn("--model fake-model-a", self._log(tid2))
        self.assertNotIn("--fallback-model", self._log(tid2))

    def test_unknown_model_id_rejected(self):
        rc, _, err = self.call(
            "submit", "--task-id", "bad-model", "--executor", "codebuddy",
            "--repo", str(self.repo), "--branch", "feat/dotq-test",
            "--base-sha", self.sha, "--worktree", str(self.wts[0]),
            "--spec", "x", "--model", "no-such-model", "--json")
        self.assertEqual(rc, 1)
        self.assertIn("不在 CLI 列出的清单里", err)
        self.assertEqual(self.jcall("list", "--json")["count"], 0)

    def test_models_command_is_readonly(self):
        r = self.jcall("models", "--json")
        self.assertIn("fake-model-a", r["executors"]["codebuddy"]["available_models"])
        self.assertFalse(r["policy"])
        self.assertEqual(self.stats()["post_count"], 0)
        d = self.jcall("doctor", "--list-models", "--json")
        self.assertIn("codebuddy", d["models"])

    def test_model_quota_is_distinct_state_with_suggestion(self):
        os.environ["DOTQ_FAKE_MODE"] = "model_quota"
        tid = "mq-1"
        self._submit_model(tid, "codebuddy", "--model", "fake-model-a")
        self._run_worker()
        st = self.jcall("status", "--task-id", tid, "--json")
        self.assertEqual(st["task"]["state"], "model_quota_exceeded")
        self.assertEqual(st["task"]["suggested_model"], "fake-model-b")
        self.assertEqual(st["receipt"]["suggested_model"], "fake-model-b")
        m = self._machine()
        self.assertEqual(m["status"], "model_quota_exceeded")
        self.assertEqual(m["suggested_model"], "fake-model-b")
        self.assertEqual(len(self.traces()), 1)

    def test_model_quota_does_not_auto_rerun_by_default(self):
        os.environ["DOTQ_FAKE_MODE"] = "model_quota"
        tid = "mq-2"
        self._submit_model(tid, "codebuddy", "--model", "fake-model-a")
        self._run_worker()
        self.assertEqual(self.jcall("list", "--json")["count"], 1)
        self.assertEqual(len(self.traces()), 1)
        self.assertFalse(self.jcall("models", "--json")["policy"])

    def test_switch_model_creates_linked_new_task_without_rerun(self):
        os.environ["DOTQ_FAKE_MODE"] = "model_quota"
        tid = "mq-3"
        self._submit_model(tid, "codebuddy", "--model", "fake-model-a")
        self._run_worker()
        r = self.jcall("switch-model", "--task-id", tid, "--model", "fake-model-c",
                       "--authorized-by", "offline-suite", "--new-task-id", "mq-3-new", "--json")
        self.assertEqual(r["state"], "queued")
        self.assertEqual(r["parent_task_id"], tid)
        old = self.jcall("status", "--task-id", tid, "--json")
        self.assertEqual(old["task"]["state"], "model_quota_exceeded")
        self.assertEqual(old["receipt"]["model"], "fake-model-a")
        self.assertEqual(len(self.traces()), 1, "switch-model 不得自动执行")
        os.environ["DOTQ_FAKE_MODE"] = "ok"
        self._run_worker()
        st = self.jcall("status", "--task-id", "mq-3-new", "--json")
        self.assertEqual(st["task"]["state"], "succeeded")
        self.assertEqual(st["receipt"]["model"], "fake-model-c")
        self.assertEqual(len(self.traces()), 2)

    def test_switch_model_guards(self):
        tid, _ = self.run_one("codebuddy", "ok")
        rc, _, err = self.call("switch-model", "--task-id", tid,
                               "--model", "fake-model-c", "--authorized-by", "suite", "--json")
        self.assertEqual(rc, 1)
        self.assertIn("只有 model_quota_exceeded", err)
        os.environ["DOTQ_FAKE_MODE"] = "model_quota"
        tid2 = "mq-4"
        self._submit_model(tid2, "codebuddy", "--model", "fake-model-a")
        self._run_worker()
        rc2, _, err2 = self.call("switch-model", "--task-id", tid2,
                                 "--model", "fake-model-c", "--authorized-by", "", "--json")
        self.assertEqual(rc2, 1)
        self.assertEqual(len(self.traces()), 2)

    def test_auto_switch_only_when_explicitly_enabled(self):
        cfg = self._models_cfg({
            "auto_switch_on_model_quota": True,
            "fallback_models": ["fake-model-c"],
            "max_auto_switches": 1,
        })
        os.environ["DOTQ_FAKE_MODE"] = "model_quota"
        tid = "auto-1"
        with self._using(cfg):
            self._submit_model(tid, "codebuddy", "--model", "fake-model-a")
            self._run_worker()
            tasks = self.jcall("list", "--json")["tasks"]
            self.assertEqual(len(tasks), 2)
            new = [t for t in tasks if t["id"] != tid][0]
            self.assertEqual(new["state"], "queued")
            self.assertEqual(new["model"], "fake-model-c")
            self.assertEqual(new["parent_task_id"], tid)
            self.assertEqual(len(self.traces()), 1, "自动切换只入队，不自动执行")
            # 新单再次限量时受 max_auto_switches 限制，不得无限链式新建
            self._run_worker()
            self.assertEqual(self.jcall("list", "--json")["count"], 2)

    def test_parse_quota_and_auth_priority(self):
        from dotq import executors
        sample = ("Gemini Models\tWeekly Limit Remaining\t4%\t2026-12-08T10:03:41Z\n"
                  "Claude and GPT models\tWeekly Limit Remaining\t50%\t2026-12-08T11:27:38Z\n")
        q = executors.parse_quota(sample)
        self.assertEqual(len(q), 2)
        self.assertEqual(q[0]["remaining_pct"], 4.0)
        self.assertEqual(q[0]["group"], "Gemini Models")
        cfg = load_config(self.cfg_path)
        kind, sug = executors.classify_detail(
            "401 authentication required; model quota exceeded, switch to model fake-model-b",
            cfg, ["fake-model-b"])
        self.assertEqual(kind, "not_logged_in")
        self.assertIsNone(sug)


class TestEffortSupport(Base):
    """思考等级：按单可选、原生支持才用、不支持明确显示、请求与确认分开记录。"""

    def _cfg_patch(self, patch: dict, name: str = "cfg-effort.json") -> str:
        raw = json.loads(Path(self.cfg_path).read_text(encoding="utf-8"))
        for nm, values in patch.items():
            raw["executors"][nm].update(values)
        p = self.root / name
        p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return str(p)

    @contextlib.contextmanager
    def _using(self, cfg_path: str):
        old = self.cfg_path
        self.cfg_path = cfg_path
        try:
            yield
        finally:
            self.cfg_path = old

    def _log(self, tid: str) -> str:
        return (Path(self.state) / "logs" / (tid + ".log")).read_text(encoding="utf-8")

    def _machine(self, index: int = 0) -> dict:
        return json.loads(self.stats()["comments"][index]["body"].split("\n", 1)[1])

    def _worker(self):
        return self.jcall("worker", "--once", "--quiet", "--json")

    def _worker_all(self):
        return self.jcall("worker", "--max-parallel", "2", "--quiet", "--json")

    def _status(self, tid: str) -> dict:
        return self.jcall("status", "--task-id", tid, "--json")

    def test_no_effort_request_is_not_injected(self):
        tid = "eff-none"
        r = self.submit(tid, "codebuddy", 0)
        self.assertIsNone(r["requested_effort"])
        self.assertIsNone(r["confirmed_effort"])
        self.assertEqual(r["effort_status"], "not_requested")
        self.assertEqual(r["effort_label"], "未请求")
        self.assertTrue(r["will_execute_cli"])
        self._worker()
        st = self._status(tid)
        self.assertEqual(st["task"]["state"], "succeeded")
        self.assertNotIn("--effort", self._log(tid))
        self.assertIsNone(st["receipt"]["confirmed_effort"])
        self.assertEqual(st["receipt"]["effort_status"], "not_requested")
        m = self._machine()
        self.assertIsNone(m["requested_effort"])
        self.assertIsNone(m["confirmed_effort"])
        self.assertIsNone(m["effort"])
        self.assertEqual(m["effort_label"], "未请求")

    def test_native_effort_requested_then_confirmed(self):
        tid = "eff-1"
        r = self.submit(tid, "codebuddy", 0,
                        ("--model", "fake-model-a", "--effort", "high"))
        self.assertEqual(r["requested_effort"], "high")
        self.assertEqual(r["effort_status"], "native_supported")
        self.assertIsNone(r["confirmed_effort"], "派单时不得提前声称已确认")
        self._worker()
        st = self._status(tid)
        self.assertEqual(st["task"]["state"], "succeeded")
        self.assertEqual(st["task"]["requested_effort"], "high")
        self.assertEqual(st["task"]["confirmed_effort"], "high")
        self.assertEqual(st["receipt"]["requested_effort"], "high")
        self.assertEqual(st["receipt"]["confirmed_effort"], "high")
        self.assertEqual(st["receipt"]["effort"], "high")
        self.assertEqual(st["receipt"]["effort_status"], "native_supported")
        m = self._machine()
        self.assertEqual(m["requested_effort"], "high")
        self.assertEqual(m["confirmed_effort"], "high")
        self.assertIn("--effort high", self._log(tid))
        self.assertIn("--model fake-model-a", self._log(tid))
        self.assertIn("<prompt-omitted>", self._log(tid))
        traces = self.traces()
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["effort_value"], "high")
        self.assertFalse(traces[0]["prompt_mentions_effort"], "不得把档位塞进提示词")

    def test_minimal_supported_only_on_codebuddy(self):
        cb = self.submit("eff-min-cb", "codebuddy", 1, ("--effort", "minimal"))
        ag = self.submit("eff-min-ag", "agy", 2, ("--effort", "minimal"))
        self.assertEqual(cb["effort_status"], "native_supported")
        self.assertEqual(ag["effort_status"], "unsupported")
        self.assertEqual(ag["effort_label"], "不支持")
        self.assertIsNone(ag["confirmed_effort"])
        self.assertFalse(ag["will_execute_cli"])
        self._worker_all()
        st_cb, st_ag = self._status("eff-min-cb"), self._status("eff-min-ag")
        self.assertEqual(st_cb["receipt"]["confirmed_effort"], "minimal")
        self.assertEqual(st_ag["task"]["state"], "failed")
        self.assertIn("effort_unsupported_cli_not_executed", st_ag["task"]["reason"])
        self.assertEqual(st_ag["receipt"]["requested_effort"], "minimal")
        self.assertIsNone(st_ag["receipt"]["confirmed_effort"])
        self.assertEqual(st_ag["receipt"]["effort_label"], "不支持")
        self.assertEqual(len(self.traces()), 1, "不支持的单绝不调用 CLI")
        rc, out, _ = self.call("status", "--task-id", "eff-min-ag")
        self.assertEqual(rc, 0)
        self.assertIn("不支持", out)

    def test_unsupported_never_switches_model_or_touches_prompt(self):
        tid = "eff-unsup-model"
        r = self.submit(tid, "agy", 0, ("--model", "fake-model-a", "--effort", "minimal"))
        self.assertEqual(r["effort_status"], "unsupported")
        self._worker()
        st = self._status(tid)
        self.assertEqual(st["task"]["state"], "failed")
        self.assertEqual(st["task"]["model"], "fake-model-a")
        self.assertIsNone(st["task"]["suggested_model"])
        m = self._machine()
        self.assertEqual(m["model"], "fake-model-a")
        self.assertEqual(m["effort_status"], "unsupported")
        self.assertIn("不换模型", m["effort_note"])
        self.assertIn("不改提示词", m["effort_note"])
        self.assertEqual(len(self.traces()), 0)
        self.assertEqual(self.jcall("list", "--json")["count"], 1,
                         "不支持不得自动建换模型新单")

    def test_cli_reported_effort_is_used_as_confirmed(self):
        os.environ["DOTQ_FAKE_EFFORT_REPORT"] = "xhigh"
        tid = "eff-report"
        self.submit(tid, "codebuddy", 0, ("--effort", "high"))
        self._worker()
        rec = self._status(tid)["receipt"]
        self.assertEqual(rec["requested_effort"], "high")
        self.assertEqual(rec["confirmed_effort"], "xhigh", "CLI 回报的档位优先")
        self.assertIn("CLI 输出回报", rec["effort_note"])
        self.assertEqual(self._machine()["confirmed_effort"], "xhigh")

    def test_cli_rejected_effort_is_marked_unsupported(self):
        os.environ["DOTQ_FAKE_EFFORT_REJECT"] = "1"
        tid = "eff-reject"
        self.submit(tid, "codebuddy", 0, ("--effort", "high"))
        self._worker()
        rec = self._status(tid)["receipt"]
        self.assertEqual(rec["effort_status"], "unsupported")
        self.assertEqual(rec["effort_label"], "不支持")
        self.assertIsNone(rec["confirmed_effort"])
        self.assertIn("CLI 拒绝", rec["effort_note"])

    def test_cancel_does_not_claim_confirmed_effort(self):
        tid = "eff-cancel"
        self.submit(tid, "codebuddy", 0, ("--effort", "high"))
        self.jcall("cancel", "--task-id", tid, "--json")
        rec = self._status(tid)["receipt"]
        self.assertEqual(rec["requested_effort"], "high")
        self.assertIsNone(rec["confirmed_effort"])
        self.assertEqual(rec["effort_status"], "not_confirmed")
        self.assertEqual(len(self.traces()), 0)

    def test_blocked_run_does_not_claim_confirmed_effort(self):
        os.environ["DOTQ_FAKE_MODE"] = "quota"
        tid = "eff-quota"
        self.submit(tid, "codebuddy", 0, ("--effort", "high"))
        self._worker()
        st = self._status(tid)
        self.assertEqual(st["task"]["state"], "quota_exceeded")
        self.assertEqual(st["receipt"]["requested_effort"], "high")
        self.assertIsNone(st["receipt"]["confirmed_effort"])
        self.assertEqual(st["receipt"]["effort_status"], "not_confirmed")

    def test_config_default_effort_is_deprecated(self):
        cfg = self._cfg_patch({"agy": {"effort": "medium"}})
        rc, _, err = self.call("status", "--json", cfg_path=cfg)
        self.assertEqual(rc, 2)
        self.assertIn("已废弃", err)
        self.assertIn("submit --effort", err)

    def test_extra_args_effort_deduplicated(self):
        cfg = self._cfg_patch({"codebuddy": {
            "extra_args": ["--max-turns", "1", "--effort", "low"]}})
        with self._using(cfg):
            tid = "eff-dedup"
            self.submit(tid, "codebuddy", 0, ("--effort", "high"))
            self._worker()
            log = self._log(tid)
            self.assertIn("--effort high", log)
            self.assertNotIn("--effort low", log)
            self.assertEqual(log.count("--effort high"), 1)

    def test_switch_model_inherits_and_overrides_requested_effort(self):
        os.environ["DOTQ_FAKE_MODE"] = "model_quota"
        tid = "eff-sw"
        self.submit(tid, "codebuddy", 0,
                    ("--model", "fake-model-a", "--effort", "high"))
        self._worker()
        r1 = self.jcall("switch-model", "--task-id", tid,
                        "--model", "fake-model-c", "--authorized-by", "suite",
                        "--new-task-id", "eff-sw-a", "--json")
        self.assertEqual(r1["requested_effort"], "high")
        self.assertEqual(r1["effort_status"], "native_supported")
        self.assertIsNone(r1["confirmed_effort"])
        r2 = self.jcall("switch-model", "--task-id", tid,
                        "--model", "fake-model-b", "--effort", "low",
                        "--authorized-by", "suite",
                        "--new-task-id", "eff-sw-b", "--json")
        self.assertEqual(r2["requested_effort"], "low")
        self.assertIsNone(r2["confirmed_effort"])
        r3 = self.jcall("switch-model", "--task-id", tid,
                        "--model", "fake-model-c", "--effort", "nonsense",
                        "--authorized-by", "suite", "--new-task-id", "eff-sw-c", "--json")
        self.assertEqual(r3["requested_effort"], "nonsense")
        self.assertEqual(r3["effort_status"], "unsupported")
        self.assertEqual(len(self.traces()), 1, "switch-model 不得执行 CLI")

    def test_models_and_doctor_list_efforts_readonly(self):
        r = self.jcall("models", "--json")
        cb, ag = r["executors"]["codebuddy"], r["executors"]["agy"]
        self.assertTrue(cb["supports_effort"])
        self.assertTrue(ag["supports_effort"])
        self.assertEqual(cb["effort_support_label"], "支持（CLI 原生参数）")
        self.assertEqual(cb["effort_levels_source"], "cli_help")
        self.assertIn("minimal", cb["effort_levels"])
        self.assertNotIn("minimal", ag["effort_levels"])
        self.assertEqual(cb["available_efforts"],
                         ["minimal", "low", "medium", "high", "xhigh", "max"])
        self.assertTrue(cb["effort_flag_supported"])
        d = self.jcall("doctor", "--list-models", "--json")
        self.assertIn("effort_support_label", d["models"]["agy"])
        self.assertEqual(self.stats()["post_count"], 0)

    def test_parse_help_efforts(self):
        from dotq import executors
        cb = ("  --effort <level>  Reasoning effort level "
              "(minimal, low, medium, high, xhigh, max)")
        ag = ("  --effort   Reasoning effort for the current CLI session "
              "(low|medium|high|xhigh|max)")
        self.assertEqual(executors._parse_help_efforts(cb),
                         ["minimal", "low", "medium", "high", "xhigh", "max"])
        self.assertEqual(executors._parse_help_efforts(ag),
                         ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(executors._parse_help_efforts("nothing here"), [])

    def test_cli_help_levels_are_authoritative_over_config(self):
        cfg = self._cfg_patch({"agy": {
            "supported_efforts": ["minimal", "low", "medium", "high", "xhigh", "max"]}})
        with self._using(cfg):
            r = self.submit("eff-authority", "agy", 0, ("--effort", "minimal"))
            self.assertEqual(r["effort_status"], "unsupported",
                             "CLI --help 只有 5 档时，配置多写 minimal 也不能算支持")
            self.assertEqual(r["effort_label"], "不支持")

    def test_missing_effort_flag_shows_unsupported(self):
        cfg = self._cfg_patch({"agy": {"effort_flag": None}})
        with self._using(cfg):
            r = self.submit("eff-noflag", "agy", 0, ("--effort", "high"))
            self.assertEqual(r["effort_status"], "unsupported")
            self.assertIn("effort_flag", r["effort_note"])
            self.assertFalse(r["will_execute_cli"])
            self._worker()
            rec = self._status("eff-noflag")["receipt"]
            self.assertEqual(rec["effort_label"], "不支持")
            self.assertIsNone(rec["confirmed_effort"])
            self.assertEqual(len(self.traces()), 0)

    def test_cli_without_effort_flag_shows_unsupported(self):
        os.environ["DOTQ_FAKE_NO_EFFORT_HELP"] = "1"
        m = self.jcall("models", "--json")["executors"]["agy"]
        self.assertFalse(m["supports_effort"])
        self.assertEqual(m["effort_support_label"], "不支持")
        r = self.submit("eff-nohelpflag", "agy", 0, ("--effort", "high"))
        self.assertEqual(r["effort_status"], "unsupported")
        self.assertEqual(r["effort_label"], "不支持")

    def test_no_level_list_shows_unconfirmed(self):
        os.environ["DOTQ_FAKE_EFFORT_HELP_NO_LEVELS"] = "1"
        cfg = self._cfg_patch({"codebuddy": {"supported_efforts": []}})
        with self._using(cfg):
            r = self.submit("eff-nolevel", "codebuddy", 0, ("--effort", "high"))
            self.assertEqual(r["effort_status"], "not_confirmed")
            self.assertEqual(r["effort_label"], "未确认")
            self.assertFalse(r["will_execute_cli"])
            self._worker()
            st = self._status("eff-nolevel")
            self.assertEqual(st["task"]["state"], "failed")
            self.assertIsNone(st["receipt"]["confirmed_effort"])
            self.assertEqual(len(self.traces()), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
