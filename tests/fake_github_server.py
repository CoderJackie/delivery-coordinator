#!/usr/bin/env python3
"""离线测试用本地假 GitHub API（只复刻 REST 形状，不代表真实 GitHub）。

用法：python fake_github_server.py <port-file>
  GET  /user                                         -> {"login": "dotq-bot"}
  GET  /repos/O/R/issues/N/comments?per_page&page    -> 评论列表
  POST /repos/O/R/issues/N/comments                  -> 201 {id, html_url, user, body}
  GET  /stats                                       -> 计数与所有评论
  POST /control  {"mode": "normal|down|fail_first|response_lost"}
  POST /reset                                       -> 清空状态
  POST /seed     {"event_id": "...", "body": "..."}  -> 预置一条已存在评论
所有请求都要求 Authorization: Bearer <任意离线 token>。
"""
from __future__ import annotations

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

LOCK = threading.Lock()
STATE = {
    "comments": [],
    "next_id": 1000,
    "post_count": 0,
    "created_count": 0,
    "mode": "normal",
    "first_post_done": False,
}
SENDER = "dotq-bot"
COMMENT_PATH = re.compile(r"^/repos/([^/]+)/([^/]+)/issues/(\d+)/comments$")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 不打日志，避免污染测试输出
        pass

    def _json(self, status: int, obj, extra_headers: dict | None = None) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def _authed(self) -> bool:
        return str(self.headers.get("Authorization", "")).startswith("Bearer ")

    def _bad_auth(self) -> None:
        self._json(401, {"message": "Bad credentials"})

    def do_GET(self) -> None:
        u = urlsplit(self.path)
        if u.path == "/health":
            return self._json(200, {"ok": True})
        if u.path == "/stats":
            with LOCK:
                return self._json(200, {
                    "post_count": STATE["post_count"],
                    "created_count": STATE["created_count"],
                    "comment_count": len(STATE["comments"]),
                    "mode": STATE["mode"],
                    "comments": list(STATE["comments"]),
                })
        if not self._authed():
            return self._bad_auth()
        if u.path == "/user":
            return self._json(200, {"login": SENDER, "type": "User"},
                              {"X-OAuth-Scopes": "repo, write:discussion"})
        m = COMMENT_PATH.match(u.path)
        if m:
            pr = int(m.group(3))
            q = parse_qs(u.query)
            page = int(q.get("page", ["1"])[0])
            per_page = int(q.get("per_page", ["100"])[0])
            with LOCK:
                rows = [c for c in STATE["comments"] if c["pr"] == pr]
            if page > 1:
                rows = []
            return self._json(200, [
                {"id": c["id"], "html_url": c["html_url"], "body": c["body"],
                 "user": {"login": c["login"]}}
                for c in rows[:per_page]
            ])
        return self._json(404, {"message": "Not Found"})

    def do_POST(self) -> None:
        u = urlsplit(self.path)
        if u.path == "/reset":
            with LOCK:
                STATE.update(comments=[], next_id=1000, post_count=0, created_count=0,
                             mode="normal", first_post_done=False)
            return self._json(200, {"ok": True})
        if u.path == "/control":
            b = self._body()
            with LOCK:
                STATE["mode"] = str(b.get("mode", "normal"))
                STATE["first_post_done"] = False
            return self._json(200, {"mode": STATE["mode"]})
        if u.path == "/seed":
            b = self._body()
            with LOCK:
                STATE["next_id"] += 1
                cid = STATE["next_id"]
                STATE["comments"].append({
                    "id": cid, "pr": int(b.get("pr", 1)),
                    "html_url": "http://127.0.0.1/offline/comments/%s" % cid,
                    "body": str(b.get("body", "")), "login": str(b.get("login", SENDER)),
                })
                STATE["created_count"] += 1
            return self._json(201, {"id": cid})
        if not self._authed():
            return self._bad_auth()
        m = COMMENT_PATH.match(u.path)
        if not m:
            return self._json(404, {"message": "Not Found"})

        body = str(self._body().get("body", ""))
        pr = int(m.group(3))
        with LOCK:
            STATE["post_count"] += 1
            mode = STATE["mode"]
            fail_first = (mode == "fail_first" and not STATE["first_post_done"])
            STATE["first_post_done"] = True

        if mode == "down" or fail_first:
            return self._json(503, {"message": "Service Unavailable"})

        # 无论 normal 还是 response_lost，服务端都真的创建评论。
        with LOCK:
            STATE["next_id"] += 1
            cid = STATE["next_id"]
            url = "http://127.0.0.1/offline/comments/%s" % cid
            STATE["comments"].append({"id": cid, "pr": pr, "html_url": url,
                                      "body": body, "login": SENDER})
            STATE["created_count"] += 1

        if mode == "response_lost":
            # 故意发一个声明长度远大于实际内容的响应后断开，
            # 模拟「GitHub 已写入评论但客户端没拿到响应」。
            try:
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "9999")
                self.end_headers()
                self.wfile.write(b'{"id":')
                self.wfile.flush()
                self.close_connection = True
            except Exception:
                pass
            return
        return self._json(201, {
            "id": cid, "html_url": url, "body": body, "user": {"login": SENDER},
        })


def main() -> int:
    port_file = Path(sys.argv[1])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port_file.write_text(str(srv.server_address[1]), encoding="utf-8")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
