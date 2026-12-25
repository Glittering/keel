"""M4 Agent layer core: report diagnosis, proposal validation and whitelist gates.

The LLM (if any) stays outside the runtime: an external coding agent reads the
Keel report and submits a structured proposal file. This module validates the
proposal deterministically, rejects attempts to change tests/expectations or
runtime policy, and verifies whether a change is on the low-risk `auto`
whitelist. Actual branch/PR handling lives in the workflow section below.
"""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

AGENT_SCHEMA = "keel.m4.agent.v1"
PR_SCHEMA = "keel.m4.pr.v1"
PROPOSAL_SCHEMA = "keel.m4.proposal.v1"

# Only these mechanical, low-risk transformations may be auto-merged.
WHITELIST_TRANSFORMS = (
    "local-annotation",
    "loop-invariant-hoist",
    "pure-specialization-marker",
)

_SPECIALIZE_MARKER = "# keel: specialize"
_POLICY_PATHS = {
    "python/src/keel/policy.py",
    "docs/PLAN.md",
    "docs/DECISIONS.md",
}
_TEST_MANIFEST_NAMES = {
    "test-manifest.json",
    "test_manifest.json",
    "keel-test-manifest.json",
}


class ProposalRejected(ValueError):
    """The proposal is invalid, targets protected files, or is unsafe."""


# ---------------------------------------------------------------------------
# Diagnosis


