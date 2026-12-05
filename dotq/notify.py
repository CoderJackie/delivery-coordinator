"""可配置通知适配器。

关键诚实性约束：
- 未确认「能唤醒 Dot」的入口时，adapter=null，通知只留在本地待发送队列。
- 本地 file 适配器是模拟端点，最多记为「通知发送成功（本地）」，
  绝不记为「Dot 已收到」。
- 「Dot 已收到」只能由显式 ack 命令（带外部来源与凭据）或
  显式信任对端 X-Dot-Ack 往返头写入。
"""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .util import atomic_write_json, redact, safe_endpoint, short_reason, strip_machine_paths


@dataclass
class SendResult:
    ok: bool
    error: str | None = None
    endpoint: str = ""
    ack_proof: str | None = None
    ext_id: str | None = None       # GitHub 评论 ID
    ext_url: str | None = None      # GitHub 评论链接
    ext_account: str | None = None  # 发送账号 login
    extra: dict = field(default_factory=dict)


class BaseAdapter:
    name = "base"

    def __init__(self, cfg: dict):
        self.cfg = cfg

    def send(self, payload: dict, event_id: str) -> SendResult:  # pragma: no cover
        raise NotImplementedError


class NullAdapter(BaseAdapter):
    """没有已确认的 Dot 唤醒入口：不发送，只保留本地待发送队列。"""

    name = "null"

    def send(self, payload: dict, event_id: str) -> SendResult:
        return SendResult(False, "no_confirmed_dot_channel", endpoint="local_pending_queue")


class FileAdapter(BaseAdapter):
    """本地模拟通知端：按 event_id 原子落盘，同名即去重。"""

    name = "file"

    def __init__(self, cfg: dict):
        self.dir = Path(str(cfg["notify"]["file"]["outbox_dir"])).expanduser().resolve()

    def send(self, payload: dict, event_id: str) -> SendResult:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            target = self.dir / (event_id + ".json")
            existed = target.exists()
            atomic_write_json(target, payload)
            return SendResult(
                True,
                endpoint=str(self.dir),
                extra={"simulated": True, "already_present": existed},
            )
        except OSError as e:
            return SendResult(False, short_reason(str(e)), endpoint=str(self.dir))


class HttpAdapter(BaseAdapter):
    """真实 HTTP 适配器。URL 必须由 Dot 明确提供，工具不猜测、不伪造。"""

    name = "http"

    def __init__(self, cfg: dict):
        h = cfg["notify"]["http"]
        self.url = str(h["url"])
        self.method = str(h.get("method", "POST")).upper()
        self.headers = dict(h.get("headers") or {})
        self.timeout = float(h.get("timeout", 10))
        self.trust_ack = bool(h.get("trust_ack_header", False))

    def send(self, payload: dict, event_id: str) -> SendResult:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-Dotq-Event-Id": event_id,   # 接收端按此去重
            "X-Dotq-Schema": "1",
        }
        headers.update({str(k): str(v) for k, v in self.headers.items()})
        req = urllib.request.Request(self.url, data=body, headers=headers, method=self.method)
        endpoint = safe_endpoint(self.url)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                code = getattr(resp, "status", resp.getcode())
                raw = resp.read(4096).decode("utf-8", errors="replace")
                if 200 <= code < 300:
                    ack = None
                    if self.trust_ack:
                        ack = resp.headers.get("X-Dot-Ack") or None
                    return SendResult(True, endpoint=endpoint, ack_proof=ack,
                                      extra={"http_status": code, "response_excerpt": redact(raw[:200])})
                return SendResult(False, "http_%s" % code, endpoint=endpoint)
        except urllib.error.HTTPError as e:
            return SendResult(False, "http_%s" % e.code, endpoint=endpoint)
        except Exception as e:
            return SendResult(False, short_reason(type(e).__name__ + ": " + str(e)), endpoint=endpoint)


class ExecAdapter(BaseAdapter):
    """把回执 JSON 通过 stdin 交给外部命令，便于以后接入正式通知入口。"""

    name = "exec"

    def __init__(self, cfg: dict):
        e = cfg["notify"]["exec"]
        self.command = str(e["command"])
        self.args = [str(x) for x in e.get("args", [])]

    def send(self, payload: dict, event_id: str) -> SendResult:
        try:
            p = subprocess.run(
                [self.command] + self.args,
                input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
            )
            if p.returncode == 0:
                return SendResult(True, endpoint=self.command)
            return SendResult(False, "exec_rc_%s" % p.returncode, endpoint=self.command)
        except Exception as e:
            return SendResult(False, short_reason(str(e)), endpoint=self.command)


