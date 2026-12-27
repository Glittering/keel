"""Minimal JSON HTTP adapter for the M13 mixed analytics service."""

from __future__ import annotations

import json
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from analytics import AnalyticsRequestError

MAX_BODY_BYTES = 16 * 1024 * 1024
SERVICE_NAME = "m13-mixed-analytics"
KERNEL_NAME = "summarize"


class HttpError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class MixedApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # Avoid HTTPServer.server_bind's blocking socket.getfqdn() lookup.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def __init__(self, address, service):
        self.service = service
        super().__init__(address, MixedApiHandler)


class MixedApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "KeelM13MixedAnalytics/1.0"

    def log_message(self, fmt, *args):
        return

    def _send_json(self, status: int, payload: dict, extra_headers: dict[str, str] | None = None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_error(self, exc, extra_headers: dict[str, str] | None = None):
        error: dict = {"code": exc.code, "message": exc.message}
        if exc.details is not None:
            error["details"] = exc.details
        self._send_json(exc.status, {"error": error}, extra_headers)

    def _handle(self, method: str):
        try:
            path = urlsplit(self.path).path
            if method == "GET":
                self._route_get(path)
            elif method == "POST":
                self._route_post(path)
            else:  # pragma: no cover
                raise HttpError(405, "method_not_allowed", f"不支持的方法 {method}")
        except AnalyticsRequestError as exc:
            self._send_error(exc)
        except HttpError as exc:
            self._send_error(exc)
        except Exception as exc:
            self._send_error(HttpError(500, "internal_error", f"服务器内部错误：{type(exc).__name__}"))

    def _route_get(self, path: str):
        if path == "/health":
            self._send_json(
                200,
                {"status": "ok", "service": SERVICE_NAME, "kernel": KERNEL_NAME},
            )
            return
        if path == "/analyze":
            raise HttpError(405, "method_not_allowed", "该路由仅支持 POST")
        raise HttpError(404, "not_found", "路由不存在")

    def _read_json_body(self):
        raw_length = self.headers.get("Content-Length")
        if raw_length is None or not raw_length.isdigit():
            raise HttpError(400, "invalid_json", "缺少或非法的 Content-Length")
        length = int(raw_length)
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            if length <= 2 * MAX_BODY_BYTES:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            raise HttpError(413, "payload_too_large", f"请求体超过上限 {MAX_BODY_BYTES} 字节")
        raw = self.rfile.read(length)
        if not raw.strip():
            raise HttpError(400, "invalid_json", "请求体为空，需要 JSON 对象")
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HttpError(400, "invalid_json", f"请求体不是合法 JSON：{exc}") from exc

    def _route_post(self, path: str):
        if path == "/analyze":
            payload = self._read_json_body()
            result = self.server.service.analyze(payload)
            self._send_json(200, result)
            return
        if path == "/health":
            raise HttpError(405, "method_not_allowed", "该路由仅支持 GET")
        raise HttpError(404, "not_found", "路由不存在")

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _method_not_allowed(self):
        self._send_error(
            HttpError(405, "method_not_allowed", f"不支持的方法 {self.command}"),
            {"Allow": "GET, POST"},
        )

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed


def create_server(host: str = "127.0.0.1", port: int = 0, service=None) -> MixedApiServer:
    if service is None:
        raise ValueError("service is required")
    return MixedApiServer((host, int(port)), service)
