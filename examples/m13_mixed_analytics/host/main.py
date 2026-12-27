#!/usr/bin/env python3
"""M13 mixed analytics HTTP entry: Host JSON -> Core-1 ABI -> Host JSON."""

from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import sys
import threading
from pathlib import Path

from analytics import AnalyticsService
from api import create_server
from keel.host.core_abi import CoreLibrary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Keel M13 mixed Host+Core-1 analytics API")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机回环）")
    parser.add_argument("--port", type=int, default=None, help="监听端口；默认读取 KEEL_SERVICE_PORT 或 8090；0 表示由系统分配空闲端口")
    parser.add_argument("--port-file", default=None, help="可选：把实际监听 host/port 写入该 JSON 文件")
    parser.add_argument("--build-dir", default=None, help="项目构建目录（默认 KEEL_PROJECT_BUILD_DIR 或 .keel/project-build）")
    return parser


def _resolve_build_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("KEEL_PROJECT_BUILD_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parents[1] / ".keel" / "project-build"


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _request_stop_factory(stop: threading.Event):
    def _request_stop(signum, frame):
        stop.set()

    return _request_stop


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("KEEL_SERVICE_PORT", "8090")
        try:
            args.port = int(raw_port)
        except ValueError:
            print(f"mixed.invalid_port: KEEL_SERVICE_PORT 不是整数：{raw_port}", file=sys.stderr)
            return 2
    build_dir = _resolve_build_dir(args.build_dir)
    manifest_path = build_dir / "summarize" / "manifest.json"
    if not manifest_path.is_file():
        print(
            f"mixed.kernel_missing: 未找到内核构建产物 {manifest_path}；请先运行 `keel project build`",
            file=sys.stderr,
        )
        return 2
    try:
        lib = CoreLibrary.load(manifest_path)
    except Exception as exc:
        print(f"mixed.kernel_load_failed: 无法加载内核 ABI：{exc}", file=sys.stderr)
        return 2
    try:
        service = AnalyticsService(lib)
    except ValueError as exc:
        print(f"mixed.kernel_invalid: {exc}", file=sys.stderr)
        return 2

    try:
        server = create_server(args.host, args.port, service)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            reason = f"地址 {args.host}:{args.port} 已被占用"
        elif exc.errno == errno.EACCES:
            reason = f"没有权限监听 {args.host}:{args.port}"
        else:
            reason = f"无法监听 {args.host}:{args.port}：{exc}"
        print(f"mixed.bind_failed: {reason}", file=sys.stderr)
        return 2

    actual_host, actual_port = server.server_address[0], server.server_address[1]
    if args.port_file:
        try:
            _write_json_atomic(Path(args.port_file), {"host": actual_host, "port": actual_port})
        except OSError as exc:
            print(f"mixed.port_file_failed: 无法写入端口文件 {args.port_file}：{exc}", file=sys.stderr)
            server.server_close()
            return 2

    stop = threading.Event()
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
    except (AttributeError, OSError):
        pass
    handler = _request_stop_factory(stop)
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)

    print(
        json.dumps(
            {
                "event": "listening",
                "host": actual_host,
                "port": actual_port,
                "kernel": "summarize",
            },
            ensure_ascii=False,
        ),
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
