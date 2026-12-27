#!/usr/bin/env python3
"""M13 Host crawler entry: explicit CLI, JSON output and clear failures."""

from __future__ import annotations

import argparse
import json
import sys

from crawler import FetchError, crawl, write_json


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Keel M13 Host crawler example (stdlib only)")
    parser.add_argument("--url", action="append", required=True, help="起始 URL，可重复指定")
    parser.add_argument("--out", default="crawl_result.json", help="JSON 结果输出路径（相对项目根目录）")
    parser.add_argument("--timeout", type=float, default=5.0, help="单次请求超时秒数")
    parser.add_argument("--retries", type=int, default=2, help="瞬态错误/超时重试次数")
    parser.add_argument("--backoff", type=float, default=0.2, help="重试退避基数秒数")
    parser.add_argument("--delay", type=float, default=0.0, help="相邻请求最小间隔秒数（速率限制）")
    parser.add_argument("--follow", action="store_true", help="跟随同站链接")
    parser.add_argument("--max-pages", type=int, default=10, help="最多处理的 URL 数")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = crawl(
            args.url,
            follow=args.follow,
            max_pages=args.max_pages,
            timeout=args.timeout,
            retries=args.retries,
            backoff=args.backoff,
            delay=args.delay,
        )
    except ValueError as exc:
        print(f"crawler.arguments: {exc}", file=sys.stderr)
        return 2
    try:
        target = write_json(args.out, payload)
    except OSError as exc:
        print(f"project.output.write_failed: 无法写入输出文件 {args.out}（需要 --workspace rw）：{exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "schema": payload["schema"],
                "pages": len(payload["pages"]),
                "errors": len(payload["errors"]),
                "out": str(target),
            },
            ensure_ascii=False,
        )
    )
    return 1 if payload["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
