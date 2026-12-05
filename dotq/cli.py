"""dotq 命令行入口：submit / worker / status / list / cancel / retry-notify（+ ack / doctor）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import ConfigError, load_config
from .core import Core
from .gitops import parse_delivery
from .util import short_reason


def out(data, as_json: bool, human=None) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False))
    elif human is not None:
        print(human)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dotq",
        description="Windows 本地 CLI 派单与完成通知工具（Python3 标准库 + SQLite）",
    )
    p.add_argument("--config", help="配置文件路径（或用环境变量 DOTQ_CONFIG）")
    p.add_argument("--state-dir", help="状态目录（或用 DOTQ_STATE_DIR；默认 ~/.dotq）")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("submit", help="派单（写入排队状态，不立即执行）")
    s.add_argument("--task-id", help="唯一任务 ID；不填自动生成")
    s.add_argument("--executor", required=True, help="执行器名（默认配置：codebuddy / agy）")
    s.add_argument("--repo", required=True, help="Git 仓库路径")
    s.add_argument("--branch", required=True, help="目标分支")
    s.add_argument("--base-sha", required=True, help="起点 SHA")
    s.add_argument("--worktree", required=True, help="独立 Git worktree 路径")
    s.add_argument("--spec", help="任务说明；用 '-' 表示从 stdin 读取")
    s.add_argument("--spec-file", help="从文件读取任务说明")
    s.add_argument("--delivery", help='交付要求 JSON，如 {"require_commit": true, "min_commits": 1}')
    s.add_argument("--require-commit", action="store_true", help="要求必须有新增提交才算交付")
    s.add_argument("--model", help="按单指定模型 ID（覆盖执行器配置）")
    s.add_argument("--fallback-model",
                   help="过载时由 CLI 在同一次执行内切换到的备用模型（仅支持的 CLI，不是工具重跑）")
    s.add_argument("--effort",
                   help="按单指定思考等级，可不填（如 low/medium/high/xhigh/max；codebuddy 另有 minimal）。"
                        "CLI 原生支持才用原生参数；不支持会明确显示「不支持」，不换模型、不改提示词")
    s.add_argument("--timeout", type=float, help="超时秒数（默认取配置）")
    s.add_argument("--create-worktree", action="store_true", help="worktree 不存在时显式创建（默认不创建）")
    s.add_argument("--json", action="store_true")

    w = sub.add_parser("worker", help="一次性领取并执行当前排队任务（非常驻服务）")
    w.add_argument("--once", action="store_true", help="只领一单")
    w.add_argument("--max-parallel", type=int, default=2, help="最大并行数（默认 2）")
    w.add_argument("--executor", help="只领指定执行器")
    w.add_argument("--recover-only", action="store_true", help="只做中断恢复，不派新单")
    w.add_argument("--json", action="store_true")
    w.add_argument("--quiet", action="store_true")

    st = sub.add_parser("status", help="查状态；--json 供 Dot 定时轮询待发送队列")
    st.add_argument("--task-id")
    st.add_argument("--json", action="store_true")

    ls = sub.add_parser("list", help="列出任务")
    ls.add_argument("--state")
    ls.add_argument("--limit", type=int, default=100)
    ls.add_argument("--json", action="store_true")

    c = sub.add_parser("cancel", help="取消排队/执行中的任务")
    c.add_argument("--task-id", required=True)
    c.add_argument("--reason", default="")
    c.add_argument("--json", action="store_true")

    rn = sub.add_parser("retry-notify", help="补发通知（绝不重跑代码任务）")
    rn.add_argument("--event-id")
    rn.add_argument("--all", action="store_true", help="补发全部 pending/failed（默认行为）")
    rn.add_argument("--include-sent", action="store_true", help="包含已发送项（配合 --force 用于验证去重）")
    rn.add_argument("--force", action="store_true")
    rn.add_argument("--json", action="store_true")

    ak = sub.add_parser("ack", help="显式登记「Dot 已收到」（需外部来源与凭据）")
    ak.add_argument("--event-id", required=True)
    ak.add_argument("--source", required=True, help="真实外部来源，如 dot-reply / http_round_trip")
    ak.add_argument("--proof", required=True, help="确认凭据，如 Dot 的回执消息 ID")
    ak.add_argument("--json", action="store_true")

    d = sub.add_parser("doctor", help="核本机 CLI 版本与非交互参数、通知配置")
    d.add_argument("--executor")
    d.add_argument("--probe-github", action="store_true",
                    help="只读 GET /user 核实 GitHub 凭据与发送账号（不写任何对象、不输出 Token）")
    d.add_argument("--list-models", action="store_true",
                   help="只读列出 CLI 可用模型与剩余额度")
    d.add_argument("--json", action="store_true")

    sm = sub.add_parser("switch-model",
                        help="模型限量中断后，经授权创建一条换模型的关联新单（不重跑原单）")
    sm.add_argument("--task-id", required=True)
    sm.add_argument("--model", required=True, help="要切换到的模型 ID")
    sm.add_argument("--fallback-model", help="可选：给新单配置 CLI 内置备用模型")
    sm.add_argument("--effort", help="可选：覆盖新单请求的思考等级；不填则继承原单")
    sm.add_argument("--new-task-id", help="新任务 ID；不填自动生成")
    sm.add_argument("--authorized-by", required=True,
                    help="授权人/授权说明（重新执行代码任务必须明确授权）")
    sm.add_argument("--json", action="store_true")

    mo = sub.add_parser("models", help="只读列出可用模型与剩余额度（不触发任何模型调用）")
    mo.add_argument("--executor")
    mo.add_argument("--json", action="store_true")

    tc = sub.add_parser("test-comment", help="试发一条模拟回执评论（默认 dry-run，零网络请求）")
    tc.add_argument("--pr", help="明确指定的测试 PR 编号")
    tc.add_argument("--owner", help="仓库 owner（真发必需）")
    tc.add_argument("--repo", help="仓库名（真发必需）")
    tc.add_argument("--event-id", help="试发事件 ID；不填自动生成")
    tc.add_argument("--job-id", help="模拟 job_id；不填自动生成")
    tc.add_argument("--status", default="succeeded", help="模拟状态（默认 succeeded）")
    tc.add_argument("--confirm-live-send", action="store_true",
                    help="确认真发一条模拟回执；必须与 --pr/--owner/--repo/--authorized-by 同时给出")
    tc.add_argument("--authorized-by", help="授权人/授权凭据说明（真发必需）")
    tc.add_argument("--json", action="store_true")
    return p


def read_spec(args) -> str:
    if args.spec_file:
        return Path(args.spec_file).expanduser().read_text(encoding="utf-8")
    if args.spec == "-":
        return sys.stdin.read()
    return args.spec or ""


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config, args.state_dir)
        core = Core(cfg)
    except (ConfigError, OSError) as e:
        print("配置错误：%s" % short_reason(str(e), 300), file=sys.stderr)
        return 2

    try:
        if args.command == "submit":
            spec = read_spec(args)
            delivery = parse_delivery(args.delivery, args.require_commit)
            res = core.submit({
                "task_id": args.task_id, "executor": args.executor,
                "repo": args.repo, "branch": args.branch, "base_sha": args.base_sha,
                "worktree": args.worktree, "spec": spec, "delivery": delivery,
                "timeout_sec": args.timeout, "create_worktree": args.create_worktree,
                "model": args.model, "fallback_model": args.fallback_model,
                "effort": args.effort,
            })
            human = "已派单：%s  state=queued" % res["task_id"]
            human += ("\n思考等级：请求=%s  实际确认=%s  状态=%s" %
                      (res.get("requested_effort") or "未填",
                       res.get("confirmed_effort") or "待执行确认",
                       res.get("effort_label")))
            if not res.get("will_execute_cli", True):
                human += "\n注意：%s；本单不会执行 CLI（不换模型、不改提示词）" % (
                    res.get("effort_note") or "")
            out(res, args.json, human)

        elif args.command == "worker":
            res = core.worker(once=args.once, max_parallel=args.max_parallel,
                              executor=args.executor, recover_only=args.recover_only)
            if not args.quiet:
                out(res, args.json, "worker 结束：领取 %d 单，恢复 %d 单" %
                    (len(res["claimed"]), len(res["recovered"])))
            else:
                out(res, True)

        elif args.command == "status":
            res = core.status(args.task_id)
            if args.json:
                out(res, True)
            elif args.task_id:
                t = res.get("task", {})
                print("任务 %s：%s" % (args.task_id, t.get("state", res.get("error"))))
                print("  结果=%s  提交=%s  原因=%s" %
                      (t.get("result"), t.get("commit_sha"), t.get("reason")))
                print("  执行完成=%s  通知发送成功=%s  Dot 已收到=%s" %
                      (res["stages"]["execution_finished_at"],
                       res["stages"]["notify_sent_at"], res["stages"]["dot_acked_at"]))
                print("  思考等级：请求=%s  实际确认=%s  状态=%s" %
                      (t.get("requested_effort") or "未填",
                       t.get("confirmed_effort") or "无",
                       t.get("effort_label") or "未请求"))
                if t.get("effort_note"):
                    print("  依据：%s" % t["effort_note"])
            else:
                print("状态目录：%s   通知适配器：%s" % (res["state_dir"], res["notify_adapter"]))
                print("任务数：%d  待发送通知：%d  Dot 已确认：%d" %
                      (res["counts"]["tasks"], res["counts"]["pending_notifications"],
                       res["counts"]["dot_acked"]))
                for t in res["tasks"]:
                    print("  %-16s %-16s %-18s %s" %
                          (t["id"], t["executor"], t["state"], t["reason"] or ""))

        elif args.command == "list":
            rows = core.list_tasks(args.state, args.limit)
            if args.json:
                out({"tasks": rows, "count": len(rows)}, True)
            else:
                for t in rows:
                    print("%-16s %-12s %-18s %-14s %s" %
                          (t["id"], t["executor"], t["state"], t["result"] or "-", t["reason"] or ""))
                    if t.get("requested_effort"):
                        print("    思考等级：请求=%s 实际确认=%s 状态=%s" %
                              (t["requested_effort"], t.get("confirmed_effort") or "无",
                               t.get("effort_label")))
                print("共 %d 条" % len(rows))

        elif args.command == "cancel":
            res = core.cancel(args.task_id, args.reason)
            out(res, args.json, "取消结果：%s (%s)" % (res["status"], res.get("state", "")))

        elif args.command == "retry-notify":
            res = core.retry_notify(event_id=args.event_id, all_pending=True,
                                    include_sent=args.include_sent, force=args.force)
            out(res, args.json, "补发尝试 %d 次：%s" %
                (res["attempted"], ", ".join(r["status"] for r in res["results"]) or "无待补发项"))

        elif args.command == "ack":
            res = core.ack(args.event_id, args.source, args.proof)
            out(res, args.json, "已登记 Dot 已收到：%s" % args.event_id)

        elif args.command == "test-comment":
            res = core.test_comment(
                pr=args.pr, owner=args.owner, repo=args.repo,
                event_id=args.event_id, job_id=args.job_id, status=args.status,
                dry_run=not args.confirm_live_send,
                confirm_live_send=args.confirm_live_send,
                authorized_by=args.authorized_by,
            )
            if args.json:
                out(res, True)
            else:
                print("模式：%s   目标：%s" % (res["mode"], res["target"]))
                print("事件 ID：%s" % res["event_id"])
                print("评论正文：\n%s" % res["comment_body"])
                if res["mode"] == "live_send":
                    print("已发送：%s  评论 ID：%s  链接：%s" %
                          (res["sent"], res.get("github_comment_id"), res.get("github_comment_url")))
                    print("Dot 已收到：%s（未经显式确认前恒为空）" % res.get("dot_acked_at"))
                else:
                    print("未发送（dry-run，无任何网络请求）。")

        elif args.command == "switch-model":
            res = core.switch_model(
                args.task_id, args.model, authorized_by=args.authorized_by,
                fallback_model=args.fallback_model, effort=args.effort,
                new_task_id=args.new_task_id,
            )
            out(res, args.json, "已创建换模型新单：%s（父任务 %s，state=queued，未自动执行）" %
                (res["task_id"], res["parent_task_id"]))

        elif args.command == "models":
            res = core.models(args.executor)
            if args.json:
                out(res, True)
            else:
                for name, m in res["executors"].items():
                    print("%-12s 可用=%s  CLI 内置备用模型=%s  模型数=%d" %
                          (name, m["available"], m["supports_fallback_model"],
                           len(m["available_models"])))
                    efforts = m.get("effort_levels") or []
                    print("   思考等级 %s：%s  原生支持=%s  档位=%s" %
                          (m.get("effort_flag"), m.get("effort_support_label"),
                           m.get("supports_effort"), ", ".join(efforts) or "-"))
                    for mid in m["available_models"][:20]:
                        print("   ", mid)
                    for q in m["quota"]:
                        flag = ("  <= 低额度" if q["remaining_pct"] <= res["quota_low_threshold_pct"]
                                else "")
                        print("   额度：%-28s %-28s 剩余 %s%%%s" %
                              (q["group"], q["window"], q["remaining_pct"], flag))
                print("自动换模型重排队：%s（默认关闭）" % res["policy"])

        elif args.command == "doctor":
            res = core.doctor(args.executor, probe_github=args.probe_github,
                              list_models=args.list_models)
            if args.json:
                out(res, True)
            else:
                for e in res["executors"]:
                    print("%-12s %-10s version=%-28s 非交互=%s  登录态=%s" %
                          (e["executor"], "可用" if e["available"] else "缺失",
                           e.get("version", "-"), e.get("noninteractive_supported"),
                           e.get("login_state", "-")))
                print("通知：%s / %s（已确认入口=%s）" %
                      (res["notify"]["adapter"], res["notify"]["endpoint"] or "-",
                       res["notify"]["dot_channel_confirmed"]))
                if res["notify"].get("github_pr"):
                    g = res["notify"]["github_pr"]
                    print("GitHub PR：%s  owner=%s repo=%s pr=%s  auth=%s  sender=%s  已配置=%s" %
                          (g["target"], g["owner"], g["repo"], g["pr_number"],
                           g["auth_method"], g["sender_login"], g["target_configured"]))
                    if g.get("auth_probe"):
                        p = g["auth_probe"]
                        print("凭据只读核实：Token=%s  GET /user=%s  发送账号=%s  PAT 类型=%s" %
                              ("可用" if p.get("token_present") else "不可用",
                               p.get("http_status"), p.get("login"), p.get("pat_kind")))
                if res.get("models"):
                    for name, m in res["models"].items():
                        print("模型 %-10s 清单=%s  CLI 内置备用=%s" %
                              (name, ",".join(m["available_models"][:8]) or "-",
                               m["supports_fallback_model"]))
                        efforts = m.get("effort_levels") or []
                        print("       思考等级 %s：%s  档位=%s" %
                              (m.get("effort_flag"), m.get("effort_support_label"),
                               ", ".join(efforts) or "-"))
        return 0
    except (ValueError, OSError, RuntimeError) as e:
        print("错误：%s" % short_reason(str(e), 300), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
