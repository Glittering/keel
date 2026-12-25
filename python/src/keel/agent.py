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
        if "arg_spec" in evaluation:
            if not isinstance(evaluation["arg_spec"], list):
                raise ProposalRejected("proposal evaluation.arg_spec must be a list")
            clean_eval["arg_spec"] = evaluation["arg_spec"]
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
    return True, "local-annotation: only local variable annotations were added"


def _is_specialize_marker(line: str) -> bool:
    return line.strip() == _SPECIALIZE_MARKER


def _check_specialize_marker(before: str, after: str) -> tuple[bool, str]:
    before_lines = before.splitlines()
    after_lines = after.splitlines()
    old_markers = sum(1 for line in before_lines if _is_specialize_marker(line))
    new_marker_count = sum(1 for line in after_lines if _is_specialize_marker(line))
    if new_marker_count <= old_markers:
        return False, "pure-specialization-marker added no new `# keel: specialize` marker"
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
            return (
                False,
                "pure-specialization-marker must be directly above a top-level def",
            )
        next_line = after_lines[index + 1]
        if not next_line.startswith("def "):
            return (
                False,
                "pure-specialization-marker must be directly above a top-level `def`",
            )
    ast.parse(after)
    ast.parse(before)
    return True, "pure-specialization-marker: marker lines added above top-level functions"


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
        return (
            False,
            "loop-invariant-hoist did not add a hoisted invariant assignment",
        )
    if ast.dump(normalized_after) != ast.dump(normalized_before):
        return (
            False,
            "loop-invariant-hoist is not equivalent to the original loop "
            "(only pure invariant subexpressions may be hoisted)",
        )
    return True, "loop-invariant-hoist: hoisted invariant expression without semantic change"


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


# ---------------------------------------------------------------------------
# Workflow: isolated git worktree -> evidence -> PR / auto merge / audit log


