#!/usr/bin/env python3
"""CI helper for Core-1: corpus consistency check + real native compile smoke."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
CORPUS = BENCH_DIR / "corpus"
REPO = BENCH_DIR.parents[1]
sys.path.insert(0, str(REPO / "python" / "src"))


def check_corpus() -> int:
    from keel.corelang import build_ir, check_source

    manifest = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))
    entries = manifest.get("entries") or []
    legal = [e for e in entries if e.get("expect") == "ok"]
    invalid = [e for e in entries if e.get("expect") == "error"]
    if len(legal) < 25 or len(invalid) < 30:
        print(f"core corpus too small: legal={len(legal)} invalid={len(invalid)}", file=sys.stderr)
        return 1
    failures: list[str] = []
    for entry in entries:
        path = CORPUS / entry["file"]
        source = path.read_text(encoding="utf-8")
        diags = check_source(source, filename=str(path))
        if entry["expect"] == "ok":
            if diags:
                failures.append(f"{entry['id']}: legal unexpectedly failed {[(d.code, d.reason) for d in diags]}")
                continue
            try:
                build_ir(source, filename=str(path))
            except Exception as exc:  # pragma: no cover - reported as failure
                failures.append(f"{entry['id']}: build_ir failed: {exc}")
        else:
            codes = {d.code for d in diags}
            expected = set(entry.get("expected_codes") or [])
            if not diags or not (codes & expected):
                failures.append(f"{entry['id']}: expected {sorted(expected)} got {sorted(codes)}")
    if failures:
        for item in failures:
            print(item, file=sys.stderr)
        return 1
    print(f"core corpus ok: legal={len(legal)} invalid={len(invalid)} total={len(entries)}")
    return 0


def check_native_smoke() -> int:
    from keel.corelang import compile_core, interpret, run_native

    source = """\
class Point:
    x: int
    y: int


def add_point(p: Point, bonus: int) -> int:
    return p.x + p.y + bonus


def main() -> int:
    p: Point = Point(20, 20)
    total: int = add_point(p, 2)
    print_int(total)
    return total
"""
    artifact = compile_core(source)
    result = run_native(artifact)
    ref = interpret(__import__("keel.corelang", fromlist=["build_ir"]).build_ir(source))
    if result.exit_code != 0 or result.value != 42 or result.output != ["42"] or ref.output != ["42"]:
        print(f"core1-native smoke failed: {result}", file=sys.stderr)
        return 1
    c_text = Path(artifact.c_path).read_text(encoding="utf-8")
    if "core_fn_main" not in c_text or "Python.h" in c_text:
        print("core1-native smoke failed: generated C is not standalone", file=sys.stderr)
        return 1
    print("core1-native smoke ok: backend=core1-native output=42")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Keel Core-1 CI corpus + native smoke")
    parser.add_argument("--corpus-only", action="store_true")
    parser.add_argument("--smoke-only", action="store_true")
    args = parser.parse_args(argv)
    rc = 0
    if not args.smoke_only:
        rc = check_corpus()
    if rc == 0 and not args.corpus_only:
        rc = check_native_smoke()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())