"""M3 evidence bundles, test protection, differential/fuzz checks and verdicts.

This module is the deterministic core of "automatic evidence and acceptance":
it turns existing test results, differential/fuzz comparisons between the
interpreted baseline and a candidate (native kernel or patched file), and a
same-machine benchmark into an EvidenceBundle with a pass / fail /
insufficient_evidence verdict. No LLM is involved.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from .record import utc_now_iso

SCHEMA = "keel.m3.evidence.v1"
TEST_MANIFEST_SCHEMA = "keel.m3.test-manifest.v1"
SPEEDUP_THRESHOLD = 1.2
MANUAL_TOLERANCE_PCT = 15.0


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    ).encode("utf-8")


def _bundle_id(candidate: Mapping[str, Any], baseline: Mapping[str, Any]) -> str:
    digest = hashlib.sha256(
        _canonical({"schema": SCHEMA, "candidate": dict(candidate), "baseline": dict(baseline)})
    ).hexdigest()
    return f"e_{digest[:12]}"


def _fmt(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def compute_verdict(checks: Mapping[str, Any], candidate_kind: str = "kernel") -> tuple[str, list[str]]:
    """Return (verdict, reasons) from the checks section of a bundle.

    Any failed check is a hard `fail`; otherwise missing/unavailable evidence
    yields `insufficient_evidence`; only complete, passing evidence is `pass`.
    """
    failures: list[str] = []
    missing: list[str] = []

    tests = checks.get("tests") or {}
    status = tests.get("status")
    if status == "rejected":
        files = list(tests.get("modified_tests") or []) + list(tests.get("missing_tests") or [])
        detail = ", ".join(str(item) for item in files)
        failures.append(
            "test protection rejected: protected test files modified/missing"
            + (f": {detail}" if detail else "")
        )
    elif status == "fail":
        failures.append(
            "tests failed: "
            f"{tests.get('failed', 0)} failed, {tests.get('errors', 0)} errors, "
            f"{tests.get('passed', 0)}/{tests.get('total', 0)} passed"
        )
    elif status == "error":
        missing.append(f"tests did not complete: {_text(tests.get('detail')) or 'error'}")
    elif status == "no_tests" or not status:
        missing.append("no tests found (existing test suite is required evidence)")
    elif status != "pass":
        missing.append(f"tests evidence unavailable (status {status!r})")
    if tests.get("protected") is False and status != "rejected":
        files = ", ".join(str(item) for item in tests.get("modified_tests") or [])
        failures.append(
            "test protection flagged modified test files"
            + (f": {files}" if files else "")
        )

    differential = checks.get("differential") or {}
    diff_status = differential.get("status")
    mismatches = int(differential.get("mismatches") or 0)
    if diff_status == "fail" or mismatches > 0:
        detail = ""
        details = differential.get("details") or []
        if details and isinstance(details[0], dict):
            detail = str(details[0].get("reason") or "")
        failures.append(
            f"differential mismatch: {mismatches}/{differential.get('cases', 0)} cases differ"
            + (f" ({detail})" if detail else "")
        )
    elif diff_status == "error" or diff_status != "pass" or int(differential.get("cases") or 0) <= 0:
        missing.append(
            "differential evidence missing or failed to run"
            + (f": {_text(differential.get('detail') or differential.get('reason'))}" if differential.get("detail") or differential.get("reason") else "")
        )

    fuzz = checks.get("fuzz") or {}
    fuzz_status = fuzz.get("status")
    fuzz_mismatches = int(fuzz.get("mismatches") or 0)
    fuzz_crashes = int(fuzz.get("crashes") or 0)
    guard_failures = int(fuzz.get("guard_failures") or 0)
    if fuzz_status == "fail" or fuzz_mismatches > 0 or fuzz_crashes > 0 or guard_failures > 0:
        failures.append(
            "fuzz failed: "
            f"{fuzz_mismatches} mismatches, {fuzz_crashes} crashes, "
            f"{guard_failures} guard failures"
        )
    elif fuzz_status == "error" or fuzz_status != "pass" or int(fuzz.get("cases") or 0) <= 0:
        missing.append(
            "fuzz evidence missing or failed to run"
            + (f": {_text(fuzz.get('detail') or fuzz.get('reason'))}" if fuzz.get("detail") or fuzz.get("reason") else "")
        )

    bench = checks.get("bench") or {}
    bench_status = bench.get("status")
    if candidate_kind == "kernel":
        if bench_status == "fail" or bench.get("accepted") is False:
            speedup = bench.get("speedup")
            threshold = bench.get("threshold", SPEEDUP_THRESHOLD)
            failures.append(
                f"benchmark failed: speedup {speedup}x below threshold {threshold}x"
            )
        elif bench_status == "error" or bench_status not in ("pass",):
            missing.append(
                "benchmark evidence missing or failed to run"
                + (f": {_text(bench.get('detail') or bench.get('reason'))}" if bench.get("detail") or bench.get("reason") else "")
            )
        manual = bench.get("manual")
        if isinstance(manual, dict):
            if manual.get("within_tolerance") is False:
                failures.append(
                    "manual benchmark mismatch: reported speedup "
                    f"{bench.get('speedup')}x differs from manual {manual.get('speedup')}x "
                    f"by {manual.get('relative_error_pct')}% "
                    f"(tolerance {manual.get('tolerance_pct', MANUAL_TOLERANCE_PCT)}%)"
                )
        elif bench_status == "pass":
            missing.append("manual benchmark check missing")
    elif candidate_kind == "patch":
        if bench_status not in ("not_applicable", None):
            if bench_status == "fail" or bench.get("accepted") is False:
                failures.append(
                    f"benchmark failed: speedup {bench.get('speedup')}x below threshold "
                    f"{bench.get('threshold', SPEEDUP_THRESHOLD)}x"
                )

    if failures:
        return "fail", failures
    if missing:
        return "insufficient_evidence", missing
    return "pass", []


def make_bundle(
    *,
    candidate: Mapping[str, Any],
    baseline: Mapping[str, Any],
    checks: Mapping[str, Any],
    fallback: Mapping[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build a complete EvidenceBundle JSON object with a deterministic id."""
    kind = str(candidate.get("kind") or "kernel")
    verdict, reasons = compute_verdict(checks, kind)
    fallback_payload = dict(fallback) if isinstance(fallback, Mapping) else {}
    fallback_payload.setdefault("triggered", 0)
    fallback_payload.setdefault("reasons", {})
    return {
        "schema": SCHEMA,
        "bundle_id": _bundle_id(candidate, baseline),
        "created_at": created_at or utc_now_iso(),
        "candidate": dict(candidate),
        "baseline": dict(baseline),
        "checks": dict(checks),
        "fallback": fallback_payload,
        "verdict": verdict,
        "reasons": reasons,
    }


