"""M6-S4: runtime integration for the bytecode specialization backend.

Two sides share this module:

- child side (cold baseline run, imported by `runtime_opt.observe`): a bounded
  one-call trace per top-level function (`trace_call` + `describe_args`), stored
  in the profile payload as `bytecode_traces`;
- parent side (`cold_optimization`, called by `optflow.cold_optimization` when
  the numeric path did not produce a kernel): pick the hottest traced hotspot,
  build typed IR from its code object + trace, compile the C kernel, verify it
  by differential tests + benchmark in a sandboxed child, then store a verified
  `bytecode-c` plan in the existing cache.
"""

from __future__ import annotations

import ast
import hashlib
import json
import sys
import shutil
import tempfile
import types
from pathlib import Path
from typing import Any

_SCALAR_KINDS = ("float", "int", "bool")


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# Child side: argument specs and bounded tracing
# ---------------------------------------------------------------------------


def _container_spec(value: list | tuple, tname: str) -> dict[str, Any]:
    spec: dict[str, Any] = {"type": tname, "len": len(value)}
    if not value:
        spec["elem"] = "empty"
        return spec
    # All rows must be exact dicts with scalar field values and consistent
    # field types; this mirrors the trace layout used to build the kernel.
    if all(type(item) is dict for item in value):
        fields: dict[str, str] = {}
        for item in value:
            for key, field_value in item.items():
                if not isinstance(key, str):
                    spec["elem"] = "mixed"
                    return spec
                vtype = type(field_value).__name__
                if vtype not in _SCALAR_KINDS:
                    spec["elem"] = "mixed"
                    return spec
                if key in fields and fields[key] != vtype:
                    spec["elem"] = "mixed"
                    return spec
                fields[key] = vtype
        if fields:
            spec["elem"] = "dict"
            spec["fields"] = {key: fields[key] for key in sorted(fields)}
        else:
            spec["elem"] = "mixed"
        return spec
    if all(type(item) is tuple for item in value):
        lengths = {len(item) for item in value}
        if len(lengths) == 1:
            count = next(iter(lengths))
            if 1 <= count <= 4:
                fields_list: list[str] = []
                ok = True
                for item in value:
                    row_types = [type(field_value).__name__ for field_value in item]
                    if any(vtype not in _SCALAR_KINDS for vtype in row_types):
                        ok = False
                        break
                    if not fields_list:
                        fields_list = row_types
                    elif fields_list != row_types:
                        ok = False
                        break
                if ok and fields_list:
                    spec["elem"] = "tuple"
                    spec["fields"] = fields_list
                    return spec
        spec["elem"] = "mixed"
        return spec
    kinds: set[str] = set()
    for item in value:
        kinds.add(type(item).__name__)
        if len(kinds) > 1:
            break
    elem_kind = next(iter(kinds)) if len(kinds) == 1 else None
    if elem_kind in _SCALAR_KINDS or elem_kind == "str":
        spec["elem"] = elem_kind
    else:
        spec["elem"] = "mixed"
    return spec


def _snapshot_small(value: Any, budget: list[int]) -> tuple[bool, Any]:
    """Copy small JSON-safe values (preserving int dict keys as list pairs)."""
    budget[0] -= 1
    if budget[0] < 0:
        return False, None
    if value is None or isinstance(value, (bool, int, float)):
        return True, value
    if isinstance(value, str):
        if len(value) > 2048 or budget[0] - len(value) < 0:
            return False, None
        budget[0] -= len(value)
        return True, value
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            ok, snap = _snapshot_small(item, budget)
            if not ok:
                return False, None
            out.append(snap)
        return True, out
    if isinstance(value, dict):
        out = []
        for k, v in value.items():
            if not isinstance(k, (str, int, bool)):
                return False, None
            ok1, ks = _snapshot_small(k, budget)
            if not ok1:
                return False, None
            ok2, vs = _snapshot_small(v, budget)
            if not ok2:
                return False, None
            out.append([ks, vs])
        return True, {"__d__": out}
    return False, None