def _fmt_num(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "n/a"


def _source_excerpt(
    source_text: str | None, line: int | None, function: str | None
) -> str | None:
    if not source_text:
        return None
    lines = source_text.splitlines()
    if not lines:
        return None
    target: int | None = None
    if function:
        for index, text in enumerate(lines):
            if text.lstrip().startswith(f"def {function}("):
                target = index
                break
    if target is None and line is not None and 1 <= int(line) <= len(lines):
        target = int(line) - 1
    if target is None:
        return None
    end = min(len(lines), target + 9)
    snippet = "\n".join(lines[target:end]).rstrip()
    if not snippet:
        return None
    return f"```python\n{snippet}\n```"


def diagnose(
    record: Mapping[str, Any],
    *,
    bundle: Mapping[str, Any] | None = None,
    source_text: str | None = None,
    agent_notes: str | None = None,
) -> str:
    """Turn a RunRecord (+ optional EvidenceBundle) into readable diagnosis."""
    lines: list[str] = ["## Diagnosis", ""]

    status = record.get("status", "unknown")
    exit_info = record.get("exit") or {}
    quota = record.get("quota_used") or {}
    entry = record.get("entry") or "<unknown>"
    lines.append(
        f"- **Baseline run**: status `{status}`, exit `{exit_info.get('code')}` "
        f"({_fmt_num(quota.get('wall_ms'))}ms wall, "
        f"{_fmt_num(quota.get('cpu_ms'))}ms CPU) — `{entry}`"
    )

    exception = record.get("exception")
    if isinstance(exception, Mapping):
        lines.append(
            "- **Exception**: "
            f"`{exception.get('type', 'Exception')}: {exception.get('message', '')}`"
        )

    profile = record.get("profile") or {}
    top = profile.get("top") or []
    hotspot = top[0] if top and isinstance(top[0], Mapping) else None
    if hotspot:
        location = f"{hotspot.get('file', '?')}:{hotspot.get('line', '?')}"
        share = hotspot.get("share")
        share_text = f"{_fmt_num(float(share) * 100.0, 1)}% share" if isinstance(
            share, (int, float)
        ) else "share n/a"
        lines.append(
            f"- **Hotspot**: `{hotspot.get('func', '?')}` at `{location}` "
            f"({_fmt_num(hotspot.get('self_ms'), 3)}ms self, {share_text})"
        )
    else:
        lines.append("- **Hotspot**: no Python hotspot recorded")

    optimization = record.get("optimization") or {}
    if isinstance(optimization, Mapping) and optimization:
        opt_parts = [f"status `{optimization.get('status', 'unknown')}`"]
        if optimization.get("function"):
            opt_parts.append(f"function `{optimization.get('function')}`")
        if optimization.get("backend"):
            opt_parts.append(f"backend `{optimization.get('backend')}`")
        if optimization.get("reason"):
            opt_parts.append(f"reason: {optimization.get('reason')}")
        bench = optimization.get("benchmark")
        if isinstance(bench, Mapping) and bench.get("speedup") is not None:
            opt_parts.append(
                f"speedup {_fmt_num(bench.get('speedup'))}x "
                f"(threshold {_fmt_num(bench.get('threshold'), 1)}x, "
                f"accepted={bench.get('accepted')})"
            )
        lines.append("- **Optimization**: " + ", ".join(opt_parts))

        runtime = optimization.get("runtime")
        if isinstance(runtime, Mapping):
            reasons = runtime.get("reasons") or {}
            fallback_text = (
                f"calls={runtime.get('calls', 0)}, "
                f"kernel_calls={runtime.get('kernel_calls', 0)}, "
                f"fallback_calls={runtime.get('fallback_calls', 0)}"
            )
            lines.append(f"- **Runtime fallback**: {fallback_text}")
            if isinstance(reasons, Mapping) and reasons:
                for reason, count in sorted(reasons.items()):
                    lines.append(f"  - {reason}: {count}")
            elif int(runtime.get("fallback_calls") or 0) == 0:
                lines.append("  - no fallback reasons recorded")

    if isinstance(bundle, Mapping):
        lines.append("")
        lines.append("### Evidence")
        lines.append(
            f"- **Verdict**: `{bundle.get('verdict', 'unknown')}` "
            f"(bundle `{bundle.get('bundle_id', 'unknown')}`)"
        )
        checks = bundle.get("checks") or {}
        if isinstance(checks, Mapping):
            tests = checks.get("tests") or {}
            if isinstance(tests, Mapping) and tests:
                lines.append(
                    "- **Tests**: "
                    f"`{tests.get('status')}` "
                    f"({tests.get('passed', 0)}/{tests.get('total', 0)} passed, "
                    f"protected={tests.get('protected')})"
                )
            diff = checks.get("differential") or {}
            if isinstance(diff, Mapping) and diff:
                lines.append(
                    "- **Differential**: "
                    f"`{diff.get('status')}` "
                    f"({diff.get('mismatches', 0)}/{diff.get('cases', 0)} mismatches)"
                )
            fuzz = checks.get("fuzz") or {}
            if isinstance(fuzz, Mapping) and fuzz:
                lines.append(
                    "- **Fuzz**: "
                    f"`{fuzz.get('status')}` "
                    f"({fuzz.get('mismatches', 0)} mismatches, "
                    f"{fuzz.get('guard_failures', 0)} guard failures)"
                )
            bench = checks.get("bench") or {}
            if isinstance(bench, Mapping) and bench.get("status") not in (None, "not_applicable"):
                lines.append(
                    "- **Benchmark**: "
                    f"`{bench.get('status')}` "
                    f"speedup {_fmt_num(bench.get('speedup'))}x "
                    f"(threshold {_fmt_num(bench.get('threshold'), 1)}x)"
                )
        reasons = bundle.get("reasons") or []
        if reasons:
            lines.append("- **Reasons**:")
            for reason in reasons:
                lines.append(f"  - {reason}")

    function = None
    line = None
    if hotspot:
        function = hotspot.get("func")
        line = hotspot.get("line")
    if not function and isinstance(optimization, Mapping):
        function = optimization.get("function")
        line = line or optimization.get("line")

    snippet = _source_excerpt(source_text, line, function)
    if snippet:
        lines.append("")
        lines.append("### Relevant code")
        lines.append(snippet)

    if agent_notes and agent_notes.strip():
        lines.append("")
        lines.append("### Agent notes")
        lines.append(agent_notes.strip())

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Proposal validation (protected paths, schema, real changes)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _normalized_rel_path(raw: Any) -> PurePosixPath:
    if not isinstance(raw, str) or not raw.strip():
        raise ProposalRejected("proposal change path must be a non-empty string")
    if "\\" in raw:
        raise ProposalRejected(f"proposal change path must be POSIX-relative: {raw!r}")
    candidate = Path(raw)
    if candidate.is_absolute():
        raise ProposalRejected(f"proposal change path must be relative: {raw!r}")
    posix = PurePosixPath(raw)
    if any(part in ("..", "") for part in posix.parts) or "." in posix.parts:
        raise ProposalRejected(f"unsafe proposal change path: {raw!r}")
    if not posix.parts:
        raise ProposalRejected(f"unsafe proposal change path: {raw!r}")
    return posix


def _looks_like_test_file(path: PurePosixPath) -> bool:
    name = path.name
    return (
        (name.startswith("test_") and name.endswith(".py"))
        or (name.endswith("_test.py"))
        or name == "conftest.py"
    )


def _resolve_tests_dir(
    workspace: Path, tests_dir: str | Path | None, entry: str | None
) -> Path:
    if tests_dir is not None:
        root = Path(tests_dir)
        if not root.is_absolute():
            root = workspace / root
        return root.resolve()
    if entry:
        parent = (workspace / entry).parent
        return (parent / "tests").resolve()
    return (workspace / "tests").resolve()


def validate_proposal(
    proposal: Mapping[str, Any],
    *,
    workspace: str | Path,
    tests_dir: str | Path | None = None,
    entry: str | None = None,
) -> dict[str, Any]:
    """Validate a proposal and return a normalized copy.

    Raises ProposalRejected for schema errors, path escapes, modifications to
    existing test files/expectations, edits to runtime policy, or no-op
    proposals. Adding new test files under the tests directory is allowed (as
    supplementary evidence); existing tests stay protected by their hashes.
    """
    root = Path(workspace).resolve()
    if not isinstance(proposal, Mapping):
        raise ProposalRejected("invalid proposal: expected a JSON object")
    if proposal.get("schema") != PROPOSAL_SCHEMA:
        raise ProposalRejected(
            f"invalid proposal schema: {proposal.get('schema')!r} "
            f"(expected {PROPOSAL_SCHEMA!r})"
        )
    summary = proposal.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ProposalRejected("proposal summary must be a non-empty string")
    transform = proposal.get("transform")
    if not isinstance(transform, str) or not transform.strip():
        raise ProposalRejected("proposal transform must be a non-empty string")
    raw_changes = proposal.get("changes")
    if not isinstance(raw_changes, list) or not raw_changes:
        raise ProposalRejected("proposal changes must be a non-empty list")
    diagnosis_notes = proposal.get("diagnosis")
    if diagnosis_notes is not None and not isinstance(diagnosis_notes, str):
        raise ProposalRejected("proposal diagnosis must be a string when provided")
    evaluation = proposal.get("evaluation")
    if evaluation is not None and not isinstance(evaluation, Mapping):
        raise ProposalRejected("proposal evaluation must be an object when provided")

    tests_root = _resolve_tests_dir(root, tests_dir, entry)
    normalized_changes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_changes):
        if not isinstance(raw, Mapping):
            raise ProposalRejected(f"proposal change #{index} must be an object")
        rel = _normalized_rel_path(raw.get("path"))
        rel_text = rel.as_posix()
        if rel_text in seen:
            raise ProposalRejected(f"duplicate proposal change path: {rel_text}")
        seen.add(rel_text)
        content = raw.get("content")
        if not isinstance(content, str):
            raise ProposalRejected(
                f"proposal change for {rel_text} must include full string content"
            )
        target = root / rel_text
        resolved = target.resolve()
        if not _is_within(resolved, root):
            raise ProposalRejected(f"proposal path escapes workspace: {rel_text}")
        if target.exists() and target.is_dir():
            raise ProposalRejected(f"proposal path is a directory: {rel_text}")

        parts = rel.parts
        if ".git" in parts or ".keel" in parts:
            raise ProposalRejected(
                f"protected workspace metadata path cannot be changed: {rel_text}"
            )
        if rel_text in _POLICY_PATHS or rel_text.startswith("python/src/keel/policy"):
            raise ProposalRejected(
                f"protected policy file cannot be changed: {rel_text}"
            )
        if rel.name in _TEST_MANIFEST_NAMES:
            raise ProposalRejected(
                f"protected test manifest cannot be changed: {rel_text}"
            )

        in_tests = _is_within(resolved, tests_root)
        existed = target.exists()
        existing: str | None = None
        if existed:
            try:
                existing = target.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                raise ProposalRejected(
                    f"protected binary file cannot be changed by proposal: {rel_text}"
                ) from None

        if in_tests:
            if existed:
                if existing != content:
                    raise ProposalRejected(
                        "protected test file cannot be modified or deleted: "
                        f"{rel_text}"
                    )
                # Identical rewrite is a no-op; keep it out of the applied changes.
                continue
        elif _looks_like_test_file(rel):
            raise ProposalRejected(
                "protected test/expectation file cannot be modified or added "
                f"outside tests dir: {rel_text}"
            )

        if existed and existing == content:
            continue
        normalized_changes.append(
            {"path": rel_text, "content": content, "existed": existed}
        )

    if not normalized_changes:
        raise ProposalRejected("proposal makes no changes")

    result: dict[str, Any] = {
        "schema": PROPOSAL_SCHEMA,
        "summary": summary.strip(),
        "transform": transform.strip(),
        "changes": normalized_changes,
    }
    if isinstance(diagnosis_notes, str):
        result["diagnosis"] = diagnosis_notes
    if isinstance(evaluation, Mapping):
        clean_eval: dict[str, Any] = {}
        if "function" in evaluation:
            if not isinstance(evaluation["function"], str):
                raise ProposalRejected("proposal evaluation.function must be a string")
            clean_eval["function"] = evaluation["function"]
        if "line" in evaluation:
            if not isinstance(evaluation["line"], int) or isinstance(evaluation["line"], bool):
                raise ProposalRejected("proposal evaluation.line must be an integer")
            clean_eval["line"] = evaluation["line"]
        if "shapes" in evaluation:
            if not isinstance(evaluation["shapes"], list):
                raise ProposalRejected("proposal evaluation.shapes must be a list")
            clean_eval["shapes"] = evaluation["shapes"]
        result["evaluation"] = clean_eval
    return result


