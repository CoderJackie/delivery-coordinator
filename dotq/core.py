"""dotq 核心状态机。

状态：
  queued / running                      非终态
  succeeded / failed / timeout / cancelled / interrupted   终态
  not_logged_in / quota_exceeded / model_quota_exceeded / permission_denied / executor_missing  阻塞态

三阶段分别落库，互不代替：
  execution_finished -> receipts + tasks.ended_at
  notify_sent        -> notifications.sent_at
  dot_acked          -> notifications.dot_acked_at（仅显式确认）
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from . import executors, gitops
from .config import DEFAULT_CONFIG
from .notify import make_adapter
from .store import Store, dumps
from .util import (
    argv_for_log,
    atomic_write_json,
    event_id_for,
    iso,
    kill_process_tree,
    normalize_key,
    now,
    scrub_log_file,
    short_id,
    short_reason,
)

TERMINAL_STATES = {
    "succeeded", "failed", "timeout", "cancelled", "interrupted",
    "not_logged_in", "quota_exceeded", "model_quota_exceeded",
    "permission_denied", "executor_missing",
}

PUBLIC_TASK_FIELDS = (
    "id", "executor", "repo", "branch", "base_sha", "worktree", "timeout_sec",
    "state", "created_at", "started_at", "ended_at", "result", "reason",
    "commit_sha", "new_commits", "cli_exit_code", "cli_version", "attempt",
    "receipt_event_id", "model", "fallback_model", "parent_task_id", "suggested_model",
    "effort", "requested_effort", "confirmed_effort", "effort_status", "effort_note",
)


def public_task(row: dict) -> dict:
    out = {k: row.get(k) for k in PUBLIC_TASK_FIELDS}
    for k in ("created_at", "started_at", "ended_at"):
        out[k] = iso(out[k])
    # 老库行没有新字段：按旧 effort 值降级成「未确认」，绝不把旧值冒充已确认档位。
    if not out.get("effort_status"):
        if out.get("requested_effort") or out.get("effort"):
            out["effort_status"] = "not_confirmed"
            out["effort_label"] = "未确认"
            out["effort_note"] = "旧版台账未区分请求与确认，不声称该档位已生效"
        else:
            out["effort_status"] = "not_requested"
            out["effort_label"] = "未请求"
            out["effort_note"] = None
    else:
        out["effort_label"] = executors.EFFORT_STATUS_LABELS.get(out["effort_status"], "未确认")
    return out


class Core:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.store = Store(cfg["state_dir"])
        self.adapter = make_adapter(cfg)
        self._probe_cache: dict[str, dict] = {}

    # ------------------------------------------------------------------ submit
    def _validate_model(self, executor: str, *values: str | None,
                        info: dict | None = None) -> None:
        """只有拿到 CLI 实际列出的清单才校验；拿不到就放行，绝不臆造模型 ID。"""
        info = info or self._probe(executor, with_models=True)
        known = [str(x) for x in (info.get("available_models") or [])]
        known += [str(x) for x in self.cfg["models"].get("known_models", [])]
        if not known:
            return
        allowed = {x.lower() for x in known}
        for v in values:
            if v and str(v).strip().lower() not in allowed:
                raise ValueError(
                    "模型 ID 不在 CLI 列出的清单里：%s；可用：%s" %
                    (v, ", ".join(sorted(allowed))[:400])
                )

    def _resolve_effort(self, executor: str, requested: str | None,
                        info: dict | None = None) -> dict:
        """用 CLI --help 的真实能力（优先）判定这一档是否原生支持。"""
        info = info or self._probe(executor)
        return executors.resolve_effort(self.cfg["executors"][executor], info, requested)

    @staticmethod
    def _effort_cols(eff: dict) -> tuple:
        """与 tasks 表 INSERT/UPDATE 的列顺序严格一致：effort 兼容别名在前。"""
        pub = executors.public_effort_fields(eff)
        return (pub["effort"], pub["requested_effort"], pub["confirmed_effort"],
                pub["effort_status"], pub["effort_note"])

    @staticmethod
    def _effort_from_task(t: dict) -> dict:
        """未在 run_task 里确认过（取消/中断/CLI 缺失）的收口：不虚报已生效。"""
        req = t["requested_effort"] or None
        if not req:
            return executors.resolve_effort({}, None, None)
        status = t["effort_status"] or "not_confirmed"
        if status == "native_supported":
            status = "not_confirmed"   # 只是派单时预判支持，CLI 还没确认
        return executors._effort_result(
            status, req, None,
            "CLI 未执行完成或未确认；不声称思考等级已生效、未换模型、未改提示词")

    def submit(self, p: dict) -> dict:
        task_id = str(p.get("task_id") or short_id("task-"))
        for key in ("executor", "repo", "branch", "base_sha", "worktree", "spec"):
            if not p.get(key):
                raise ValueError("缺少必需参数：%s" % key)
        if p["executor"] not in self.cfg["executors"]:
            raise ValueError("未知执行器 %s；可用：%s" % (p["executor"], sorted(self.cfg["executors"])))
        spec = str(p["spec"])
        if not spec.strip():
            raise ValueError("任务说明不能为空")
        model = str(p["model"]).strip() if p.get("model") else None
        fallback_model = str(p["fallback_model"]).strip() if p.get("fallback_model") else None
        # 思考等级只按任务指定、可不填：请求的等级原样留档，绝不套用隐藏默认值。
        requested_effort = str(p["effort"]).strip().lower() if p.get("effort") else None
        probe_info = self._probe(p["executor"], with_models=True)
        self._validate_model(p["executor"], model, fallback_model, info=probe_info)
        eff = self._resolve_effort(p["executor"], requested_effort, info=probe_info)
        effort_cols = self._effort_cols(eff)
        repo = str(Path(str(p["repo"])).expanduser().resolve())
        worktree = str(Path(str(p["worktree"])).expanduser().resolve())
        gt = float(self.cfg["limits"]["git_timeout_sec"])
        gitops.verify_repo(repo, gt)
        gitops.verify_commit(repo, str(p["base_sha"]), gt)
        if p.get("create_worktree") and not Path(worktree).exists():
            gitops.create_worktree(repo, worktree, str(p["branch"]), str(p["base_sha"]), 60)
        info = gitops.worktree_info(worktree, gt)
        if info["head"] != str(p["base_sha"]):
            # 起点 SHA 用于交付核验；不一致只记录，不擅自 reset / checkout。
            pass
        delivery = p.get("delivery") or {"require_commit": False}
        timeout = float(p.get("timeout_sec") or self.cfg["limits"]["default_timeout_sec"])
        if timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        ts = now()
        with self.store.transaction() as con:
            try:
                con.execute(
                    """INSERT INTO tasks
                    (id, executor, repo, branch, base_sha, worktree, worktree_key,
                     spec, delivery_json, timeout_sec, state, created_at, attempt,
                     model, fallback_model, parent_task_id,
                     effort, requested_effort, confirmed_effort, effort_status, effort_note)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?)""",
                    (
                        task_id, p["executor"], repo, str(p["branch"]), str(p["base_sha"]),
                        worktree, normalize_key(worktree), spec, dumps(delivery),
                        timeout, "queued", ts, model, fallback_model,
                        p.get("parent_task_id"), *effort_cols,
                    ),
                )
            except Exception as e:
                if "UNIQUE" in str(e).upper():
                    raise ValueError("任务 ID 已存在：%s" % task_id) from e
                raise
        res = {"task_id": task_id, "state": "queued", "worktree_key": normalize_key(worktree),
               "start_head": info["head"], "model": model,
               "fallback_model": fallback_model}
        res.update(executors.public_effort_fields(eff))
        # 不支持/未确认时明确写出，且这单绝不会执行 CLI（见 run_task）。
        res["will_execute_cli"] = eff["effort_status"] not in ("unsupported", "not_confirmed")
        return res

    # ------------------------------------------------------------------- claim
    def _cleanup_orphan_locks(self, con) -> None:
        con.execute(
            "DELETE FROM worktree_locks WHERE task_id NOT IN (SELECT id FROM tasks WHERE state='running')"
        )

    def claim(self, owner: str, executor_filter: str | None = None) -> dict | None:
        """原子领取：worktree 主键锁 + queued->running，跨进程安全。"""
        t0 = now()
        with self.store.transaction() as con:
            self._cleanup_orphan_locks(con)
            rows = con.execute(
                "SELECT * FROM tasks WHERE state='queued' ORDER BY created_at, rowid"
            ).fetchall()
            for r in rows:
                if executor_filter and r["executor"] != executor_filter:
                    continue
                key = r["worktree_key"]
                if con.execute("SELECT 1 FROM worktree_locks WHERE worktree_key=?", (key,)).fetchone():
                    continue  # 同一 worktree 已有一单在跑
                lease = t0 + float(r["timeout_sec"]) + float(self.cfg["limits"]["lease_grace_sec"])
                con.execute(
                    "INSERT INTO worktree_locks(worktree_key, task_id, owner, acquired_at) VALUES (?,?,?,?)",
                    (key, r["id"], owner, t0),
                )
                cur = con.execute(
                    """UPDATE tasks SET state='running', started_at=?, lease_owner=?,
                       lease_until=?, attempt=attempt+1
                       WHERE id=? AND state='queued'""",
                    (t0, owner, lease, r["id"]),
                )
                if cur.rowcount != 1:
                    con.execute("DELETE FROM worktree_locks WHERE worktree_key=? AND task_id=?", (key, r["id"]))
                    continue
                return dict(con.execute("SELECT * FROM tasks WHERE id=?", (r["id"],)).fetchone())
        return None

    def _renew_lease(self, task_id: str, owner: str, timeout_sec: float) -> None:
        with self.store.transaction() as con:
            con.execute(
                "UPDATE tasks SET lease_until=? WHERE id=? AND state='running' AND lease_owner=?",
                (now() + timeout_sec + float(self.cfg["limits"]["lease_grace_sec"]), task_id, owner),
            )

    # ---------------------------------------------------------------- finalize
    def finalize(
        self,
        task_id: str,
        state: str,
        reason: str,
        *,
        commit_sha: str | None = None,
        new_commits: int = 0,
        cli_exit_code: int | None = None,
        cli_version: str | None = None,
        log_path: str | None = None,
        suggested_model: str | None = None,
        effort: dict | None = None,
    ) -> dict:
        """原子收口：回执 + 任务终态 + 待发送通知在同一事务内落库，然后才发通知。

        effort 由 run_task 在 CLI 执行后确认过；没传就按「CLI 未确认」处理，
        绝不把请求档位直接写成实际生效档位。
        """
        eid = event_id_for(task_id)
        ended = now()
        with self.store.transaction() as con:
            t = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not t:
                raise ValueError("任务不存在：%s" % task_id)
            if t["receipt_event_id"]:
                old = con.execute("SELECT payload_json FROM receipts WHERE event_id=?", (eid,)).fetchone()
                return json.loads(old["payload_json"]) if old else {"event_id": eid}

            eff = effort or self._effort_from_task(t)
            effort_cols = self._effort_cols(eff)
            # 白名单回执：绝不含任务正文、日志、Token、环境变量。
            payload = {
                "schema_version": 1,
                "event_id": eid,
                "task_id": task_id,
                "executor": t["executor"],
                "branch": t["branch"],
                "commit_sha": commit_sha,
                "new_commits": int(new_commits or 0),
                "result": state,
                "ended_at": iso(ended),
                "reason": short_reason(reason),
                "model": t["model"] or None,
                "suggested_model": suggested_model or t["suggested_model"] or None,
            }
            # 请求的等级 / 实际确认的等级分开记；effort 是旧字段的兼容别名。
            payload.update(executors.public_effort_fields(eff))
            con.execute(
                """INSERT OR IGNORE INTO receipts
                (event_id, task_id, executor, branch, commit_sha, result, ended_at, reason, created_at, payload_json)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (eid, task_id, t["executor"], t["branch"], commit_sha, state,
                 iso(ended), short_reason(reason), ended, dumps(payload)),
            )
            con.execute(
                "INSERT OR IGNORE INTO events(event_id, task_id, kind, created_at, detail) VALUES (?,?,?,?,?)",
                (eid, task_id, "execution_finished", ended, state),
            )
            con.execute(
                """INSERT OR IGNORE INTO notifications
                (event_id, task_id, state, adapter, endpoint, attempts, created_at, payload_json)
                VALUES (?,?,?,?,?,0,?,?)""",
                (eid, task_id, "pending", self.adapter.name, "", ended, dumps(payload)),
            )
            con.execute(
                """UPDATE tasks SET state=?, result=?, reason=?, ended_at=?, commit_sha=?,
                   new_commits=?, cli_exit_code=?, cli_version=?, log_path=?, receipt_event_id=?,
                   suggested_model=?,
                   effort=?, requested_effort=?, confirmed_effort=?, effort_status=?, effort_note=?
                   WHERE id=?""",
                (state, state, short_reason(reason), ended, commit_sha, int(new_commits or 0),
                 cli_exit_code, cli_version, log_path, eid,
                 suggested_model or t["suggested_model"], *effort_cols, task_id),
            )
            con.execute("DELETE FROM worktree_locks WHERE task_id=?", (task_id,))

        # 原子写一份人类可读的本地回执文件（先落盘，后发送）。
        atomic_write_json(self.store.receipt_dir / (task_id + ".json"), payload)
        if self.cfg["notify"].get("auto_send", True):
            self.deliver(eid)
        return payload

    # ------------------------------------------------------------------ notify
    def deliver(self, event_id: str, force: bool = False) -> dict:
        row = self.store.one("SELECT * FROM notifications WHERE event_id=?", (event_id,))
        if not row:
            return {"event_id": event_id, "status": "missing"}
        if row["state"] == "acked":
            return {"event_id": event_id, "status": "already_acked"}
        if row["state"] == "sent" and not force:
            return {"event_id": event_id, "status": "dedup_skipped"}

        if self.adapter.name == "null":
            with self.store.transaction() as con:
                con.execute(
                    "UPDATE notifications SET state='pending', endpoint=?, attempts=attempts+1 WHERE event_id=? AND state!='acked'",
                    ("local_pending_queue", event_id),
                )
                con.execute(
                    "INSERT OR IGNORE INTO events(event_id, task_id, kind, created_at, detail) VALUES (?,?,?,?,?)",
                    (event_id + ":notify_skipped", row["task_id"], "notify_skipped", now(),
                     "no_confirmed_dot_channel"),
                )
            return {"event_id": event_id, "status": "no_confirmed_channel_pending"}

        payload = json.loads(row["payload_json"])
        res = self.adapter.send(payload, event_id)
        if res.ok:
            with self.store.transaction() as con:
                con.execute(
                    """UPDATE notifications SET state='sent', sent_at=?, attempts=attempts+1,
                       last_error=NULL, endpoint=?, ext_id=COALESCE(?, ext_id),
                       ext_url=COALESCE(?, ext_url), ext_account=COALESCE(?, ext_account)
                       WHERE event_id=? AND state!='acked'""",
                    (now(), res.endpoint, res.ext_id, res.ext_url, res.ext_account, event_id),
                )
                con.execute(
                    "INSERT OR IGNORE INTO events(event_id, task_id, kind, created_at, detail) VALUES (?,?,?,?,?)",
                    (event_id + ":notify_sent", row["task_id"], "notify_sent", now(),
                     res.endpoint + ("#comment-" + res.ext_id if res.ext_id else "")),
                )
            if res.ack_proof:
                self._set_dot_ack(event_id, "http_round_trip", str(res.ack_proof)[:200])
            return {
                "event_id": event_id, "status": "sent", "endpoint": res.endpoint,
                "github_comment_id": res.ext_id, "github_comment_url": res.ext_url,
                "github_sender": res.ext_account,
                "simulated": bool(res.extra.get("simulated")),
                "deduped": bool(res.extra.get("deduped")),
            }
        deferred = res.error in {
            "github_pr_target_not_configured", "github_auth_unavailable", "sender_login_unresolved",
            "no_confirmed_dot_channel",
        }
        if deferred:
            # 未配置入口/认证不可用：保留在待发送队列，不算发送失败重试风暴。
            with self.store.transaction() as con:
                con.execute(
                    """UPDATE notifications SET state='pending', attempts=attempts+1,
                       last_error=?, endpoint=? WHERE event_id=? AND state!='acked'""",
                    (short_reason(res.error), res.endpoint, event_id),
                )
            return {"event_id": event_id, "status": "deferred_pending", "error": short_reason(res.error)}
        with self.store.transaction() as con:
            con.execute(
                """UPDATE notifications SET state='failed', attempts=attempts+1, last_error=?, endpoint=?
                   WHERE event_id=? AND state!='acked'""",
                (short_reason(res.error), res.endpoint, event_id),
            )
        return {"event_id": event_id, "status": "failed", "error": short_reason(res.error)}

    def _set_dot_ack(self, event_id: str, source: str, proof: str) -> None:
        row = self.store.one("SELECT * FROM notifications WHERE event_id=?", (event_id,))
        if not row or row["state"] != "sent":
            return
        with self.store.transaction() as con:
            con.execute(
                """UPDATE notifications SET state='acked', dot_acked_at=?, dot_ack_source=?, dot_ack_proof=?
                   WHERE event_id=?""",
                (now(), source, proof, event_id),
            )
            con.execute(
                "INSERT OR IGNORE INTO events(event_id, task_id, kind, created_at, detail) VALUES (?,?,?,?,?)",
                (event_id + ":dot_acked", row["task_id"], "dot_acked", now(), source),
            )

    def ack(self, event_id: str, source: str, proof: str) -> dict:
        """显式登记「Dot 已收到」。本地模拟来源一律拒绝。"""
        if not source or source.strip().lower() in {"local", "simulate", "simulated", "mock", "fake", "test", "file"}:
            raise ValueError("本地模拟成功不得记为 Dot 已收到；请提供真实外部确认来源")
        if not proof:
            raise ValueError("缺少确认凭据（如 Dot 的回执消息 ID）")
        row = self.store.one("SELECT * FROM notifications WHERE event_id=?", (event_id,))
        if not row:
            raise ValueError("事件不存在：%s" % event_id)
        if row["state"] != "sent":
            raise ValueError("通知尚未发送成功（当前 %s），不能标记 Dot 已收到" % row["state"])
        self._set_dot_ack(event_id, short_reason(source, 80), short_reason(proof, 200))
        return {"event_id": event_id, "status": "acked", "source": source}

    def retry_notify(self, event_id: str | None = None, all_pending: bool = True,
                     include_sent: bool = False, force: bool = False) -> dict:
        """只补发通知，绝不重新执行代码任务。"""
        if event_id:
            rows = self.store.all("SELECT event_id, state FROM notifications WHERE event_id=?", (event_id,))
        else:
            states = ("pending", "failed") + (("sent",) if include_sent else ())
            q = "SELECT event_id, state FROM notifications WHERE state IN (%s) ORDER BY created_at" % ",".join("?" * len(states))
            rows = self.store.all(q, states)
        results = [self.deliver(r["event_id"], force=force) for r in rows]
        return {"attempted": len(results), "results": results}

    # ----------------------------------------------------------------- recover
    def recover(self) -> dict:
        """进程中断恢复：租约过期的 running 任务收口为 interrupted，不自动重跑。"""
        rows = self.store.all(
            """SELECT id FROM tasks WHERE state='running' AND receipt_event_id IS NULL
               AND (lease_until IS NULL OR lease_until < ?)""",
            (now(),),
        )
        recovered = []
        for r in rows:
            self.finalize(r["id"], "interrupted", "worker_interrupted_no_auto_rerun")
            recovered.append(r["id"])
        with self.store.transaction() as con:
            self._cleanup_orphan_locks(con)
        return {"recovered": recovered, "count": len(recovered)}

    def cancel(self, task_id: str, reason: str = "") -> dict:
        with self.store.transaction() as con:
            cur = con.execute(
                """UPDATE tasks SET cancel_requested=1
                   WHERE id=? AND state IN ('queued','running') AND receipt_event_id IS NULL""",
                (task_id,),
            )
            rowcount = cur.rowcount
        if rowcount == 0:
            t = self.store.one("SELECT state FROM tasks WHERE id=?", (task_id,))
            return {"task_id": task_id, "status": "not_cancellable",
                    "state": t["state"] if t else "not_found"}
        receipt = self.finalize(task_id, "cancelled", "cancelled_by_operator: " + short_reason(reason or "no reason", 100))
        return {"task_id": task_id, "status": "cancelled", "receipt": receipt}

    # ------------------------------------------------------------------ worker
    def _probe(self, executor: str, with_models: bool = False) -> dict:
        key = (executor, bool(with_models))
        if key not in self._probe_cache:
            self._probe_cache[key] = executors.probe(self.cfg, executor, with_models=with_models)
        return self._probe_cache[key]

    def run_task(self, task: dict, owner: str) -> dict:
        task_id, executor = task["id"], task["executor"]
        info = self._probe(executor)
        if not info.get("available"):
            return self.finalize(task_id, "executor_missing", "cli_not_found:" + short_reason(info.get("error", ""), 80),
                                 cli_version="")
        if not info.get("noninteractive_supported"):
            return self.finalize(task_id, "failed", "noninteractive_flags_unsupported",
                                 cli_version=info.get("version", ""))
        version = str(info.get("version", ""))
        # 执行前再核一次 CLI 原生能力：不支持/无法确认就不调用 CLI，
        # 明确收口为 failed 并写「不支持」回执；不换模型、不往提示词里塞档位。
        eff = self._resolve_effort(executor, task.get("requested_effort"), info=info)
        if eff["effort_status"] in ("unsupported", "not_confirmed"):
            return self.finalize(
                task_id, "failed", "effort_%s_cli_not_executed" % eff["effort_status"],
                cli_version=version, effort=eff)
        prompt = executors.build_prompt(task)
        try:
            argv, via_stdin = executors.build_argv(
                self.cfg, executor, prompt,
                model=task.get("model"), fallback_model=task.get("fallback_model"),
                effort=eff["requested_effort"] if eff["effort_status"] == "native_supported" else None,
            )
        except Exception as e:
            return self.finalize(task_id, "failed", "argv_rejected:" + short_reason(str(e), 100),
                                 cli_version=version)

        log_path = self.store.log_dir / (task_id + ".log")
        header = "[dotq] task=%s executor=%s argv=%s\n" % (
            task_id, executor, argv_for_log(argv, "" if via_stdin else prompt)
        )
        timed_out = False
        cancelled = False
        rc = -1
        timeout_sec = float(task["timeout_sec"])
        hb = max(1.0, float(self.cfg["limits"]["heartbeat_sec"]))
        try:
            with open(log_path, "w", encoding="utf-8", newline="\n") as logf:
                logf.write(header)
                logf.flush()
                stdin_mode = subprocess.PIPE if via_stdin else subprocess.DEVNULL
                proc = subprocess.Popen(
                    argv, cwd=task["worktree"], stdin=stdin_mode,
                    stdout=logf, stderr=subprocess.STDOUT, env=None,
                )
                if via_stdin and proc.stdin:
                    try:
                        proc.stdin.write(prompt.encode("utf-8"))
                        proc.stdin.close()
                    except Exception:
                        pass
                deadline = now() + timeout_sec
                last_hb = now()
                while proc.poll() is None:
                    if now() >= deadline:
                        timed_out = True
                        kill_process_tree(proc)
                        break
                    peek = self.store.one(
                        "SELECT cancel_requested, receipt_event_id FROM tasks WHERE id=?", (task_id,)
                    )
                    if peek and peek["cancel_requested"]:
                        cancelled = True
                        kill_process_tree(proc)
                        break
                    if now() - last_hb >= hb:
                        self._renew_lease(task_id, owner, timeout_sec)
                        last_hb = now()
                    time.sleep(0.2)
                try:
                    rc = proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    kill_process_tree(proc)
                    rc = -9
        except OSError as e:
            return self.finalize(task_id, "failed", "cli_launch_failed:" + short_reason(str(e), 100),
                                 cli_version=version, log_path=str(log_path))

        text = scrub_log_file(log_path, int(self.cfg["limits"]["max_log_bytes"]))
        gt = float(self.cfg["limits"]["git_timeout_sec"])
        delivery = json.loads(task["delivery_json"])
        try:
            dc = gitops.delivery_check(task["worktree"], task["base_sha"], delivery, gt)
        except Exception as e:
            dc = {"ok": False, "commit_sha": None, "new_commits": 0, "reason": "git_check_failed:" + short_reason(str(e), 60)}

        known = list(self._probe(executor).get("available_models") or [])
        known += [str(x) for x in self.cfg["models"].get("known_models", [])]
        blocked, suggested = executors.classify_detail(text, self.cfg, known)
        if timed_out:
            state, reason = "timeout", "cli_timeout_process_terminated"
        elif cancelled:
            state, reason = "cancelled", "cancelled_while_running"
        elif blocked:
            state, reason = blocked, "cli_reported_" + blocked
        elif rc != 0:
            state, reason = "failed", "cli_nonzero_exit_%s" % rc
        elif not dc["ok"]:
            state, reason = "failed", "no_delivery_commit:" + dc["reason"]
        else:
            state = "succeeded"
            reason = "delivery_verified" if delivery.get("require_commit") else "cli_completed"

        # 只有 CLI 真的跑完、没被认证/额度/权限等阻塞且没拒绝原生参数，
        # 才写「实际确认的等级」；其余一律不虚报。
        cli_completed = (rc == 0 and not timed_out and not cancelled and not blocked)
        eff_confirmed = executors.confirm_effort(eff, text, rc, cli_completed)
        receipt = self.finalize(
            task_id, state, reason,
            commit_sha=dc["commit_sha"], new_commits=dc["new_commits"],
            cli_exit_code=rc, cli_version=version, log_path=str(log_path),
            suggested_model=suggested, effort=eff_confirmed,
        )
        if state == "model_quota_exceeded":
            self._maybe_auto_switch(task, suggested)
        return receipt

    def _maybe_auto_switch(self, task: dict, suggested: str | None) -> None:
        """显式开启时才把「换模型」排成一条新单；默认关闭，且只入队不执行。"""
        m = self.cfg["models"]
        if not m.get("auto_switch_on_model_quota"):
            return
        # 优先级：显式配置的备用链 > CLI 报错里给出的建议模型。
        candidates = [str(x) for x in (m.get("fallback_models") or []) if x]
        if not candidates and suggested:
            candidates = [str(suggested)]
        used = str(task.get("model") or "").lower()
        candidates = [c for c in candidates if c and c.lower() != used]
        if not candidates:
            return
        root = task.get("parent_task_id") or task["id"]
        chain = self.store.all(
            "SELECT id FROM tasks WHERE id=? OR parent_task_id=?", (root, root)
        )
        if len(chain) - 1 >= int(m.get("max_auto_switches", 1)):
            return
        self.switch_model(task["id"], candidates[0],
                          authorized_by="config:auto_switch_on_model_quota")

    def worker(self, once: bool = False, max_parallel: int = 2,
               executor: str | None = None, recover_only: bool = False) -> dict:
        recovered = self.recover()
        if recover_only:
            return {"recovered": recovered["recovered"], "claimed": [], "results": []}
        base_owner = short_id("worker-")
        claimed: list[str] = []
        results: list[dict] = []
        if once:
            t = self.claim(base_owner, executor)
            if t:
                claimed.append(t["id"])
                results.append(self.run_task(t, base_owner))
            return {"recovered": recovered["recovered"], "claimed": claimed, "results": results}

        n = 0
        with ThreadPoolExecutor(max_workers=max(1, int(max_parallel))) as pool:
            pending = set()
            while True:
                while len(pending) < max(1, int(max_parallel)):
                    t = self.claim(base_owner + "-" + str(n), executor)
                    if not t:
                        break
                    n += 1
                    claimed.append(t["id"])
                    pending.add(pool.submit(self.run_task, t, base_owner + "-" + str(n)))
                if not pending:
                    break
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for f in done:
                    try:
                        results.append(f.result())
                    except Exception as e:
                        results.append({"error": short_reason(str(e), 160)})
        return {"recovered": recovered["recovered"], "claimed": claimed, "results": results}

    # ------------------------------------------------------------------ queries
    def status(self, task_id: str | None = None) -> dict:
        if task_id:
            t = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
            if not t:
                return {"error": "task_not_found", "task_id": task_id}
            rec = self.store.one("SELECT payload_json FROM receipts WHERE task_id=?", (task_id,))
            n = self.store.one("SELECT * FROM notifications WHERE task_id=?", (task_id,))
            events = self.store.all(
                "SELECT kind, created_at, detail FROM events WHERE task_id=? ORDER BY created_at", (task_id,)
            )
            is_gh = self.adapter.name == "github-pr-comment"
            return {
                "schema_version": 1,
                "task": public_task(t),
                "receipt": json.loads(rec["payload_json"]) if rec else None,
                "notification": self._public_notification(n) if n else None,
                # 三阶段严格分开：本地回执 / 对端已收到 / Dot 已收到
                "stages": {
                    "local_receipt_saved_at": iso(t["ended_at"]),
                    "execution_finished_at": iso(t["ended_at"]),
                    "notify_sent_at": iso(n["sent_at"]) if n else None,
                    "github_comment_accepted_at": iso(n["sent_at"]) if (n and is_gh and n["sent_at"]) else None,
                    "dot_acked_at": iso(n["dot_acked_at"]) if n else None,
                },
                "stage_labels": {
                    "local_receipt_saved_at": "本地回执已保存",
                    "notify_sent_at": "GitHub 已收到评论" if is_gh else "通知发送成功",
                    "dot_acked_at": "Dot 已收到（需显式确认，不能由前两项冒充）",
                },
                "events": [{"kind": e["kind"], "at": iso(e["created_at"]), "detail": e["detail"]}
                           for e in events],
            }
        tasks = self.store.all("SELECT * FROM tasks ORDER BY created_at DESC LIMIT 200")
        notifs = self.store.all("SELECT * FROM notifications ORDER BY created_at DESC LIMIT 200")
        pub = [self._public_notification(n) for n in notifs]
        return {
            "schema_version": 1,
            "generated_at": iso(now()),
            "state_dir": str(self.store.state_dir),
            "notify_adapter": self.adapter.name,
            "dot_channel_confirmed": self.adapter.name == "http",
            "counts": {
                "tasks": len(tasks),
                "by_state": {s: sum(1 for t in tasks if t["state"] == s) for s in sorted({t["state"] for t in tasks})},
                "pending_notifications": sum(1 for n in notifs if n["state"] in ("pending", "failed")),
                "dot_acked": sum(1 for n in notifs if n["dot_acked_at"]),
            },
            "tasks": [public_task(t) for t in tasks],
            "notifications": pub,
            "pending_notifications": [n for n in pub if n["state"] in ("pending", "failed")],
        }

    @staticmethod
    def _public_notification(n: dict) -> dict:
        return {
            "event_id": n["event_id"],
            "task_id": n["task_id"],
            "state": n["state"],
            "adapter": n["adapter"],
            "endpoint": n["endpoint"],
            "github_comment_id": n.get("ext_id"),
            "github_comment_url": n.get("ext_url"),
            "github_sender": n.get("ext_account"),
            "attempts": n["attempts"],
            "last_error": n["last_error"],
            "created_at": iso(n["created_at"]),
            "sent_at": iso(n["sent_at"]),
            "dot_acked_at": iso(n["dot_acked_at"]),
            "dot_ack_source": n["dot_ack_source"],
            "payload": json.loads(n["payload_json"]),
        }

    def list_tasks(self, state: str | None = None, limit: int = 100) -> list[dict]:
        if state:
            rows = self.store.all("SELECT * FROM tasks WHERE state=? ORDER BY created_at DESC LIMIT ?", (state, limit))
        else:
            rows = self.store.all("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))
        return [public_task(r) for r in rows]

    def test_comment(
        self,
        *,
        pr: int | str | None = None,
        owner: str | None = None,
        repo: str | None = None,
        event_id: str | None = None,
        job_id: str | None = None,
        status: str = "succeeded",
        dry_run: bool = True,
        confirm_live_send: bool = False,
        authorized_by: str | None = None,
    ) -> dict:
        """试发一条模拟回执评论。默认 dry-run（零网络请求）。

        真发必须同时满足：显式 --pr/--owner/--repo、--confirm-live-send、
        --authorized-by，且认证可用。工具绝不创建仓库或 PR。
        """
        from .notify import make_adapter
        if self.adapter.name != "github-pr-comment":
            raise ValueError("试发需要配置 notify.adapter = github-pr-comment")
        ad = make_adapter(self.cfg)
        assert isinstance(ad, type(self.adapter))
        if pr is not None:
            ad.pr = pr
        if owner:
            ad.owner = owner
        if repo:
            ad.repo = repo
        job_id = job_id or short_id("dotq-test-")
        event_id = event_id or event_id_for(job_id, "test_comment")
        payload = {
            "schema_version": 1,
            "event_id": event_id,
            "task_id": job_id,
            "executor": "simulated",
            "branch": "(none)",
            "commit_sha": None,
            "new_commits": 0,
            "result": status,
            "ended_at": iso(now()),
            "reason": "simulated_test_receipt_no_cli_executed",
            "model": None,
            "suggested_model": None,
            "test": True,
        }
        payload.update(executors.public_effort_fields(
            executors.resolve_effort({}, None, None)))
        body, machine = ad.build_comment(payload)
        info = {
            "mode": "dry_run",
            "sent": False,
            "event_id": event_id,
            "job_id": job_id,
            "target": ad.target(),
            "sender_configured": bool(ad.auth.get("sender_login")),
            "auth_method": ad.auth.get("method"),
            "comment_body": body,
            "machine": machine,
            "note": "dry-run 不发网络请求；真发需显式 PR/owner/repo + --confirm-live-send + --authorized-by",
        }
        if dry_run or not confirm_live_send:
            return info
        missing = [k for k, v in (("--pr", pr), ("--owner", owner), ("--repo", repo)) if not v]
        if missing:
            raise ValueError("真发必须显式指定 %s" % ", ".join(missing))
        if not authorized_by:
            raise ValueError("真发需要 --authorized-by 明确授权")
        if not ad._token():
            raise ValueError("GitHub 认证当前不可用；未发送，回执保留在本地待发送队列")

        # 与真实任务同一条链路：先原子写本地回执，再发评论。
        atomic_write_json(self.store.receipt_dir / (job_id + ".json"), payload)
        ts = now()
        with self.store.transaction() as con:
            con.execute(
                """INSERT OR IGNORE INTO receipts
                (event_id, task_id, executor, branch, commit_sha, result, ended_at, reason, created_at, payload_json)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (event_id, job_id, "simulated", "(none)", None, status, iso(ts),
                 payload["reason"], ts, dumps(payload)),
            )
            con.execute(
                "INSERT OR IGNORE INTO events(event_id, task_id, kind, created_at, detail) VALUES (?,?,?,?,?)",
                (event_id, job_id, "execution_finished", ts, "simulated_test_receipt"),
            )
            con.execute(
                """INSERT OR IGNORE INTO notifications
                (event_id, task_id, state, adapter, endpoint, attempts, created_at, payload_json)
                VALUES (?,?,?,?,?,0,?,?)""",
                (event_id, job_id, "pending", ad.name, ad.target(), ts, dumps(payload)),
            )
        old = self.adapter
        self.adapter = ad
        try:
            send_res = self.deliver(event_id)
        finally:
            self.adapter = old
        n = self.store.one("SELECT * FROM notifications WHERE event_id=?", (event_id,))
        info.update({
            "mode": "live_send",
            "authorized_by": authorized_by,
            "sent": bool(n and n["state"] == "sent"),
            "send_result": send_res,
            "local_receipt": str(self.store.receipt_dir / (job_id + ".json")),
            "github_comment_id": n.get("ext_id") if n else None,
            "github_comment_url": n.get("ext_url") if n else None,
            "github_sender": n.get("ext_account") if n else None,
            "dot_acked_at": iso(n["dot_acked_at"]) if n else None,
        })
        return info

    def models(self, executor: str | None = None) -> dict:
        """只读列出 CLI 可用模型与剩余额度；不触发任何模型调用。"""
        names = [executor] if executor else sorted(self.cfg["executors"].keys())
        threshold = float(self.cfg["models"].get("quota_low_threshold_pct", 20))
        out = {}
        for name in names:
            p = executors.probe(self.cfg, name, with_models=True)
            quota = p.get("quota") or []
            levels, source = executors.effort_levels(self.cfg["executors"][name], p)
            flag_supported = bool(p.get("effort_flag_supported")) and bool(
                self.cfg["executors"][name].get("effort_flag"))
            out[name] = {
                "version": p.get("version"),
                "available": bool(p.get("available")),
                "supports_fallback_model": bool(p.get("supports_fallback_model")),
                "available_models": list(p.get("available_models") or []),
                "available_efforts": list(p.get("available_efforts") or []),
                "supported_efforts": list(self.cfg["executors"][name].get("supported_efforts") or []),
                "effort_flag": self.cfg["executors"][name].get("effort_flag", "--effort"),
                "effort_flag_supported": bool(p.get("effort_flag_supported")),
                # 支持/不支持明确写出，不把「没探测到」含糊带过。
                "supports_effort": bool(flag_supported and levels),
                "effort_support_label": ("支持（CLI 原生参数）" if flag_supported and levels
                                         else "不支持" if not flag_supported else "未确认"),
                "effort_levels": levels,
                "effort_levels_source": source,
                "quota": quota,
                "low_quota_groups": [q["group"] for q in quota
                                     if q["remaining_pct"] <= threshold],
                "note": "只读探测；模型/思考档位清单拿不到时为空，工具不会臆造",
            }
        return {"executors": out, "quota_low_threshold_pct": threshold,
                "policy": bool(self.cfg["models"].get("auto_switch_on_model_quota")),
                "fallback_models": list(self.cfg["models"].get("fallback_models") or [])}

    def switch_model(self, task_id: str, model: str, *, authorized_by: str,
                     fallback_model: str | None = None,
                     effort: str | None = None,
                     new_task_id: str | None = None) -> dict:
        """模型限量中断后，经显式授权创建一条换模型的关联新单。

        原任务状态、回执、通知全部保留；新单只入队，由 worker 正常领取，
        绝不「重跑原单」或覆盖原回执。
        """
        if not authorized_by or not str(authorized_by).strip():
            raise ValueError("切换模型会重新执行代码任务，必须提供 --authorized-by 明确授权")
        t = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not t:
            raise ValueError("任务不存在：%s" % task_id)
        if t["state"] != "model_quota_exceeded":
            raise ValueError("只有 model_quota_exceeded 任务可切换模型（当前 %s）" % t["state"])
        mid = str(model).strip() if model else ""
        if not mid:
            raise ValueError("缺少 --model")
        # 不给 --effort 时继承原单「请求的等级」；新单同样待 CLI 执行后确认。
        requested_effort = (str(effort).strip().lower() if effort is not None
                            else (t["requested_effort"] or None))
        eff = self._resolve_effort(t["executor"], requested_effort)
        effort_cols = self._effort_cols(eff)
        new_id = str(new_task_id or (task_id + "--m" + short_id("")[:6]))
        root = t.get("parent_task_id") or t["id"]
        ts = now()
        with self.store.transaction() as con:
            try:
                con.execute(
                    """INSERT INTO tasks
                    (id, executor, repo, branch, base_sha, worktree, worktree_key,
                     spec, delivery_json, timeout_sec, state, created_at, attempt,
                     model, fallback_model, parent_task_id,
                     effort, requested_effort, confirmed_effort, effort_status, effort_note)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?)""",
                    (new_id, t["executor"], t["repo"], t["branch"], t["base_sha"],
                     t["worktree"], t["worktree_key"], t["spec"], t["delivery_json"],
                     t["timeout_sec"], "queued", ts, mid, fallback_model, root, *effort_cols),
                )
            except Exception as e:
                if "UNIQUE" in str(e).upper():
                    raise ValueError("任务 ID 已存在：%s" % new_id) from e
                raise
            con.execute(
                "INSERT OR IGNORE INTO events(event_id, task_id, kind, created_at, detail) VALUES (?,?,?,?,?)",
                (short_id("model-switch-"), new_id, "model_switched", ts,
                 short_reason("parent=%s model=%s requested_effort=%s by=%s" %
                              (task_id, mid, requested_effort or "-", authorized_by), 160)),
            )
        res = {"task_id": new_id, "parent_task_id": root, "state": "queued",
               "model": mid, "executor": t["executor"],
               "authorized_by": str(authorized_by).strip(),
               "note": "新任务只入队，不自动执行；原任务状态/回执/通知保持不变"}
        res.update(executors.public_effort_fields(eff))
        return res

    def doctor(self, executor: str | None = None, probe_github: bool = False,
               list_models: bool = False) -> dict:
        names = [executor] if executor else sorted(self.cfg["executors"].keys())
        probes = [executors.probe(self.cfg, n) for n in names]
        n = self.cfg["notify"]
        endpoint = ""
        github = None
        if n["adapter"] == "http":
            from .util import safe_endpoint
            endpoint = safe_endpoint(str(n["http"]["url"]))
        elif n["adapter"] == "file":
            endpoint = "local_outbox(simulated)"
        elif n["adapter"] == "github-pr-comment":
            gp = n["github_pr"]
            ad = self.adapter
            endpoint = ad.target() if hasattr(ad, "target") else "(unconfigured)"
            github = {
                "target": endpoint,
                "owner": gp.get("owner"),
                "repo": gp.get("repo"),
                "pr_number": gp.get("pr_number"),
                "auth_method": gp.get("auth", {}).get("method"),
                "sender_login": gp.get("auth", {}).get("sender_login"),
                "api_base_url": gp.get("api_base_url"),
                "target_configured": bool(gp.get("owner") and gp.get("repo") and gp.get("pr_number")),
                # 默认不做任何网络/凭据探测；--probe-github 才发一次只读 GET /user。
                "token_available": "not_probed_by_doctor",
                "auth_probe": (ad.probe_auth()
                               if probe_github and hasattr(ad, "probe_auth") else None),
            }
        return {
            "python": sys.version.split()[0],
            "state_dir": str(self.store.state_dir),
            "executors": probes,
            "notify": {
                "adapter": n["adapter"],
                "endpoint": endpoint,
                "dot_channel_confirmed": n["adapter"] == "http",
                "github_pr": github,
                "note": "null=本地待发送队列；file=本地模拟；github-pr-comment/http/exec 需明确配置入口",
            },
            "limits": self.cfg["limits"],
            "models": self.models(executor)["executors"] if list_models else None,
        }