def _clean_public(value) -> str:
    """评论里只允许白名单字段的短文本，并去掉任何本机路径/凭据形态。"""
    return strip_machine_paths(redact(short_reason(str(value or ""), 160)))


class GithubPrCommentAdapter(BaseAdapter):
    """给固定私有 PR 发一条机器可读评论。

    完整链路：CLI 停止 -> 本地原子回执 -> POST 评论 -> Dot 由 GitHub 评论事件唤醒。
    本适配器只负责发送端；Dot 的事件触发器不在本工具范围内。

    - owner/repo/PR 全部来自配置；未配置时不发到任何仓库。
    - Token 只从已授权登录、本机凭据文件、环境变量或外部命令取得，绝不落任务、日志或 Git；
      token_file 配置里只有路径，没有 Token 本身。
    - 每次发送前先在同一 PR 扫同一发送账号的 event_id，避免响应丢失后重复评论。
    """

    name = "github-pr-comment"

    def __init__(self, cfg: dict):
        gp = cfg["notify"]["github_pr"]
        self.gp = gp
        self.base = str(gp.get("api_base_url") or "https://api.github.com").rstrip("/")
        self.owner = gp.get("owner")
        self.repo = gp.get("repo")
        self.pr = gp.get("pr_number")
        self.prefix = str(gp.get("comment_prefix") or "[DOT-JOB-RESULT v1]").strip()
        self.auth = dict(gp.get("auth") or {})
        self.timeout = float(gp.get("timeout", 15))
        self.per_page = int(gp.get("per_page", 100))
        self.max_pages = int(gp.get("max_scan_pages", 10))
        self.precheck = bool(gp.get("precheck", True))
        self._login: str | None = None

    # ---------------------------------------------------------------- 目标 / 认证
    def target(self) -> str:
        if not (self.owner and self.repo and self.pr):
            return "(unconfigured)"
        return "%s/%s/%s#PR%s" % (safe_endpoint(self.base), self.owner, self.repo, self.pr)

    def _token(self) -> str:
        """复用已授权 GitHub 登录或最小权限凭据；返回空串表示当前不可用。"""
        method = self.auth.get("method", "git_credential")
        try:
            if method == "token_file":
                raw = self.auth.get("token_file")
                if not raw:
                    return ""
                fp = Path(os.path.expandvars(str(raw))).expanduser()
                if not fp.is_file():
                    return ""
                # 只取第一行非注释非空内容；Token 不写入任何配置、日志或 Git。
                for line in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        return line
                return ""
            if method == "env":
                return (os.environ.get(str(self.auth.get("env_var") or "DOTQ_GITHUB_TOKEN")) or "").strip()
            if method == "command":
                cmd = self.auth.get("command")
                if not cmd:
                    return ""
                p = subprocess.run(
                    [str(cmd)] + [str(x) for x in self.auth.get("command_args", [])],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, timeout=15,
                )
                return (p.stdout or "").strip() if p.returncode == 0 else ""
            if method == "gh_cli":
                host = urllib.parse.urlsplit(self.base).hostname or "github.com"
                p = subprocess.run(
                    [str(self.auth.get("gh_command") or "gh"), "auth", "token", "-h", host],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, timeout=15,
                )
                return (p.stdout or "").strip() if p.returncode == 0 else ""
            if method == "git_credential":
                u = urllib.parse.urlsplit(str(self.auth.get("git_remote") or "https://github.com"))
                host = u.hostname or "github.com"
                protocol = u.scheme or "https"
                env = dict(os.environ)
                env["GIT_TERMINAL_PROMPT"] = "0"
                env["GCM_INTERACTIVE"] = "Never"   # 不弹登录窗、不自动登录
                p = subprocess.run(
                    ["git", "credential", "fill"],
                    input="protocol=%s\nhost=%s\n\n" % (protocol, host),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, timeout=15, env=env,
                )
                if p.returncode != 0:
                    return ""
                for line in (p.stdout or "").splitlines():
                    if line.startswith("password="):
                        return line.split("=", 1)[1].strip()
                return ""
        except Exception:
            return ""
        return ""

    def _headers(self, token: str) -> dict:
        return {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dotq/1.0",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, token: str,
                 body: dict | None = None) -> tuple[int, dict | list | None, str | None]:
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers(token), method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", resp.getcode())
                raw = resp.read(2_000_000).decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else None
                return status, parsed, None
        except urllib.error.HTTPError as e:
            return e.code, None, "http_%s" % e.code
        except Exception as e:
            # 连接中断、超时、响应丢失：不猜测结果，交给补发前的查重阶段确认。
            return 0, None, "network_or_response_lost:" + type(e).__name__

    def _sender_login(self, token: str) -> str | None:
        explicit = self.auth.get("sender_login")
        if explicit:
            return str(explicit)
        if self._login:
            return self._login
        status, data, _ = self._request("GET", "/user", token)
        if status == 200 and isinstance(data, dict) and data.get("login"):
            self._login = str(data["login"])
            return self._login
        return None

    def probe_auth(self) -> dict:
        """只读核实凭据：GET /user。绝不输出 Token，也不创建/修改任何 GitHub 对象。

        这是「能否发」的核实，不是「Dot 已收到」的证据；后者只能由显式 ack 写入。
        """
        token = self._token()
        if not token:
            return {"token_present": False, "login": None, "http_status": None,
                    "error": "github_auth_unavailable"}
        req = urllib.request.Request(
            self.base + "/user", headers=self._headers(token), method="GET"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", resp.getcode())
                scopes = resp.headers.get("X-OAuth-Scopes")
                raw = resp.read(65536).decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip() else {}
                return {
                    "token_present": True,
                    "http_status": status,
                    "login": data.get("login") if isinstance(data, dict) else None,
                    "pat_kind": "classic" if scopes is not None else "fine_grained",
                    "scopes": [s.strip() for s in (scopes or "").split(",") if s.strip()],
                    "token_length": len(token),
                    "note": "只读 GET /user；未创建或修改任何 GitHub 对象，未输出 Token",
                }
        except urllib.error.HTTPError as e:
            return {"token_present": True, "login": None, "http_status": e.code,
                    "error": "http_%s" % e.code}
        except Exception as e:
            return {"token_present": True, "login": None, "http_status": None,
                    "error": short_reason(type(e).__name__, 80)}

    # ------------------------------------------------------------------ 评论体
    def build_comment(self, payload: dict) -> tuple[str, dict]:
        """固定前缀 + 单行 JSON。绝不含日志、提示词、凭据、本机路径。"""
        if "effort_status" in payload:
            eff_pub = {
                "requested_effort": (_clean_public(payload["requested_effort"])
                                     if payload.get("requested_effort") else None),
                "confirmed_effort": (_clean_public(payload["confirmed_effort"])
                                     if payload.get("confirmed_effort") else None),
                "effort_status": (_clean_public(payload["effort_status"])
                                  if payload.get("effort_status") else "not_requested"),
                "effort_label": (_clean_public(payload["effort_label"])
                                 if payload.get("effort_label") else "未请求"),
                "effort_note": (_clean_public(payload["effort_note"])
                                if payload.get("effort_note") else None),
                "effort": _clean_public(payload["effort"]) if payload.get("effort") else None,
            }
        else:
            # 旧版本地回执只有 effort：不冒充「已确认」，只保留兼容别名。
            eff_pub = {
                "requested_effort": None,
                "confirmed_effort": None,
                "effort_status": "not_confirmed",
                "effort_label": "未确认",
                "effort_note": "旧版回执未区分请求的等级与实际确认的等级",
                "effort": (_clean_public(payload["effort"]) if payload.get("effort") else None),
            }
        machine = {
            "schema_version": 1,
            "event_id": _clean_public(payload.get("event_id")),
            "job_id": _clean_public(payload.get("task_id")),
            "executor": _clean_public(payload.get("executor")),
            "status": _clean_public(payload.get("result")),
            "branch": _clean_public(payload.get("branch")),
            "commit_sha": (str(payload["commit_sha"]) if payload.get("commit_sha") else None),
            "ended_at": _clean_public(payload.get("ended_at")),
            "reason": _clean_public(payload.get("reason")),
            "model": _clean_public(payload["model"]) if payload.get("model") else None,
            "suggested_model": (_clean_public(payload["suggested_model"])
                                if payload.get("suggested_model") else None),
        }
        machine.update(eff_pub)
        if payload.get("test"):
            machine["test"] = True
        return self.prefix + "\n" + json.dumps(
            machine, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ), machine

    @staticmethod
    def parse_comment(body: str, prefix: str) -> dict | None:
        """从既有评论里解析本工具的机器可读回执。"""
        try:
            lines = (body or "").splitlines()
            if not lines or lines[0].strip() != prefix.strip():
                return None
            rest = "\n".join(lines[1:]).strip()
            if not (rest.startswith("{") and rest.endswith("}")):
                return None
            obj = json.loads(rest)
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, TypeError, AttributeError):
            return None

    # -------------------------------------------------------------------- 查重
    def _find_existing(self, event_id: str, token: str,
                       login: str) -> tuple[dict | None, str | None]:
        """在同一 PR 上，按同一发送账号 + event_id 查已存在的评论。"""
        path = "/repos/%s/%s/issues/%s/comments" % (self.owner, self.repo, int(self.pr))
        for page in range(1, self.max_pages + 1):
            q = "?per_page=%d&page=%d" % (self.per_page, page)
            status, data, err = self._request("GET", path + q, token)
            if status != 200 or not isinstance(data, list):
                return None, "precheck_failed:" + short_reason(err or ("http_%s" % status), 80)
            for c in data:
                if not isinstance(c, dict):
                    continue
                user = (c.get("user") or {}).get("login")
                if not user or str(user).lower() != str(login).lower():
                    continue
                parsed = self.parse_comment(c.get("body", ""), self.prefix)
                if parsed and parsed.get("event_id") == event_id:
                    return {
                        "id": str(c.get("id")),
                        "url": str(c.get("html_url") or ""),
                        "account": str(user),
                    }, None
            if len(data) < self.per_page:
                break
        return None, None

    # -------------------------------------------------------------------- 发送
    def send(self, payload: dict, event_id: str) -> SendResult:
        if not (self.owner and self.repo and self.pr):
            return SendResult(False, "github_pr_target_not_configured", endpoint=self.target())
        token = self._token()
        if not token:
            # 未登录/未配置：只保留本地待发送回执，等 retry-notify 补发。
            return SendResult(False, "github_auth_unavailable", endpoint=self.target())
        login = self._sender_login(token)
        if not login:
            return SendResult(False, "sender_login_unresolved", endpoint=self.target())
        ep = self.target()

        if self.precheck:
            found, err = self._find_existing(event_id, token, login)
            if err:
                # 查不清就不发，避免重复评论；等下次补发再查。
                return SendResult(False, err, endpoint=ep)
            if found:
                return SendResult(
                    True, endpoint=ep, ext_id=found["id"], ext_url=found["url"],
                    ext_account=found["account"],
                    extra={"already_present": True, "deduped": True, "http_status": 200},
                )

        body, _ = self.build_comment(payload)
        path = "/repos/%s/%s/issues/%s/comments" % (self.owner, self.repo, int(self.pr))
        status, data, err = self._request("POST", path, token, {"body": body})
        if status in (200, 201) and isinstance(data, dict) and data.get("id") is not None:
            return SendResult(
                True, endpoint=ep, ext_id=str(data["id"]),
                ext_url=str(data.get("html_url") or ""),
                ext_account=str((data.get("user") or {}).get("login") or login),
                extra={"http_status": status},
            )
        if status == 0:
            # 可能已被 GitHub 收到但响应丢失：不臆造评论 ID，等补发查重。
            return SendResult(False, "github_response_may_be_lost", endpoint=ep)
        return SendResult(False, "github_post_failed:" + short_reason(err or ("http_%s" % status), 60),
                          endpoint=ep)


def make_adapter(cfg: dict) -> BaseAdapter:
    name = cfg["notify"]["adapter"]
    return {
        "null": NullAdapter,
        "file": FileAdapter,
        "http": HttpAdapter,
        "exec": ExecAdapter,
        "github-pr-comment": GithubPrCommentAdapter,
    }[name](cfg)