def load_proposal(path: str | Path) -> dict[str, Any]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ProposalRejected(f"cannot read proposal: {exc}") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProposalRejected(f"invalid proposal JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ProposalRejected("invalid proposal: expected a JSON object")
    return data


# ---------------------------------------------------------------------------
# Auto-merge whitelist verification (verify the actual patch, never the label)


class _LocalAnnotationNormalizer(ast.NodeTransformer):
    def visit_AnnAssign(self, node: ast.AnnAssign):  # noqa: N802 - AST visitor
        self.generic_visit(node)
        if (
            isinstance(node.target, ast.Name)
            and node.value is not None
            and getattr(node, "simple", 1) == 1
        ):
            return ast.copy_location(
                ast.Assign(targets=[node.target], value=node.value, type_comment=None),
                node,
            )
        return node


def _local_annotation_count(tree: ast.AST) -> int:
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.value is not None
        and getattr(node, "simple", 1) == 1
    )


def _check_local_annotation(before: str, after: str) -> tuple[bool, str]:
    before_tree = ast.parse(before)
    after_tree = ast.parse(after)
    changed = _LocalAnnotationNormalizer().visit(copy.deepcopy(after_tree))
    ast.fix_missing_locations(changed)
    if ast.dump(changed) != ast.dump(before_tree):
        return (
            False,
            "local-annotation must only add annotations to local variables; "
            "other statements changed",
        )
    if _local_annotation_count(after_tree) <= _local_annotation_count(before_tree):
        return False, "local-annotation did not add any local variable annotation"
    return True, "only local variable annotations were added"