class _AuditLog:
    def __init__(self, out_dir: Path):
        self.path = out_dir / "audit.jsonl"
        if self.path.exists():
            self.path.unlink()
        self.events: list[dict[str, Any]] = []

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        from .record import utc_now_iso

        item = {"ts": utc_now_iso(), "event": event, **fields}
        self.events.append(item)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(item, ensure_ascii=False, sort_keys=True, default=str) + "\n"
            )
        return item


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _git(workspace: Path, *args: str, check: bool = True) -> Any:
    import subprocess

    result = subprocess.run(
        ["git", *args],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return result


def _git_identity() -> list[str]:
    return [
        "-c",
        "user.name=Keel Agent",
        "-c",
        "user.email=keel-agent@localhost",
    ]


def _derive_evaluation(
    workspace: Path,
    baseline_path: Path,
    explicit: Mapping[str, Any] | None,
) -> dict[str, Any]:
    from . import optflow
    from .record import sha256_file

    explicit = dict(explicit or {})
    function = explicit.get("function")
    line = explicit.get("line")
    shapes = explicit.get("shapes")
    arg_spec = explicit.get("arg_spec")
    if function and line is not None and (shapes is not None or arg_spec is not None):
        result: dict[str, Any] = {"function": function, "line": int(line)}
        if shapes is not None:
            result["shapes"] = shapes
        if arg_spec is not None:
            result["arg_spec"] = arg_spec
        return result

    code_hash = sha256_file(baseline_path)
    cache_dir = optflow.cache_dir_for(workspace)
    hardware, platform_info = optflow.environment()
    plans = optflow.load_plans(cache_dir, code_hash, hardware, platform_info)
    for plan in plans:
        if function is not None and plan.get("function") != function:
            continue
        if line is not None and int(plan.get("line", -1)) != int(line):
            continue
        if function is None:
            function = plan.get("function")
        if line is None:
            line = plan.get("line")
        if shapes is None:
            shapes = plan.get("shapes")
        if arg_spec is None and isinstance(plan.get("arg_spec"), list):
            # M6-S9: bytecode plans describe the concrete call signature via
            # `arg_spec` (plain list/tuple/dict/scalar inputs), which the
            # patch evidence child can replay directly without numpy.
            arg_spec = plan["arg_spec"]
        if shapes is None and isinstance(plan.get("arg_spec"), list):
            # Also keep 1-D shapes for compatibility with older tooling.
            derived: list[list[int]] = []
            for spec in plan["arg_spec"]:
                if not isinstance(spec, Mapping):
                    derived = []
                    break
                kind = spec.get("type")
                length = spec.get("len")
                if (
                    kind in ("list", "tuple")
                    and isinstance(length, int)
                    and not isinstance(length, bool)
                    and length >= 0
                ):
                    derived.append([max(1, int(length))])
                else:
                    derived = []
                    break
            if derived:
                shapes = derived
        if function is not None and (shapes is not None or arg_spec is not None):
            break
    if not function or line is None or (shapes is None and arg_spec is None):
        raise ProposalRejected(
            "cannot evaluate patch evidence: missing function/line/inputs; "
            "run `keel run` first to prepare a cached plan or add proposal.evaluation "
            "(bytecode plans carry arg_spec for plain Python inputs)"
        )
    result = {"function": str(function), "line": int(line)}
    if shapes is not None:
        result["shapes"] = shapes
    if arg_spec is not None:
        result["arg_spec"] = arg_spec
    return result


def _check_auto_whitelist(
    normalized: Mapping[str, Any], workspace: Path, entry_rel: str
) -> dict[str, Any]:
    changes = list(normalized.get("changes") or [])
    transform = str(normalized.get("transform"))
    if len(changes) != 1 or changes[0].get("path") != entry_rel:
        return {
            "eligible": False,
            "transform": transform,
            "reason": "auto-merge whitelist only covers a single change to the entry script",
        }
    before_path = workspace / entry_rel
    if not before_path.is_file():
        return {
            "eligible": False,
            "transform": transform,
            "reason": "entry script does not exist in the base workspace",
        }
    before = before_path.read_text(encoding="utf-8")
    after = str(changes[0].get("content"))
    ok, reason = check_whitelist(transform, before, after)
    return {"eligible": bool(ok), "transform": transform, "reason": reason}


def _render_pr_markdown(
    pr: Mapping[str, Any], diagnosis: str, bundle: Mapping[str, Any]
) -> str:
    from . import evidence as _evidence

    lines = [
        f"# {pr.get('title')}",
        "",
        f"- **Status**: `{pr.get('status')}`",
        f"- **Branch**: `{pr.get('branch')}` → `{pr.get('base_branch')}`",
        f"- **Base commit**: `{pr.get('base_commit')}`",
        f"- **Head commit**: `{pr.get('head_commit')}`",
        f"- **Transform**: `{pr.get('transform')}`",
        "- **Whitelist**: "
        + (
            "eligible"
            if (pr.get("whitelist") or {}).get("eligible")
            else f"not eligible ({(pr.get('whitelist') or {}).get('reason')})"
        ),
        "",
        "## Summary",
        "",
        str(pr.get("summary")),
        "",
        "## Files changed",
        "",
    ]
    for path in pr.get("changed_files") or []:
        lines.append(f"- `{path}`")
    evidence_info = pr.get("evidence") or {}
    lines += [
        "",
        "## Evidence",
        "",
        f"- **Bundle**: `{evidence_info.get('bundle_id')}`",
        f"- **Verdict**: `{evidence_info.get('verdict')}`",
        f"- **Artifact**: `{evidence_info.get('path')}`",
        "",
        _evidence.render_markdown(bundle).rstrip(),
        "",
        "## Diagnosis",
        "",
        diagnosis.rstrip(),
        "",
        "## Rollback",
        "",
        f"- **Strategy**: {pr.get('rollback', {}).get('strategy')}",
        f"- **Command**: `{pr.get('rollback', {}).get('command')}`",
        "",
        "## Audit",
        "",
        f"- Audit log: `{pr.get('audit_log')}`",
        "",
    ]
    return "\n".join(lines)


def _default_agent_out() -> Path:
    from .record import default_out_dir

    return default_out_dir() / "agent"


def run_agent(
    script: str | Path,
    *,
    mode: str = "pr",
    proposal: Mapping[str, Any] | str | Path | None = None,
    out: str | Path | None = None,
    tests: str | Path | None = None,
) -> dict[str, Any]:
    """Run the M4 agent workflow for one baseline script.

    Always runs the baseline in the sandbox and produces a readable diagnosis
    and audit log. With a proposal, validates it, applies it only inside an
    isolated git worktree, builds an EvidenceBundle, and either opens a PR
    (local branch + PR artifacts), auto-merges a whitelisted passing change, or
    safely rejects/blocks. The caller's workspace is never left dirty.
    """
    import os
    import secrets
    import shutil
    import tempfile
    import time

    from . import evidence
    from .record import sha256_file, utc_now_iso

    if mode not in ("advisory", "pr", "auto"):
        raise ValueError(f"invalid agent mode {mode!r} (choose advisory, pr or auto)")

    workspace = Path.cwd().resolve()
    script_arg = str(script)
    script_path = Path(script_arg)
    if not script_path.is_absolute():
        script_path = workspace / script_path
    script_path = script_path.resolve()
    if not script_path.is_file():
        raise FileNotFoundError(script_arg)
    try:
        script_rel = script_path.relative_to(workspace).as_posix()
    except ValueError:
        script_rel = script_arg.replace(os.sep, "/")

    out_path = (
        Path(out).expanduser().resolve() if out is not None else _default_agent_out().resolve()
    )
    out_path.mkdir(parents=True, exist_ok=True)
    for stale in (
        "evidence.json",
        "evidence.md",
        "pr.json",
        "pr.md",
        "test-manifest.json",
        "agent.json",
        "diagnosis.md",
    ):
        path = out_path / stale
        if path.exists():
            path.unlink()
    audit = _AuditLog(out_path)
    audit.record("agent_started", mode=mode, script=script_rel, workspace=str(workspace))

    if tests is None:
        tests_path = script_path.parent / "tests"
    else:
        raw_tests = Path(tests)
        tests_path = raw_tests if raw_tests.is_absolute() else workspace / raw_tests
    tests_path = tests_path.resolve()
    try:
        tests_rel = tests_path.relative_to(workspace).as_posix()
    except ValueError:
        tests_rel = None

    # ---- baseline run + initial diagnosis (always, in any mode) ----------
    from .runner import run_script

    run_out = out_path / "run"
    run_out.mkdir(parents=True, exist_ok=True)
    baseline_result = run_script(script_rel, out_dir=run_out)
    record = baseline_result.record
    run_info = {
        "run_id": record.get("run_id"),
        "out": str(run_out),
        "record": str(run_out / "runs.jsonl"),
        "report": str(run_out / "report.md"),
    }
    audit.record(
        "baseline_run",
        run_id=record.get("run_id"),
        status=record.get("status"),
        exit_code=(record.get("exit") or {}).get("code"),
        optimization=(record.get("optimization") or {}).get("status"),
        report=run_info["report"],
    )
    try:
        source_text = script_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        source_text = None

    def base_result(
        *,
        status: str,
        mode_effective: str,
        exit_code: int,
        reasons: list[str],
        summary: str | None = None,
        transform: str | None = None,
        changed_files: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "schema": AGENT_SCHEMA,
            "created_at": utc_now_iso(),
            "status": status,
            "mode": mode,
            "mode_effective": mode_effective,
            "script": script_rel,
            "workspace": str(workspace),
            "out": str(out_path),
            "exit_code": exit_code,
            "reasons": list(reasons),
            "diagnosis_path": str(out_path / "diagnosis.md"),
            "audit_log": str(out_path / "audit.jsonl"),
            "evidence": None,
            "branch": None,
            "base_branch": None,
            "base_commit": None,
            "head_commit": None,
            "merge_commit": None,
            "pr": None,
            "changed_files": changed_files or [],
            "transform": transform,
            "summary": summary,
            "whitelist": None,
            "rollback": None,
            "run": run_info,
        }

    def finish(result: dict[str, Any], diagnosis_text: str) -> dict[str, Any]:
        audit.record(
            "agent_finished",
            status=result.get("status"),
            exit_code=result.get("exit_code"),
            reasons=result.get("reasons", []),
        )
        (out_path / "diagnosis.md").write_text(diagnosis_text, encoding="utf-8")
        result["diagnosis_path"] = str(out_path / "diagnosis.md")
        result["audit_log"] = str(out_path / "audit.jsonl")
        _write_json(out_path / "agent.json", result)
        return result

    if record.get("status") != "ok":
        reason = (
            "baseline run did not finish with status ok "
            f"(status `{record.get('status')}`); no changes applied"
        )
        audit.record("baseline_failed", reason=reason)
        diagnosis_text = diagnose(record, source_text=source_text)
        return finish(
            base_result(
                status="blocked" if proposal is not None else "report_only",
                mode_effective="advisory",
                exit_code=1,
                reasons=[reason],
            ),
            diagnosis_text,
        )

    # ---- no proposal: report-only diagnosis ------------------------------
    if proposal is None:
        diagnosis_text = diagnose(record, source_text=source_text)
        audit.record("report_only", reason="no proposal supplied; nothing applied")
        return finish(
            base_result(
                status="report_only",
                mode_effective="advisory",
                exit_code=0,
                reasons=["no proposal supplied; nothing applied"],
            ),
            diagnosis_text,
        )

    # ---- load + validate proposal (safety gates before any git change) ----
    raw: dict[str, Any] | None = None
    notes: str | None = None
    normalized: dict[str, Any] | None = None
    rejection: str | None = None
    try:
        loaded = load_proposal(proposal) if isinstance(proposal, (str, Path)) else proposal
        if not isinstance(loaded, Mapping):
            raise ProposalRejected("invalid proposal: expected a JSON object")
        raw = dict(loaded)
        raw_diag = raw.get("diagnosis")
        if isinstance(raw_diag, str):
            notes = raw_diag
        normalized = validate_proposal(
            raw, workspace=workspace, tests_dir=tests_path, entry=script_rel
        )
        if not any(c["path"] == script_rel for c in normalized["changes"]):
            raise ProposalRejected(
                f"proposal must change the entry script `{script_rel}` so its "
                "evidence can be evaluated"
            )
    except ProposalRejected as exc:
        rejection = str(exc)

    diagnosis_text = diagnose(record, source_text=source_text, agent_notes=notes)
    if rejection is not None:
        transform = raw.get("transform") if isinstance(raw, Mapping) else None
        audit.record(
            "proposal_rejected",
            reason=rejection,
            mode=mode,
            transform=transform,
        )
        return finish(
            base_result(
                status="rejected",
                mode_effective=mode,
                exit_code=1,
                reasons=[rejection],
                summary=raw.get("summary") if isinstance(raw, Mapping) else None,
                transform=transform if isinstance(transform, str) else None,
            ),
            diagnosis_text,
        )
    assert normalized is not None
    summary = normalized["summary"]
    transform = normalized["transform"]
    changed_files = [change["path"] for change in normalized["changes"]]
    audit.record(
        "proposal_validated",
        summary=summary,
        transform=transform,
        changes=changed_files,
    )

    # ---- advisory: never apply anything ----------------------------------
    if mode == "advisory":
        reason = "advisory mode: proposal not applied (no files changed)"
        audit.record("proposal_not_applied", reason=reason, changes=changed_files)
        return finish(
            base_result(
                status="report_only",
                mode_effective="advisory",
                exit_code=0,
                reasons=[reason],
                summary=summary,
                transform=transform,
                changed_files=changed_files,
            ),
            diagnosis_text,
        )

    # ---- evaluation spec + whitelist check + git preconditions -----------
    try:
        evaluation = _derive_evaluation(
            workspace, script_path, normalized.get("evaluation")
        )
        whitelist = _check_auto_whitelist(normalized, workspace, script_rel)
        inside = _git(workspace, "rev-parse", "--is-inside-work-tree", check=False)
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            raise ProposalRejected(
                "workspace is not a git repository; cannot isolate changes on a branch"
            )
        dirty = _git(
            workspace, "status", "--porcelain", "--untracked-files=no"
        ).stdout.strip()
        if dirty:
            raise ProposalRejected(
                "workspace is not clean (uncommitted tracked changes); "
                "refusing to modify it"
            )
        base_branch = _git(workspace, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if not base_branch or base_branch == "HEAD":
            raise ProposalRejected(
                "workspace is on a detached HEAD; checkout a branch before running agent"
            )
        base_commit = _git(workspace, "rev-parse", "HEAD").stdout.strip()
    except ProposalRejected as exc:
        audit.record("proposal_rejected", reason=str(exc), mode=mode, transform=transform)
        return finish(
            base_result(
                status="rejected",
                mode_effective=mode,
                exit_code=1,
                reasons=[str(exc)],
                summary=summary,
                transform=transform,
                changed_files=changed_files,
            ),
            diagnosis_text,
        )

    audit.record(
        "whitelist_checked",
        transform=transform,
        eligible=whitelist["eligible"],
        reason=whitelist["reason"],
    )
    manifest = {
        "schema": evidence.TEST_MANIFEST_SCHEMA,
        "files": evidence.snapshot_tests(tests_path),
    }
    _write_json(out_path / "test-manifest.json", manifest)

    # ---- isolated worktree: apply, evaluate, commit, merge or reject ------
    token = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(3)}"
    branch = f"keel/agent-{token}"
    temp_root = Path(tempfile.mkdtemp(prefix="keel-agent-wt-"))
    worktree = temp_root / "wt"
    worktree_added = False
    cleaned = False

    def cleanup_worktree(keep_branch: bool) -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        if worktree_added:
            removed = _git(
                workspace, "worktree", "remove", "--force", str(worktree), check=False
            )
            if removed.returncode != 0:
                shutil.rmtree(worktree, ignore_errors=True)
            _git(workspace, "worktree", "prune", check=False)
        shutil.rmtree(temp_root, ignore_errors=True)
        if not keep_branch:
            _git(workspace, "branch", "-D", branch, check=False)

    try:
        _git(
            workspace,
            "worktree",
            "add",
            "-q",
            "-b",
            branch,
            str(worktree),
            base_commit,
        )
        worktree_added = True
        audit.record(
            "branch_created",
            branch=branch,
            base_branch=base_branch,
            base_commit=base_commit,
        )
        for change in normalized["changes"]:
            destination = worktree / change["path"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(change["content"], encoding="utf-8")
        audit.record("changes_applied", branch=branch, files=changed_files)
        candidate_source_text = (worktree / script_rel).read_text(
            encoding="utf-8", errors="replace"
        )

        worktree_tests = (
            worktree / tests_rel if tests_rel is not None else tests_path
        )
        try:
            bundle = evidence.build_evidence(
                script=str(script_path),
                baseline_entry=script_rel,
                candidate_path=str(worktree / script_rel),
                function=evaluation["function"],
                line=evaluation["line"],
                shapes=evaluation.get("shapes"),
                arg_spec=evaluation.get("arg_spec"),
                tests_dir=str(worktree_tests),
                test_manifest=manifest,
                workspace=str(worktree),
            )
        except (ValueError, OSError) as exc:
            reason = f"evidence build failed: {type(exc).__name__}: {exc}"
            audit.record("evidence_error", reason=reason)
            cleanup_worktree(False)
            return finish(
                base_result(
                    status="blocked",
                    mode_effective=mode,
                    exit_code=1,
                    reasons=[reason],
                    summary=summary,
                    transform=transform,
                    changed_files=changed_files,
                ),
                diagnosis_text,
            )

        _write_json(out_path / "evidence.json", bundle)
        (out_path / "evidence.md").write_text(
            evidence.render_markdown(bundle), encoding="utf-8"
        )
        evidence_info: dict[str, Any] = {
            "bundle_id": bundle.get("bundle_id"),
            "verdict": bundle.get("verdict"),
            "path": str(out_path / "evidence.json"),
            "markdown_path": str(out_path / "evidence.md"),
            "reasons": list(bundle.get("reasons") or []),
        }
        audit.record(
            "evidence_built",
            bundle_id=evidence_info["bundle_id"],
            verdict=evidence_info["verdict"],
            reasons=evidence_info["reasons"],
        )
        diagnosis_text = diagnose(
            record,
            bundle=bundle,
            source_text=candidate_source_text,
            agent_notes=notes,
        )

        if bundle.get("verdict") != "pass":
            reasons = list(bundle.get("reasons") or []) or [
                f"evidence verdict `{bundle.get('verdict')}` is not pass"
            ]
            audit.record(
                "proposal_blocked",
                verdict=bundle.get("verdict"),
                reasons=reasons,
                branch=branch,
            )
            cleanup_worktree(False)
            blocked = base_result(
                status="blocked",
                mode_effective=mode,
                exit_code=1,
                reasons=reasons,
                summary=summary,
                transform=transform,
                changed_files=changed_files,
            )
            blocked["evidence"] = evidence_info
            blocked["whitelist"] = whitelist
            blocked["base_branch"] = base_branch
            blocked["base_commit"] = base_commit
            return finish(blocked, diagnosis_text)

        # Commit inside the isolated worktree only.
        _git(worktree, "add", "-A")
        _git(
            worktree,
            *_git_identity(),
            "commit",
            "-q",
            "-m",
            f"keel(agent): {summary}",
        )
        head_commit = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        audit.record("commit_created", branch=branch, commit=head_commit)

        status = "pr_ready"
        mode_effective = "pr"
        reasons: list[str] = []
        merge_commit: str | None = None
        rollback: dict[str, Any] = {
            "strategy": "delete unmerged branch",
            "command": f"git branch -D {branch}",
            "base_commit": base_commit,
            "merge_commit": None,
        }

        if mode == "auto":
            if not whitelist["eligible"]:
                reason = (
                    "auto-merge fallback: whitelist rejected: "
                    f"{whitelist['reason']}"
                )
                reasons.append(reason)
                audit.record("auto_fallback", reason=reason, branch=branch)
                status = "fallback_pr"
                mode_effective = "pr"
            else:
                merge_error: str | None = None
                dirty_now = _git(
                    workspace, "status", "--porcelain", "--untracked-files=no"
                ).stdout.strip()
                branch_now = _git(
                    workspace, "rev-parse", "--abbrev-ref", "HEAD"
                ).stdout.strip()
                head_now = _git(workspace, "rev-parse", "HEAD").stdout.strip()
                if dirty_now:
                    merge_error = "workspace is not clean before auto-merge"
                elif branch_now != base_branch or head_now != base_commit:
                    merge_error = "workspace branch/HEAD changed during agent run"
                else:
                    merge_message = f"keel(agent): merge {branch} ({summary})"
                    merged = _git(
                        workspace,
                        *_git_identity(),
                        "merge",
                        "--no-ff",
                        "--no-edit",
                        "-m",
                        merge_message,
                        branch,
                        check=False,
                    )
                    if merged.returncode != 0:
                        merge_error = (
                            "git merge failed: "
                            f"{(merged.stderr or merged.stdout or '').strip()}"
                        )
                        if (
                            _git(
                                workspace,
                                "rev-parse",
                                "-q",
                                "--verify",
                                "MERGE_HEAD",
                                check=False,
                            ).returncode
                            == 0
                        ):
                            _git(workspace, "merge", "--abort", check=False)
                if merge_error is not None:
                    reason = f"auto-merge fallback: {merge_error}"
                    reasons.append(reason)
                    audit.record("auto_fallback", reason=merge_error, branch=branch)
                    status = "fallback_pr"
                    mode_effective = "pr"
                else:
                    merge_commit = _git(workspace, "rev-parse", "HEAD").stdout.strip()
                    rollback = {
                        "strategy": "git revert (merge commit)",
                        "command": f"git revert -m 1 {merge_commit} --no-edit",
                        "base_commit": base_commit,
                        "merge_commit": merge_commit,
                    }
                    audit.record(
                        "auto_merged",
                        branch=branch,
                        merge_commit=merge_commit,
                        rollback=rollback,
                    )
                    status = "merged"
                    mode_effective = "auto"

        pr_payload: dict[str, Any] = {
            "schema": PR_SCHEMA,
            "title": f"keel(agent): {summary}",
            "status": status,
            "summary": summary,
            "branch": branch,
            "base_branch": base_branch,
            "base_commit": base_commit,
            "head_commit": head_commit,
            "merge_commit": merge_commit,
            "merged": merge_commit is not None,
            "changed_files": changed_files,
            "transform": transform,
            "whitelist": whitelist,
            "diagnosis_path": str(out_path / "diagnosis.md"),
            "evidence": evidence_info,
            "audit_log": str(out_path / "audit.jsonl"),
            "rollback": rollback,
            "reasons": reasons,
        }
        _write_json(out_path / "pr.json", pr_payload)
        (out_path / "pr.md").write_text(
            _render_pr_markdown(pr_payload, diagnosis_text, bundle),
            encoding="utf-8",
        )
        audit.record(
            "pr_created",
            branch=branch,
            pr_json=str(out_path / "pr.json"),
            pr_markdown=str(out_path / "pr.md"),
            bundle_id=evidence_info["bundle_id"],
            verdict=evidence_info["verdict"],
            merged=merge_commit is not None,
        )

        cleanup_worktree(True)  # keep the review branch (even after auto-merge)
        result = base_result(
            status=status,
            mode_effective=mode_effective,
            exit_code=0,
            reasons=reasons,
            summary=summary,
            transform=transform,
            changed_files=changed_files,
        )
        result.update(
            {
                "evidence": evidence_info,
                "branch": branch,
                "base_branch": base_branch,
                "base_commit": base_commit,
                "head_commit": head_commit,
                "merge_commit": merge_commit,
                "pr": {
                    "json": str(out_path / "pr.json"),
                    "markdown": str(out_path / "pr.md"),
                },
                "whitelist": whitelist,
                "rollback": rollback,
            }
        )
        return finish(result, diagnosis_text)
    finally:
        if not cleaned:
            cleanup_worktree(False)


def render_summary(result: Mapping[str, Any]) -> str:
    """One-line terminal summary for `keel agent`."""
    parts = [
        f"keel agent: status={result.get('status')}",
        f"mode={result.get('mode')}",
        f"effective={result.get('mode_effective')}",
    ]
    evidence_info = result.get("evidence")
    if isinstance(evidence_info, Mapping) and evidence_info:
        parts.append(f"verdict={evidence_info.get('verdict')}")
        parts.append(f"bundle={evidence_info.get('bundle_id')}")
    if result.get("branch"):
        parts.append(f"branch={result.get('branch')}")
    if result.get("merge_commit"):
        parts.append(f"merge={result.get('merge_commit')}")
    if result.get("reasons"):
        parts.append("reasons=" + "; ".join(str(r) for r in result["reasons"]))
    parts.append(f"artifacts={result.get('out')}")
    return " | ".join(parts)
