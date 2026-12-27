"""Minimal pure-Host JSON Web API for M13 (standard library only).

Routes:
  GET  /health             -> {"status":"ok","service":"m13-web-api"}
  GET  /items[?limit=N]    -> {"items":[...],"count":N}
  GET  /items/<id>         -> {"item":{...}}
  POST /items              -> 201 {"item":{...}} (validates name/value)
Unknown routes -> 404 not_found; unsupported methods -> 405 method_not_allowed.
"""

from __future__ import annotations

import json
import math
import re
import threading
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

MAX_BODY_BYTES = 1024 * 1024
SERVICE_NAME = "m13-web-api"
_ITEM_PATH = re.compile(r"^/items/([0-9]+)$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class ItemStore:
    def __init__(self):
        self._lock = threading.Lock()
        self._items: dict[int, dict] = {}
        self._next_id = 1

    def list(self, limit: int | None = None) -> list[dict]:
        with self._lock:
            items = [dict(self._items[key]) for key in sorted(self._items)]
        if limit is not None:
            items = items[:limit]
        return items

    def get(self, item_id: int) -> dict | None:
        with self._lock:
            item = self._items.get(item_id)
            return dict(item) if item is not None else None

    def create(self, name: str, value: int | float) -> dict:
        with self._lock:
            item = {"id": self._next_id, "name": name, "value": value}
            self._items[self._next_id] = item
            self._next_id += 1
            return dict(item)


def validate_item(payload) -> tuple[str, int | float]:
    if not isinstance(payload, dict):
        raise ApiError(
            400,
            "validation_error",
            "请求体必须是 JSON 对象",
            {"field": "body"},
        )
    if "name" not in payload:
        raise ApiError(400, "validation_error", "缺少字段 name", {"field": "name"})
    name = payload["name"]
    if not isinstance(name, str) or not name.strip():
        raise ApiError(400, "validation_error", "name 必须是非空字符串", {"field": "name"})
    if "value" not in payload:
        raise ApiError(400, "validation_error", "缺少字段 value", {"field": "value"})
    value = payload["value"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ApiError(400, "validation_error", "value 必须是有限数字（不能是布尔值）", {"field": "value"})
    extra = sorted(set(payload) - {"name", "value"})
    if extra:
        raise ApiError(
            400,
            "validation_error",
            f"包含未知字段：{extra[0]}",
            {"field": extra[0]},
        )
    return name.strip(), value


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # Skip HTTPServer.server_bind's socket.getfqdn() reverse DNS lookup:
        # on some CI runners it can block for seconds before the port file is
        # published, turning every local server start into a false timeout.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def __init__(self, address, store: ItemStore | None = None):
        self.store = store or ItemStore()
        super().__init__(address, ApiHandler)


class ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "KeelM13WebApi/1.0"

    def log_message(self, fmt, *args):  # keep stdout reserved for lifecycle JSON events
        return

    @property
    def store(self) -> ItemStore:
        return self.server.store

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

    def _send_error(self, exc: ApiError, extra_headers: dict[str, str] | None = None):
        error: dict = {"code": exc.code, "message": exc.message}
        if exc.details is not None:
            error["details"] = exc.details
        self._send_json(exc.status, {"error": error}, extra_headers)

    def _path_and_query(self) -> tuple[str, str]:
        parts = urlsplit(self.path)
        return parts.path, parts.query

    def _handle(self, method: str):
        try:
            path, query = self._path_and_query()
            if method == "GET":
                self._route_get(path, query)
            elif method == "POST":
                self._route_post(path)
            else:  # pragma: no cover - dispatched by explicit do_* methods
                raise ApiError(405, "method_not_allowed", f"不支持的方法 {method}")
        except ApiError as exc:
            self._send_error(exc)
        except Exception as exc:  # defensive: never crash handler thread with traceback body
            self._send_error(ApiError(500, "internal_error", f"服务器内部错误：{type(exc).__name__}"))

    def _route_get(self, path: str, query: str):
        if path == "/health":
            self._send_json(200, {"status": "ok", "service": SERVICE_NAME})
            return
        if path == "/items":
            limit: int | None = None
            params = parse_qs(query, keep_blank_values=True)
            if "limit" in params:
                values = params["limit"]
                raw = values[0] if len(values) == 1 else ""
                if not raw.isdigit():
                    raise ApiError(
                        400,
                        "invalid_parameter",
                        "查询参数 limit 必须是 1..100 的整数",
                        {"parameter": "limit"},
                    )
                limit = int(raw)
                if limit < 1 or limit > 100:
                    raise ApiError(
                        400,
                        "invalid_parameter",
                        "查询参数 limit 必须是 1..100 的整数",
                        {"parameter": "limit"},
                    )
            items = self.store.list(limit=limit)
            self._send_json(200, {"items": items, "count": len(items)})
            return
        match = _ITEM_PATH.match(path)
        if match:
            item = self.store.get(int(match.group(1)))
            if item is None:
                raise ApiError(404, "not_found", "资源不存在")
            self._send_json(200, {"item": item})
            return
        raise ApiError(404, "not_found", "路由不存在")

    def _read_json_body(self):
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ApiError(400, "invalid_json", "缺少 Content-Length，无法读取 JSON 请求体")
        if not raw_length.isdigit():
            raise ApiError(400, "invalid_json", "Content-Length 非法")
        length = int(raw_length)
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            # Drain a small over-limit body so well-behaved clients can finish
            # sending and read the 413 response instead of seeing a broken pipe.
            if length <= 2 * MAX_BODY_BYTES:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            raise ApiError(
                413,
                "payload_too_large",
                f"请求体超过上限 {MAX_BODY_BYTES} 字节",
            )
        raw = self.rfile.read(length)
        if not raw.strip():
            raise ApiError(400, "invalid_json", "请求体为空，需要 JSON 对象")
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "invalid_json", f"请求体不是合法 JSON：{exc}") from exc

    def _route_post(self, path: str):
        if path == "/items":
            payload = self._read_json_body()
            name, value = validate_item(payload)
            item = self.store.create(name, value)
            self._send_json(201, {"item": item}, {"Location": f"/items/{item['id']}"})
            return
        if path == "/health" or _ITEM_PATH.match(path):
            raise ApiError(405, "method_not_allowed", "该路由不支持 POST")
        raise ApiError(404, "not_found", "路由不存在")

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _method_not_allowed(self):
        self._send_error(
            ApiError(405, "method_not_allowed", f"不支持的方法 {self.command}"),
            {"Allow": "GET, POST"},
        )

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed


def create_server(host: str = "127.0.0.1", port: int = 0, store: ItemStore | None = None) -> ApiServer:
    """Create and bind an API server; raises OSError on port/bind failures."""

    return ApiServer((host, int(port)), store=store)