def _make_sample(value: Any) -> Any:
    ok, snap = _snapshot_small(value, [4000])
    return snap if ok else None


def describe_args(args: tuple) -> list[dict[str, Any]]:
    """JSON-safe description of call arguments for verification/benchmark."""
    specs: list[dict[str, Any]] = []
    for value in args:
        tname = type(value).__name__
        if tname in ("list", "tuple"):
            specs.append(_container_spec(value, tname))
        elif tname in _SCALAR_KINDS:
            specs.append({"type": tname, "value": value})
        elif tname == "str":
            specs.append({"type": "str", "len": len(value)})
        elif tname == "dict":
            spec = {"type": "dict", "len": len(value)}
            snap = _make_sample(value)
            if snap is not None:
                spec["items"] = snap
            specs.append(spec)
        else:
            specs.append({"type": tname})
    return specs


def _library_self_spec(instance: Any, code: Any = None) -> dict[str, Any] | None:
    if instance is None:
        return None
    cls = type(instance)
    attrs: dict[str, dict[str, Any]] = {}
    attr_types: dict[str, str] = {}
    attr_values: dict[str, Any] = {}
    names: list[str] = []
    if code is not None:
        import dis
        import types

        pending_codes = [code]
        seen_codes: set[int] = set()
        while pending_codes:
            current = pending_codes.pop()
            if id(current) in seen_codes:
                continue
            seen_codes.add(id(current))
            for ins in dis.get_instructions(current):
                if ins.opname in ("LOAD_ATTR", "LOAD_METHOD") and isinstance(ins.argval, str):
                    names.append(ins.argval)
            for const in current.co_consts:
                if isinstance(const, types.CodeType):
                    pending_codes.append(const)
    else:
        names = ["test_func"]
    for attr in dict.fromkeys(names):
        if not hasattr(instance, attr):
            continue
        try:
            value = getattr(instance, attr)
        except Exception:
            continue
        original = value
        seen: set[int] = set()
        while (
            original is not None
            and id(original) not in seen
            and getattr(original, "__wrapped__", None) is not None
        ):
            seen.add(id(original))
            original = getattr(original, "__wrapped__", None)
        func_obj = getattr(original, "__func__", original)
        code_obj = getattr(func_obj, "__code__", None)
        if code_obj is not None:
            from . import bytecode_trace

            attrs[attr] = {
                "code_sha": bytecode_trace.code_fingerprint(code_obj),
                "name": getattr(original, "__name__", None),
            }
        elif type(value) is dict:
            attr_types[attr] = "dict"
        elif type(value) in (int, float) and isinstance(getattr(instance, "__dict__", None), dict) and attr in instance.__dict__:
            attr_types[attr] = "float" if type(value) is float else "int"
            attr_values[attr] = value
    return {
        "type": "self",
        "class": cls.__name__,
        "module": cls.__module__,
        "attrs": attrs,
        "attr_types": attr_types,
        "attr_values": attr_values,
    }