def _is_specialize_marker(line: str) -> bool:
    return line.strip() == _SPECIALIZE_MARKER


def _check_specialize_marker(before: str, after: str) -> tuple[bool, str]:
    before_lines = before.splitlines()
    after_lines = after.splitlines()
    old_markers = sum(1 for line in before_lines if _is_specialize_marker(line))
    new_marker_count = sum(1 for line in after_lines if _is_specialize_marker(line))
    if new_marker_count <= old_markers:
        return False, "no new `# keel: specialize` marker was added"
    stripped = [
        line for line in after_lines if not _is_specialize_marker(line)
    ]
    if stripped != before_lines:
        return (
            False,
            "pure-specialization-marker must only add `# keel: specialize` "
            "marker lines; other text changed",
        )
    for index, line in enumerate(after_lines):
        if not _is_specialize_marker(line):
            continue
        if index + 1 >= len(after_lines):
            return False, "specialize marker must be directly above a top-level def"
        next_line = after_lines[index + 1]
        if not next_line.startswith("def "):
            return (
                False,
                "specialize marker must be directly above a top-level `def`",
            )
    ast.parse(after)
    ast.parse(before)
    return True, "only specialize marker lines were added above top-level functions"


def _is_hoistable_expr(expr: ast.AST) -> bool:
    allowed = (
        ast.Name,
        ast.Constant,
        ast.BinOp,
        ast.UnaryOp,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.UAdd,
        ast.USub,
        ast.Load,
    )
    for node in ast.walk(expr):
        if not isinstance(node, allowed):
            return False
        if isinstance(node, ast.Constant) and not isinstance(
            node.value, (int, float, complex)
        ):
            return False
    return True