def _candidate_line(candidate: Mapping[str, Any]) -> str:
    kind = _fmt(candidate.get("kind"))
    function = _fmt(candidate.get("function"))
    line = candidate.get("line")
    location = f"`{function}`" + (f" (line {line})" if line is not None else "")
    if kind == "patch":
        artifact = f"candidate `{_fmt(candidate.get('candidate_path'))}` — `{_fmt(candidate.get('patch_sha'))}`"
    else:
        artifact = f"kernel `{_fmt(candidate.get('kernel_path'))}` — `{_fmt(candidate.get('kernel_sha'))}`"
    return f"{kind} {location} — {artifact}"


def _bench_summary(bench: Mapping[str, Any]) -> str:
    status = bench.get("status")
    if status == "not_applicable":
        return "not applicable (patch candidate)"
    parts = [
        f"speedup {_fmt(bench.get('speedup'))}x (threshold {_fmt(bench.get('threshold'))}x, "
        f"accepted {_fmt(bench.get('accepted'))})"
    ]
    manual = bench.get("manual")
    if isinstance(manual, dict):
        parts.append(
            f"manual {_fmt(manual.get('speedup'))}x, "
            f"error {_fmt(manual.get('relative_error_pct'))}% "
            f"≤ {_fmt(manual.get('tolerance_pct', MANUAL_TOLERANCE_PCT))}%"
            if manual.get("within_tolerance")
            else f"manual {_fmt(manual.get('speedup'))}x, "
            f"error {_fmt(manual.get('relative_error_pct'))}% "
            f"> {_fmt(manual.get('tolerance_pct', MANUAL_TOLERANCE_PCT))}%"
        )
    return "; ".join(parts)


def _detail_lines(details: Any, limit: int = 5) -> list[str]:
    if not isinstance(details, list) or not details:
        return ["  - none"]
    lines = []
    for item in details[:limit]:
        if isinstance(item, dict):
            prefix = f"{item.get('suite', 'case')} #{item.get('case')}"
            if item.get("shape") is not None:
                prefix += f" shape {item.get('shape')}"
            reason = item.get("reason") or (
                f"mismatch: expected {item.get('expected')!r}, got {item.get('actual')!r}"
            )
            lines.append(f"  - {prefix}: {reason}")
        else:
            lines.append(f"  - {item}")
    if len(details) > limit:
        lines.append(f"  - … {len(details) - limit} more")
    return lines