def trace_call(
    fn,
    name: str,
    line: int,
    args: tuple,
    kwargs: dict[str, Any] | None = None,
    *,
    scope: str = "entry",
):
    """Run `fn(*args, **kwargs)` once under the bounded bytecode tracer.

    Returns `(result, job)` where `job` is a compact JSON-safe record (no raw
    event stream) for the parent optimizer.
    """
    from . import bytecode_trace

    pre_snapshots: list[Any] = []
    for index, value in enumerate(args):
        if index == 0 and scope == "library":
            pre_snapshots.append(None)
            continue
        ok, snap = _snapshot_small(value, [4000])
        pre_snapshots.append(snap if ok else None)
    result, trace = bytecode_trace.trace_call(fn, tuple(args), kwargs or None)
    compact_trace = {
        key: trace.get(key)
        for key in (
            "schema",
            "function",
            "module",
            "file",
            "firstlineno",
            "code_sha",
            "arg_names",
            "arg_types",
            "event_count",
            "loop",
            "locals_types",
            "container_elem_types",
            "container_layouts",
            "global_feedback",
            "unsupported_ops",
            "truncated",
        )
    }
    specs = describe_args(tuple(args))
    job = {
        "function": name,
        "line": int(line),
        "scope": scope,
        "code_sha": trace.get("code_sha"),
        "trace": compact_trace,
        "arg_spec": specs,
    }
    if scope == "library" and args:
        for index in range(1, len(args)):
            if index < len(specs) and isinstance(specs[index], dict):
                snap = pre_snapshots[index] if index < len(pre_snapshots) else None
                if specs[index].get("type") == "str":
                    if isinstance(snap, str):
                        specs[index]["sample"] = snap
                elif specs[index].get("type") == "dict":
                    if isinstance(snap, dict) and "__d__" in snap:
                        specs[index]["items"] = snap
                    else:
                        specs[index].pop("items", None)
        self_spec = _library_self_spec(args[0], getattr(fn, "__code__", None))
        if self_spec is not None:
            job["self_spec"] = self_spec
            if specs:
                specs[0] = self_spec
    return result, job


# ---------------------------------------------------------------------------
# Parent side: cache key, code-object lookup, IR signature
# ---------------------------------------------------------------------------


def make_plan_key(
    *,
    code_hash: str,
    function: str,
    line: int,
    trace_signature: str,
    hardware: str,
    platform: dict[str, Any],
) -> str:
    """Deterministic 32-hex cache key for a verified bytecode plan."""
    from . import cache

    payload = {
        "schema": cache.BYTECODE_SCHEMA,
        "backend": cache.BYTECODE_BACKEND,
        "code_hash": code_hash,
        "function": function,
        "line": int(line),
        "trace_signature": trace_signature,
        "hardware": hardware,
        "platform": platform,
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()[:32]


def _ir_signature(ir: dict[str, Any]) -> str:
    payload = {
        "schema": ir.get("schema"),
        "special": ir.get("special"),
        "pipeline": ir.get("pipeline"),
        "arg_names": ir.get("arg_names"),
        "arg_types": ir.get("arg_types"),
        "container_elem": ir.get("container_elem"),
        "container_layouts": ir.get("container_layouts"),
        "vars": ir.get("vars"),
        "entry": ir.get("entry"),
        "blocks": ir.get("blocks"),
        "inlined_helpers": ir.get("inlined_helpers") or [],
        "global_guards": ir.get("global_guards") or [],
        "library_method": ir.get("library_method"),
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()[:16]


def _module_helpers(entry_abs: Path) -> dict[str, types.CodeType]:
    """Compile entry source (no execution) and return top-level function codes."""
    source = entry_abs.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(entry_abs))
    module_code = compile(tree, str(entry_abs), "exec")
    return {
        const.co_name: const
        for const in module_code.co_consts
        if isinstance(const, types.CodeType)
    }


def _function_code(entry_abs: Path, function: str, line: int):
    """Compile the entry source (no execution) and return the function code."""
    source = entry_abs.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(entry_abs))
    module_code = compile(tree, str(entry_abs), "exec")

    for const in module_code.co_consts:
        if (
            isinstance(const, types.CodeType)
            and const.co_name == function
            and (line is None or const.co_firstlineno == int(line))
        ):
            return const
    stack = [c for c in module_code.co_consts if isinstance(c, types.CodeType)]
    while stack:
        code = stack.pop()
        if code.co_name == function and (line is None or code.co_firstlineno == int(line)):
            return code
        stack.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
    raise LookupError(
        f"function `{function}` at line {line} not found in {entry_abs.name}"
    )