def _names_in(node: ast.AST) -> set[str]:
    return {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
    }


def _store_names(node: ast.AST) -> set[str]:
    return {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del))
    }


def _contains_nested_scope(node: ast.AST) -> bool:
    return any(
        isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))
        for child in ast.walk(node)
    )


def _can_hoist(var: str, expr: ast.AST, loop: ast.For) -> bool:
    if not _is_hoistable_expr(expr):
        return False
    if _contains_nested_scope(loop):
        return False
    stores = _store_names(loop)
    if var in stores:
        return False
    expr_names = _names_in(expr)
    if var in expr_names or expr_names & stores:
        return False
    return True


class _ReplaceName(ast.NodeTransformer):
    def __init__(self, name: str, replacement: ast.AST):
        self.name = name
        self.replacement = replacement

    def visit_Name(self, node: ast.Name):  # noqa: N802 - AST visitor
        if node.id == self.name and isinstance(node.ctx, ast.Load):
            return ast.copy_location(copy.deepcopy(self.replacement), node)
        return node


def _undo_hoists_in_body(body: list[ast.stmt]) -> tuple[list[ast.stmt], int]:
    out: list[ast.stmt] = []
    count = 0
    index = 0
    while index < len(body):
        stmt = body[index]
        loop = body[index + 1] if index + 1 < len(body) else None
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(loop, ast.For)
        ):
            var = stmt.targets[0].id
            if _can_hoist(var, stmt.value, loop):
                new_loop = _ReplaceName(var, stmt.value).visit(copy.deepcopy(loop))
                assert isinstance(new_loop, ast.For)
                count += _undo_hoists(new_loop)
                out.append(new_loop)
                count += 1
                index += 2
                continue
        count += _undo_hoists(stmt)
        out.append(stmt)
        index += 1
    return out, count


def _undo_hoists(node: ast.AST) -> int:
    count = 0
    for field, value in ast.iter_fields(node):
        if isinstance(value, list):
            if value and all(isinstance(item, ast.stmt) for item in value):
                new_body, child_count = _undo_hoists_in_body(value)
                setattr(node, field, new_body)
                count += child_count
            else:
                for item in value:
                    if isinstance(item, ast.AST):
                        count += _undo_hoists(item)
        elif isinstance(value, ast.AST):
            count += _undo_hoists(value)
    return count


def _check_loop_hoist(before: str, after: str) -> tuple[bool, str]:
    before_tree = ast.parse(before)
    after_tree = ast.parse(after)
    if ast.dump(before_tree) == ast.dump(after_tree):
        return False, "loop-invariant-hoist made no AST change"
    normalized_before = copy.deepcopy(before_tree)
    before_hoists = _undo_hoists(normalized_before)
    normalized_after = copy.deepcopy(after_tree)
    after_hoists = _undo_hoists(normalized_after)
    if after_hoists <= before_hoists:
        return False, "loop-invariant-hoist did not add a hoisted invariant assignment"
    if ast.dump(normalized_after) != ast.dump(normalized_before):
        return (
            False,
            "loop-invariant-hoist is not equivalent to the original loop "
            "(only pure invariant subexpressions may be hoisted)",
        )
    return True, "loop-invariant expression was hoisted without semantic change"


def check_whitelist(transform: str, before: str, after: str) -> tuple[bool, str]:
    """Verify a proposed change against the auto-merge whitelist.

    Checks the actual before/after file content rather than trusting the
    transform label. Returns (ok, readable_reason).
    """
    if transform not in WHITELIST_TRANSFORMS:
        return (
            False,
            f"transform {transform!r} is not on the auto whitelist "
            f"({', '.join(WHITELIST_TRANSFORMS)})",
        )
    try:
        if transform == "local-annotation":
            return _check_local_annotation(before, after)
        if transform == "pure-specialization-marker":
            return _check_specialize_marker(before, after)
        return _check_loop_hoist(before, after)
    except SyntaxError as exc:
        return False, f"cannot parse proposed change: {exc}"