def render_markdown(bundle: Mapping[str, Any]) -> str:
    """Render an EvidenceBundle as a human-readable markdown report."""
    candidate = bundle.get("candidate") or {}
    baseline = bundle.get("baseline") or {}
    checks = bundle.get("checks") or {}
    tests = checks.get("tests") or {}
    differential = checks.get("differential") or {}
    fuzz = checks.get("fuzz") or {}
    bench = checks.get("bench") or {}
    fallback = bundle.get("fallback") or {}
    verdict = bundle.get("verdict")

    lines = [
        f"# EvidenceBundle {bundle.get('bundle_id')}",
        "",
        f"- **Schema**: `{bundle.get('schema')}`",
        f"- **Created**: `{bundle.get('created_at')}`",
        f"- **Verdict**: `{verdict}`",
        f"- **Candidate**: {_candidate_line(candidate)}",
        f"- **Baseline**: `{_fmt(baseline.get('entry'))}` — `{_fmt(baseline.get('code_hash'))}`"
        + (f" (run `{baseline.get('run_id')}`)" if baseline.get("run_id") else ""),
        "",
        "## Checks",
        "",
        "| Check | Status | Summary |",
        "|---|---|---|",
        f"| Tests | `{_fmt(tests.get('status'))}` | "
        f"{tests.get('passed', 0)} passed, {tests.get('failed', 0)} failed, "
        f"{tests.get('errors', 0)} errors, {tests.get('skipped', 0)} skipped "
        f"({_fmt(tests.get('runner'))}) |",
        f"| Differential | `{_fmt(differential.get('status'))}` | "
        f"{differential.get('cases', 0)} cases, {differential.get('mismatches', 0)} mismatches "
        f"({_fmt(differential.get('oracle'))}) |",
        f"| Fuzz | `{_fmt(fuzz.get('status'))}` | "
        f"{fuzz.get('cases', 0)} cases, {fuzz.get('mismatches', 0)} mismatches, "
        f"{fuzz.get('crashes', 0)} crashes, guard rejections "
        f"{fuzz.get('guard_rejections', 0)}/{fuzz.get('guard_cases', 0)} |",
        f"| Benchmark | `{_fmt(bench.get('status'))}` | {_bench_summary(bench)} |",
        "",
        "## Tests",
        "",
        f"- **Runner**: `{_fmt(tests.get('runner'))}` (source: {_fmt(tests.get('source'))})",
        f"- **Counts**: total {tests.get('total', 0)}, passed {tests.get('passed', 0)}, "
        f"failed {tests.get('failed', 0)}, errors {tests.get('errors', 0)}, "
        f"skipped {tests.get('skipped', 0)}",
        f"- **Protection**: protected `{_fmt(tests.get('protected'))}`; "
        f"modified {tests.get('modified_tests') or []}; "
        f"missing {tests.get('missing_tests') or []}; "
        f"added {tests.get('added_tests') or []}",
    ]
    if tests.get("detail"):
        lines.append(f"- **Detail**: `{tests.get('detail')}`")
    lines.extend(
        [
            "",
            "## Differential",
            "",
            f"- **Oracle**: `{_fmt(differential.get('oracle'))}`",
            f"- **Cases**: {differential.get('cases', 0)}, mismatches {differential.get('mismatches', 0)}",
            "- **Details**:",
            *_detail_lines(differential.get("details")),
            "",
            "## Fuzz",
            "",
            f"- **Cases**: {fuzz.get('cases', 0)}, mismatches {fuzz.get('mismatches', 0)}, "
            f"crashes {fuzz.get('crashes', 0)}",
            f"- **Guard**: {fuzz.get('guard_cases', 0)} cases, "
            f"{fuzz.get('guard_rejections', 0)} rejections, "
            f"{fuzz.get('guard_failures', 0)} failures",
            "- **Details**:",
            *_detail_lines(fuzz.get("details")),
            "",
            "## Benchmark",
            "",
            f"- **Status**: `{_fmt(bench.get('status'))}`, same_machine `{_fmt(bench.get('same_machine'))}`, "
            f"reps {bench.get('reps', 0)}",
            f"- **Median ms**: baseline `{_fmt(bench.get('baseline'))}`, "
            f"candidate `{_fmt(bench.get('candidate'))}`",
            f"- **Speedup**: `{_fmt(bench.get('speedup'))}x` "
            f"(threshold `{_fmt(bench.get('threshold'))}x`, accepted `{_fmt(bench.get('accepted'))}`)",
        ]
    )
    manual = bench.get("manual")
    if isinstance(manual, dict):
        lines.append(
            f"- **Manual check**: speedup `{_fmt(manual.get('speedup'))}x`, "
            f"relative error `{_fmt(manual.get('relative_error_pct'))}%` "
            f"(tolerance `{_fmt(manual.get('tolerance_pct', MANUAL_TOLERANCE_PCT))}%`), "
            f"within_tolerance `{_fmt(manual.get('within_tolerance'))}`"
        )
    elif bench.get("status") != "not_applicable":
        lines.append("- **Manual check**: none")
    lines.extend(
        [
            "",
            "## Fallback",
            "",
            f"- **Triggered**: {fallback.get('triggered', 0)}",
            "- **Reasons**:",
        ]
    )
    reasons_map = fallback.get("reasons") or {}
    if isinstance(reasons_map, dict) and reasons_map:
        for key, count in sorted(reasons_map.items()):
            lines.append(f"  - `{key}`: {count}")
    else:
        lines.append("  - none")
    lines.extend(["", "## Reasons", ""])
    verdict_reasons = bundle.get("reasons") or []
    if verdict_reasons:
        for reason in verdict_reasons:
            lines.append(f"- {reason}")
    else:
        lines.append("- none")
    lines.append("")
    return "\n".join(lines)