def _opt(
    function: Any,
    line: Any,
    *,
    status: str,
    reason: str | None,
    pattern: dict[str, Any] | None = None,
    cache_info: dict[str, Any] | None = None,
    benchmark: dict[str, Any] | None = None,
    verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from . import cache

    return {
        "status": status,
        "function": function,
        "line": line,
        "backend": cache.BYTECODE_BACKEND,
        "reason": reason,
        "pattern": pattern or {"kind": "bytecode"},
        "cache": cache_info or {"hit": False, "key": None, "path": None},
        "benchmark": benchmark,
        "verification": verification,
        "runtime": None,
    }


def _resolve(path_text: Any, workspace: Path) -> Path | None:
    if not isinstance(path_text, str) or not path_text:
        return None
    path = Path(path_text)
    if not path.is_absolute():
        path = workspace / path
    try:
        return path.resolve()
    except OSError:
        return path


def _select_job(
    record: dict[str, Any],
    bytecode_traces: list[dict[str, Any]],
    entry_abs: Path,
) -> dict[str, Any] | None:
    jobs = [
        job
        for job in bytecode_traces
        if isinstance(job, dict)
        and isinstance(job.get("function"), str)
        and isinstance(job.get("trace"), dict)
    ]
    if not jobs:
        return None
    workspace = Path(record.get("workspace") or ".")
    entry_resolved = _resolve(str(entry_abs), workspace)
    profile = record.get("profile") if isinstance(record.get("profile"), dict) else {}
    top = profile.get("top") if isinstance(profile.get("top"), list) else []
    first_match: dict[str, Any] | None = None
    for row in top:
        if not isinstance(row, dict):
            continue
        row_file = _resolve(row.get("file"), workspace)
        if row_file is None:
            continue
        row_line = row.get("line")
        if isinstance(row_line, bool) or not isinstance(row_line, int):
            continue
        is_entry_row = row_file == entry_resolved
        for job in jobs:
            trace = job["trace"]
            job_file = _resolve(trace.get("file"), workspace)
            is_library = job.get("scope") == "library"
            if is_library:
                if job_file is None or job_file != row_file:
                    continue
                self_spec = job.get("self_spec")
                if not isinstance(self_spec, dict) or not (
                    self_spec.get("attrs") or self_spec.get("attr_types")
                ):
                    continue
            elif not is_entry_row:
                continue
            lines = {int(job.get("line", -1)), int(trace.get("firstlineno", -2))}
            if job["function"] == row.get("func") and row_line in lines:
                if not trace.get("unsupported_ops"):
                    loop = trace.get("loop")
                    if not trace.get("truncated") or (
                        isinstance(loop, dict) and int(loop.get("iterations") or 0) >= 1
                    ):
                        return job
                if first_match is None:
                    first_match = job
    if first_match is not None:
        return first_match
    # Profile top-N can omit a fast but repeatedly-called library helper
    # (e.g. jieba.Tokenizer.calc sits just below the top five). After the
    # profiled candidates, still allow complete, opcode-clean library jobs so
    # multi-plan builds can compile every hot helper that was traced.
    for job in jobs:
        trace = job.get("trace") or {}
        if job.get("scope") != "library" or trace.get("unsupported_ops"):
            continue
        if trace.get("truncated"):
            loop = trace.get("loop")
            if not (isinstance(loop, dict) and int(loop.get("iterations") or 0) >= 1):
                continue
        self_spec = job.get("self_spec")
        if not isinstance(self_spec, dict) or not (
            self_spec.get("attrs") or self_spec.get("attr_types")
        ):
            continue
        return job
    # Shared-runner wall-clock noise can push the only user function out of
    # cProfile top-N. A single truncated trace from the entry script still
    # carries an exact reason; surface it instead of masking it as no_hotspot.
    truncated_entry_jobs = [
        job
        for job in jobs
        if job["trace"].get("truncated")
        and _resolve(job["trace"].get("file"), workspace) == entry_resolved
    ]
    if len(truncated_entry_jobs) == 1:
        return truncated_entry_jobs[0]
    return None


def _arg_spec_issue(arg_spec: list[dict[str, Any]]) -> str | None:
    for index, spec in enumerate(arg_spec):
        if not isinstance(spec, dict):
            return f"arg{index}: malformed argument spec"
        kind = spec.get("type")
        if kind == "self":
            if index != 0:
                return f"arg{index}: self is only allowed as arg0"
            cls = spec.get("class")
            module = spec.get("module")
            attrs = spec.get("attrs")
            attr_types = spec.get("attr_types")
            if not isinstance(cls, str) or not cls or not isinstance(module, str) or not module:
                return f"arg{index}: malformed self spec"
            if attrs is None:
                attrs = {}
            if attr_types is None:
                attr_types = {}
            if not isinstance(attrs, dict) or not isinstance(attr_types, dict):
                return f"arg{index}: malformed self spec"
            if not attrs and not attr_types:
                return f"arg{index}: self spec missing attrs"
            for attr_name, attr_spec in attrs.items():
                if (
                    not isinstance(attr_name, str)
                    or not isinstance(attr_spec, dict)
                    or not isinstance(attr_spec.get("code_sha"), str)
                ):
                    return f"arg{index}: malformed self.{attr_name} spec"
            for attr_name, attr_type in attr_types.items():
                if not isinstance(attr_name, str) or attr_type not in ("dict", "int", "float"):
                    return f"arg{index}: malformed self.{attr_name} type spec"
            continue
        if kind == "dict":
            if isinstance(spec.get("items"), (list, dict)):
                continue
            return f"arg{index}: dict argument missing observed sample snapshot"
        if kind in ("list", "tuple"):
            elem = spec.get("elem")
            if elem in _SCALAR_KINDS or elem == "str":
                continue
            if elem == "dict":
                fields = spec.get("fields")
                if not isinstance(fields, dict) or not fields:
                    return f"arg{index}: {kind}[dict] missing fields"
                if any(
                    not isinstance(name, str) or ftype not in _SCALAR_KINDS
                    for name, ftype in fields.items()
                ):
                    return f"arg{index}: {kind}[dict] unstable/unsupported fields"
                continue
            if elem == "tuple":
                fields = spec.get("fields")
                if (
                    not isinstance(fields, list)
                    or not (1 <= len(fields) <= 4)
                    or any(ftype not in _SCALAR_KINDS for ftype in fields)
                ):
                    return f"arg{index}: {kind}[tuple] unstable/unsupported fields"
                continue
            return f"arg{index}: {kind}[{elem}]"
        elif kind == "str":
            continue
        elif kind not in _SCALAR_KINDS:
            return f"arg{index}: {kind}"
    return None


def cold_optimization(
    record: dict[str, Any],
    bytecode_traces: list[dict[str, Any]] | None,
    cache_dir: Path,
    hardware: str,
    platform_info: dict[str, str],
    entry_abs: Path,
) -> dict[str, Any]:
    """Try traced candidate functions in profile order until one compiles.

    A truncated top trace (e.g. jieba's gen_pfdict) can carry no unsupported
    ops yet still fail IR construction; helpers lower in the profile may be
    complete but cold. Retrying candidates keeps the hottest compilable
    function from being masked by an earlier failed candidate.
    """
    if not isinstance(bytecode_traces, list) or not bytecode_traces:
        return {"attempted": False}
    remaining = list(bytecode_traces)
    best_failure: dict[str, Any] | None = None
    prepared: list[dict[str, Any]] = []
    while remaining:
        job = _select_job(record, remaining, entry_abs)
        if job is None:
            break
        result = _cold_optimization_job(
            record, job, cache_dir, hardware, platform_info, entry_abs
        )
        opt = result.get("optimization") if isinstance(result, dict) else None
        if (
            isinstance(result, dict)
            and result.get("attempted")
            and isinstance(opt, dict)
            and opt.get("status") == "prepared"
        ):
            prepared.append(result)
        elif best_failure is None and isinstance(result, dict) and result.get("attempted"):
            best_failure = result
        remaining = [item for item in remaining if item is not job and item != job]
    if prepared:
        primary = prepared[0]
        if len(prepared) > 1:
            primary["additional_optimizations"] = [
                item["optimization"] for item in prepared[1:]
            ]
        return primary
    if best_failure is not None:
        return best_failure
    return {"attempted": False}


def _cold_optimization_job(
    record: dict[str, Any],
    job: dict[str, Any],
    cache_dir: Path,
    hardware: str,
    platform_info: dict[str, str],
    entry_abs: Path,
) -> dict[str, Any]:
    from . import bytecode_codegen, bytecode_ir, bytecode_passes, cache

    function = str(job["function"])
    line = int(job["line"])
    trace = job["trace"]
    arg_spec = job.get("arg_spec") if isinstance(job.get("arg_spec"), list) else []

    if trace.get("truncated"):
        # A truncated trace is still usable when at least one complete loop
        # iteration was observed: every statement in the loop body then has
        # type feedback. Only reject when no complete loop was captured.
        loop = trace.get("loop")
        complete_loop = (
            isinstance(loop, dict) and int(loop.get("iterations") or 0) >= 1
        )
        if not complete_loop:
            return {
                "attempted": True,
                "optimization": _opt(
                    function,
                    line,
                    status="not_supported",
                    reason=(
                        "trace truncated (event budget 20000 exhausted) before a "
                        "complete loop was observed; cannot specialize safely; "
                        "stays interpreted"
                    ),
                ),
            }

    # The bytecode backend only specializes list/tuple/scalar arguments. Reject
    # top-level ndarray/other unsupported argument types before IR construction
    # so inputs handled by the numeric ndarray backend (e.g. numpy zip dot
    # products with an int accumulator) keep their numeric advice. Nested
    # list/tuple element issues are still reported by IR construction (e.g.
    # "unstable type" for a mixed list).
    scope = job.get("scope") if isinstance(job.get("scope"), str) else "entry"
    for index, spec in enumerate(arg_spec):
        kind = spec.get("type") if isinstance(spec, dict) else None
        if kind == "self" and index == 0 and scope == "library":
            continue
        if not (scope == "library" and kind == "dict") and kind not in ("list", "tuple", "str") and kind not in _SCALAR_KINDS:
            return {
                "attempted": True,
                "optimization": _opt(
                    function,
                    line,
                    status="not_supported",
                    reason=(
                        f"inputs are not eligible for bytecode kernel "
                        f"(arg{index}: {kind}); stays interpreted"
                    ),
                    pattern={"kind": "bytecode", "arg_spec": arg_spec},
                ),
            }

    workspace = Path(record.get("workspace") or ".")
    library_file: Path | None = None
    library_method = job.get("self_spec") if scope == "library" else None
    if scope == "library":
        if not isinstance(library_method, dict) or library_method.get("type") != "self":
            return {
                "attempted": True,
                "optimization": _opt(
                    function,
                    line,
                    status="not_supported",
                    reason="library method job is missing self specialization metadata; stays interpreted",
                ),
            }
        if not arg_spec or not isinstance(arg_spec[0], dict) or arg_spec[0].get("type") != "self":
            return {
                "attempted": True,
                "optimization": _opt(
                    function,
                    line,
                    status="not_supported",
                    reason="library method arg_spec must start with self metadata; stays interpreted",
                    pattern={"kind": "bytecode", "scope": "library", "arg_spec": arg_spec},
                ),
            }
        library_file = _resolve(trace.get("file"), workspace)
        if library_file is None or not library_file.is_file():
            return {
                "attempted": True,
                "optimization": _opt(
                    function,
                    line,
                    status="not_supported",
                    reason=f"library source file not found ({trace.get('file')!r}); stays interpreted",
                    pattern={"kind": "bytecode", "scope": "library", "arg_spec": arg_spec},
                ),
            }
    try:
        if scope == "library":
            assert library_file is not None
            code = _function_code(library_file, function, line)
            module_globals = None
            mod_name = trace.get("module")
            if isinstance(mod_name, str) and mod_name:
                import importlib
                try:
                    module_globals = vars(importlib.import_module(mod_name))
                except Exception:
                    module_globals = None
                if module_globals is None:
                    # App scripts may add a local site-packages directory at
                    # runtime; mirror that search root while resolving globals.
                    try:
                        lib_path = Path(library_file).resolve()
                        search_root = (
                            lib_path.parent.parent
                            if lib_path.name == "__init__.py"
                            else lib_path.parent
                        )
                        inserted = False
                        if str(search_root) not in sys.path:
                            sys.path.insert(0, str(search_root))
                            inserted = True
                        try:
                            module_globals = vars(importlib.import_module(mod_name))
                        finally:
                            if inserted:
                                try:
                                    sys.path.remove(str(search_root))
                                except ValueError:
                                    pass
                    except Exception:
                        module_globals = None
            ir = bytecode_ir.build_ir(code, trace, library_method=library_method, module_globals=module_globals)
        else:
            pipeline_ir = bytecode_ir.build_pipeline_ir(entry_abs, function, line)
            if pipeline_ir is not None:
                ir = pipeline_ir
            else:
                code = _function_code(entry_abs, function, line)
                helpers = _module_helpers(entry_abs)
                ir = bytecode_ir.build_ir(code, trace, helpers=helpers)
        ir = bytecode_passes.optimize_ir(ir)
    except bytecode_ir.NotCompilable as exc:
        return {
            "attempted": True,
            "optimization": _opt(
                function,
                line,
                status="not_supported",
                reason=f"bytecode not compilable: {exc}; stays interpreted",
            ),
        }
    except Exception as exc:
        return {
            "attempted": True,
            "optimization": _opt(
                function,
                line,
                status="not_supported",
                reason=(
                    f"bytecode front-end failed: {type(exc).__name__}: {exc}; "
                    "stays interpreted"
                ),
            ),
        }

    signature = _ir_signature(ir)
    inlined_helpers = ir.get("inlined_helpers") or []
    pattern = {
        "kind": "bytecode",
        "trace_signature": signature,
        "arg_spec": arg_spec,
    }
    if inlined_helpers:
        pattern["inlined_helpers"] = [h["name"] for h in inlined_helpers]
    if scope == "library":
        pattern.update(
            {
                "scope": "library",
                "library_file": str(library_file),
                "library_module": trace.get("module"),
                "library_target": str(library_file),
                "method_code_sha": trace.get("code_sha"),
                "self_spec": library_method,
                "global_guards": ir.get("global_guards") or [],
            }
        )

    issue = _arg_spec_issue(arg_spec)
    if issue is not None:
        return {
            "attempted": True,
            "optimization": _opt(
                function,
                line,
                status="not_supported",
                reason=(
                    f"inputs are not eligible for bytecode kernel ({issue}); "
                    "stays interpreted"
                ),
                pattern=pattern,
            ),
        }
    if len(arg_spec) != len(ir.get("arg_names") or []):
        return {
            "attempted": True,
            "optimization": _opt(
                function,
                line,
                status="not_supported",
                reason="observed argument count does not match the function signature; stays interpreted",
                pattern=pattern,
            ),
        }

    build_dir = Path(tempfile.mkdtemp(prefix="keel-bc-opt-"))
    try:
        try:
            kernel_path = bytecode_codegen.compile_ir(ir, build_dir, vectorize=True)
            source_c = (build_dir / "bytecode_kernel.c").read_text(encoding="utf-8")
        except bytecode_codegen.BCCompileError as exc:
            return {
                "attempted": True,
                "optimization": _opt(
                    function,
                    line,
                    status="not_supported",
                    reason=f"native compilation unavailable ({exc}); stays interpreted",
                    pattern=pattern,
                ),
            }

        key = make_plan_key(
            code_hash=record["code_hash"],
            function=function,
            line=line,
            trace_signature=signature,
            hardware=hardware,
            platform=platform_info,
        )
        pending_meta = {
            "schema": cache.BYTECODE_SCHEMA,
            "backend": cache.BYTECODE_BACKEND,
            "status": "pending",
            "key": key,
            "code_hash": record["code_hash"],
            "function": function,
            "line": line,
            "pattern": pattern,
            "trace_signature": signature,
            "arg_spec": arg_spec,
            "inlined_helpers": inlined_helpers,
            "scope": scope,
            "library_file": str(library_file) if library_file is not None else None,
            "library_module": trace.get("module") if scope == "library" else None,
            "library_target": str(library_file) if library_file is not None else None,
            "method_code_sha": trace.get("code_sha") if scope == "library" else None,
            "self_spec": library_method,
            "global_guards": ir.get("global_guards") or [],
            "hardware": hardware,
            "platform": platform_info,
            "created_at": _utc_now(),
            # M6-S9: keep the compact trace + optimized IR in cache metadata so
            # warm builds can still pack trace/IR data into the AI prompt.
            "ai_context": {
                "trace": trace,
                "ir": ir,
                "arg_spec": arg_spec,
            },
        }
        entry = cache.store_entry(
            cache_dir,
            key=key,
            kernel_path=kernel_path,
            source_code=source_c,
            meta=pending_meta,
        )
        try:
            verify_config = {
                "script": str(entry_abs),
                "function": function,
                "line": line,
                "kernel_path": str(entry / kernel_path.name),
                "arg_spec": arg_spec,
                "threshold": _threshold(),
                "reps": _reps(),
                "seed": _seed(),
                "scope": scope,
                "workspace": str(record.get("workspace") or ""),
                "library_file": str(library_file) if library_file is not None else None,
                "library_module": trace.get("module") if scope == "library" else None,
                "self_spec": library_method,
                "global_guards": ir.get("global_guards") or [],
                "method_code_sha": trace.get("code_sha") if scope == "library" else None,
            }
            from . import _bc_verify

            try:
                verified = _bc_verify.run_verification(verify_config)
            except Exception as exc:
                verified = {
                    "accepted": False,
                    "kind": "verifier_error",
                    "outputs_equal": False,
                    "cases": 0,
                    "reason": f"verifier failed: {type(exc).__name__}: {exc}",
                    "benchmark": None,
                }

            verification = {
                "cases": int(verified.get("cases") or 0),
                "outputs_equal": bool(verified.get("outputs_equal")),
                "kind": verified.get("kind"),
                "reason": verified.get("reason"),
            }
            benchmark = verified.get("benchmark")
            if (
                verified.get("accepted")
                and isinstance(benchmark, dict)
                and benchmark.get("accepted")
            ):
                cache.update_meta(
                    entry,
                    {
                        "status": "verified",
                        "benchmark": benchmark,
                        "verification": verification,
                    },
                )
                return {
                    "attempted": True,
                    "optimization": _opt(
                        function,
                        line,
                        status="prepared",
                        reason=None,
                        pattern=pattern,
                        cache_info={"hit": False, "key": key, "path": str(entry)},
                        benchmark=benchmark,
                        verification=verification,
                    ),
                }

            shutil.rmtree(entry, ignore_errors=True)
            if verified.get("kind") == "below_threshold" and verification["outputs_equal"]:
                reason = (
                    verified.get("reason")
                    or "speedup below threshold; kernel discarded"
                )
            else:
                reason = verified.get("reason") or (
                    f"verification failed ({verified.get('kind')}); kernel discarded"
                )
                if "discard" not in reason.lower():
                    reason = f"{reason}; kernel discarded"
            return {
                "attempted": True,
                "optimization": _opt(
                    function,
                    line,
                    status="discarded",
                    reason=reason,
                    pattern=pattern,
                    benchmark=benchmark if isinstance(benchmark, dict) else None,
                    verification=verification,
                ),
            }
        except BaseException:
            shutil.rmtree(entry, ignore_errors=True)
            raise
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)


def _threshold() -> float:
    from . import optflow

    return optflow.DEFAULT_THRESHOLD


def _reps() -> int:
    from . import optflow

    return optflow.DEFAULT_REPS


def _seed() -> int:
    from . import optflow

    return optflow.DEFAULT_SEED


def _utc_now() -> str:
    from . import record

    return record.utc_now_iso()
