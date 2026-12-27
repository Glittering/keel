#!/usr/bin/env python3
"""M13 Service Runtime fixture: a tiny HTTP service with deterministic controls.

Endpoints:
  GET /health          -> readiness payload
  GET /echo?msg=...    -> echo back msg + pid
  GET /log?lines=N&size=M -> print N deterministic lines to stdout (for log tests)
  GET /crash           -> print marker then exit with status 9 (crash simulation)
  GET /allocate?mb=N   -> allocate and hold N MiB resident memory (limit tests)

Options:
  --port / KEEL_SERVICE_PORT (Service Runtime injects the allocated port)
  --exit-after-ms / --exit-code -> exit after startup (crash-loop tests)
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import socketserver
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _ServiceHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # Avoid HTTPServer.server_bind's blocking socket.getfqdn() lookup.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class _State:
    def __init__(self) -> None:
        self.pid = os.getpid()
        self.memory_hold: list[bytearray] = []


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Keel M13 managed service fixture")
    parser.add_argument("--host", default=os.environ.get("KEEL_SERVICE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--exit-after-ms", type=int, default=None)
    parser.add_argument("--exit-code", type=int, default=7)
    return parser


def _make_handler(state: _State):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep captured logs deterministic
            return

        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/health":
                self._send_json(200, {"status": "ok", "service": "m13-service-app", "pid": state.pid})
                return
            if parsed.path == "/echo":
                msg = query.get("msg", [""])[0]
                self._send_json(200, {"msg": msg, "pid": state.pid})
                return
            if parsed.path == "/log":
                try:
                    lines = max(0, min(1000, int(query.get("lines", ["1"])[0])))
                    size = max(0, min(1024, int(query.get("size", ["32"])[0])))
                except ValueError:
                    self._send_json(400, {"error": "bad_query"})
                    return
                for index in range(lines):
                    print(f"LOG {index} " + ("x" * size), flush=True)
                self._send_json(200, {"logged": lines})
                return
            if parsed.path == "/allocate":
                try:
                    mb = max(1, min(2048, int(query.get("mb", ["64"])[0])))
                except ValueError:
                    self._send_json(400, {"error": "bad_query"})
                    return
                size = mb * 1024 * 1024
                try:
                    buf = bytearray(size)
                    for offset in range(0, size, 4096):
                        buf[offset] = 1
                    state.memory_hold.append(buf)
                except MemoryError:
                    self._send_json(500, {"error": "memory_error", "mb": mb})
                    return
                self._send_json(
                    200, {"allocated_mb": mb, "held_mb": len(state.memory_hold) * mb, "pid": state.pid}
                )
                return
            if parsed.path == "/crash":
                print("serviceapp.crashing", file=sys.stderr, flush=True)
                print("serviceapp.crashing", flush=True)
                os._exit(9)
            self._send_json(404, {"error": "not_found"})

    return Handler


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.port is not None:
        port = int(args.port)
    else:
        port = int(os.environ.get("KEEL_SERVICE_PORT", "8080"))
    try:
        server = _ServiceHTTPServer((args.host, port), _make_handler(_State()))
    except OSError as exc:
        reason = "address in use" if exc.errno == errno.EADDRINUSE else str(exc)
        print(f"serviceapp.bind_failed: {args.host}:{port}: {reason}", file=sys.stderr, flush=True)
        return 2
    server.daemon_threads = True
    server.timeout = 0.1
    stop = threading.Event()

    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
    except (AttributeError, OSError):
        pass

    def _request_stop(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    actual_port = int(server.server_address[1])
    print(
        json.dumps({"event": "listening", "host": args.host, "port": actual_port}, ensure_ascii=False),
        flush=True,
    )

    if args.exit_after_ms is not None:
        delay = max(0, int(args.exit_after_ms)) / 1000.0

        def _exit_later():
            time.sleep(delay)
            print(
                json.dumps({"event": "exiting", "code": args.exit_code}, ensure_ascii=False),
                flush=True,
            )
            os._exit(int(args.exit_code))

        threading.Thread(target=_exit_later, name="serviceapp-exit-timer", daemon=True).start()

    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        server.server_close()
    print(json.dumps({"event": "stopped", "port": actual_port}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
