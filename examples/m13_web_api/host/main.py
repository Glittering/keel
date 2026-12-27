#!/usr/bin/env python3
"""M13 pure-Host Web API entry with explicit lifecycle events and bind errors."""

from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import sys
import threading
from pathlib import Path

from api import create_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Keel M13 pure-Host Web API example (stdlib only)")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机回环）")
    parser.add_argument("--port", type=int, default=None, help="监听端口；0 表示由系统分配空闲端口；默认读取 KEEL_SERVICE_PORT 或 8080")
    parser.add_argument("--port-file", default=None, help="可选：把实际监听 host/port 写入该 JSON 文件")
    return parser


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    port = args.port if args.port is not None else int(os.environ.get("KEEL_SERVICE_PORT", "8080"))
    try:
        server = create_server(args.host, port)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            reason = f"地址 {args.host}:{port} 已被占用"
        elif exc.errno == errno.EACCES:
            reason = f"没有权限监听 {args.host}:{port}"
        else:
            reason = f"无法监听 {args.host}:{port}：{exc}"
        print(f"webapi.bind_failed: {reason}", file=sys.stderr)
        return 2

    actual_host, actual_port = server.server_address[0], server.server_address[1]
    if args.port_file:
        try:
            _write_json_atomic(Path(args.port_file), {"host": actual_host, "port": actual_port})
        except OSError as exc:
            print(f"webapi.port_file_failed: 无法写入端口文件 {args.port_file}：{exc}", file=sys.stderr)
            server.server_close()
            return 2

    stop = threading.Event()

    def _request_stop(signum, frame):
        stop.set()

    # Be robust when launched by a supervisor/shell that inherited blocked
    # termination signals: the service should still stop gracefully on SIGTERM/SIGINT.
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
    except (AttributeError, OSError):
        pass
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    print(
        json.dumps({"event": "listening", "host": actual_host, "port": actual_port}, ensure_ascii=False),
        flush=True,
    )
    server.timeout = 0.1
    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        server.server_close()
    print(json.dumps({"event": "stopped", "port": actual_port}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
