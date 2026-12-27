"""HMI HTTP/SSE 服务：仅标准库 ThreadingHTTPServer，本地回环，离线无外部依赖。

路由：
  GET  /                     控制台页面（内嵌静态资源引用）
  GET  /static/app.js        前端逻辑（原生 JS，无外部依赖）
  GET  /static/styles.css    控制台样式
  GET  /api/state            当前完整状态快照（JSON）
  GET  /api/stream           SSE 状态流（event: state）
  POST /api/command          {action, payload} → 白名单动作分发（成功 200，失败 400）
"""
from __future__ import annotations

import json
import queue
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .session import HmiSession

UI_DIR = Path(__file__).resolve().parent / "ui"
STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
}
MAX_BODY_BYTES = 256 * 1024
SSE_KEEPALIVE_SECONDS = 10.0


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class HmiRequestHandler(BaseHTTPRequestHandler):
    server_version = "WonsorHmi/1.0"
    protocol_version = "HTTP/1.0"

    @property
    def session(self) -> HmiSession:
        return self.server.session  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/api/state":
            self._send_json(200, self.session.state())
            return
        if path == "/api/stream":
            self._serve_sse()
            return
        if path == "/favicon.ico":
            self._send_bytes(200, b"", "image/x-icon")
            return
        spec = STATIC_FILES.get(path)
        if spec is not None:
            filename, content_type = spec
            try:
                data = (UI_DIR / filename).read_bytes()
            except OSError:
                self._send_json(404, {"ok": False, "error": f"静态资源缺失: {filename}"})
                return
            self._send_bytes(200, data, content_type)
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path != "/api/command":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "无效的 Content-Length"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": "请求体过大"})
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "请求体必须是 JSON 对象"})
            return
        action = data.get("action")
        payload = data.get("payload")
        if payload is None:
            payload = {}
        result = self.session.dispatch(action, payload)
        self._send_json(200 if result.get("ok") else 400, result)

    # ------------------------------------------------------------------ 响应
    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _send_json(self, status: int, obj: Any) -> None:
        try:
            body = _dumps(obj).encode("utf-8")
        except (TypeError, ValueError) as exc:
            status = 500
            body = json.dumps(
                {"ok": False, "error": f"响应序列化失败: {exc}"}, ensure_ascii=False,
            ).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    # ------------------------------------------------------------------ SSE
    def _serve_sse(self) -> None:
        q = self.session.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(b"retry: 1500\n\n")
            self.wfile.flush()
            last_rev = -1
            while not self.session.closed:
                st = self.session.state()
                if st["revision"] != last_rev:
                    payload = _dumps(st)
                    frame = f"event: state\ndata: {payload}\n\n".encode("utf-8")
                    self.wfile.write(frame)
                    self.wfile.flush()
                    last_rev = st["revision"]
                try:
                    item = q.get(timeout=SSE_KEEPALIVE_SECONDS)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
            pass
        finally:
            self.session.unsubscribe(q)


class HmiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], session: HmiSession):
        self.session = session
        super().__init__(address, HmiRequestHandler)


def create_server(session: HmiSession, host: str = "127.0.0.1",
                  port: int = 8765) -> HmiHTTPServer:
    return HmiHTTPServer((host, int(port)), session)
