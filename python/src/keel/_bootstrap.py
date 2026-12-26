"""Child-side bootstrap: run a plain Python script under cProfile and write results.

This module runs inside the sandboxed child interpreter. It never calls an LLM
and never modifies user code on disk. It writes a JSON profile/exception file
so the parent runtime can build a RunRecord even when the script exits nonzero.

M2 adds two in-memory AST hooks (the user's source file is never rewritten):
- cold/baseline run: wrap recognized numeric-reduction functions with a
  first-call signature observer so the optimizer can see actual inputs;
- warm cached run: wrap the cached-kernel target with the guarded dispatcher.
"""

from __future__ import annotations

import time

_T_MODULE0 = time.monotonic()

import json
import os
import sys

_BOOTSTRAP_FILE = os.path.abspath(__file__)
_KEEL_PKG_DIR = os.path.dirname(_BOOTSTRAP_FILE)


def _hotspots(profiler, top_n: int) -> tuple[float, list[dict]]:
    import pstats

    stats = pstats.Stats(profiler)
    rows: list[dict] = []
    for (filename, lineno, func), (cc, nc, tt, ct, _callers) in stats.stats.items():
        # Never report the profiler bootstrap or Keel's own runtime wrappers as
        # user hotspots.
        if filename and not filename.startswith("<"):
            absolute = os.path.abspath(filename)
            if absolute == _BOOTSTRAP_FILE or absolute.startswith(_KEEL_PKG_DIR + os.sep):
                continue
        if tt <= 0:
            continue
        rows.append(
            {
                "func": func,
                "file": filename,
                "line": int(lineno),
                "calls": int(nc),
                "self_ms": round(tt * 1000.0, 3),
                "cum_ms": round(ct * 1000.0, 3),
                "_self_s": tt,
            }
        )
    total_self_s = sum(row["_self_s"] for row in rows)
    for row in rows:
        row["share"] = (
            round(row["_self_s"] / total_self_s, 4) if total_self_s > 0 else 0.0
        )
        del row["_self_s"]
    rows.sort(key=lambda row: (-row["self_ms"], row["func"], row["file"]))
    return round(total_self_s * 1000.0, 3), rows[:top_n]


def _write_profile(path: str | None, payload: dict) -> None:
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
    except OSError:
        # Profiling output is best-effort; never turn it into a script failure.
        pass


def _inject_observe(tree, source: str, script: str):
    """Wrap every entry-script top-level `def` with `observe`.

    `observe` records the first-call input signature (used by the numeric
    optimizer) and, on cold runs (`KEEL_BC_TRACE=1`), one bounded bytecode trace
    (used by the bytecode JIT).
    """
    import ast

    new_body = []
    changed = False
    for statement in tree.body:
        new_body.append(statement)
        if isinstance(statement, ast.FunctionDef):
            call = (
                f'{statement.name} = __import__("keel.runtime_opt", fromlist=["_"])'
                f".observe({statement.name}, {statement.name!r}, {statement.lineno})"
            )
            injected = ast.parse(call).body[0]
            ast.increment_lineno(injected, statement.end_lineno - 1)
            new_body.append(injected)
            changed = True
    tree.body = new_body
    return tree, changed


def _inject_instrument(tree, config: dict):
    """Wrap cached-kernel targets with the guarded runtime dispatcher."""
    import ast

    targets: set[tuple[str, int]] = set()
    raw_plans = config.get("plans") if isinstance(config, dict) else None
    if isinstance(raw_plans, list):
        for plan in raw_plans:
            if (
                isinstance(plan, dict)
                and isinstance(plan.get("function"), str)
                and isinstance(plan.get("line"), int)
                and not isinstance(plan.get("line"), bool)
            ):
                targets.add((plan["function"], int(plan["line"])))
    if not targets:
        return tree, False

    new_body = []
    changed = False
    for statement in tree.body:
        new_body.append(statement)
        if (
            isinstance(statement, ast.FunctionDef)
            and (statement.name, statement.lineno) in targets
        ):
            call = (
                f'{statement.name} = __import__("keel.runtime_opt", fromlist=["_"])'
                f".instrument({statement.name}, {statement.name!r}, {statement.lineno})"
            )
            injected = ast.parse(call).body[0]
            ast.increment_lineno(injected, statement.end_lineno - 1)
            new_body.append(injected)
            changed = True
    tree.body = new_body
    return tree, changed


def _inject_lib_observe(tree, targets: list[str]):
    """Install the opt-in read-only library observer before user imports run."""
    import ast

    if not targets:
        return tree, False
    call = (
        '__import__("keel._lib_observe", fromlist=["install"])'
        f".install({list(targets)!r})"
    )
    injected = ast.parse(call).body[0]
    doc_end = 0
    doc_line = 1
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        doc_end = 1
        doc_line = int(getattr(tree.body[0], "end_lineno", 1) or 1)
    ast.increment_lineno(injected, doc_line - 1)
    tree.body.insert(doc_end, injected)
    return tree, True


def _exec_tree(script: str, tree) -> None:
    code = compile(tree, script, "exec")
    module_globals = {
        "__name__": "__main__",
        "__file__": script,
        "__cached__": None,
        "__loader__": None,
        "__package__": None,
        "__spec__": None,
        "__builtins__": __builtins__,
    }
    exec(code, module_globals)


def main(argv: list[str] | None = None) -> int:
    t_main = time.monotonic()
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("keel bootstrap: missing script path", file=sys.stderr)
        return 2
    script = args[0]
    profile_out = os.environ.get("KEEL_PROFILE_OUT")
    try:
        top_n = max(1, int(os.environ.get("KEEL_TOP_N", "5")))
    except ValueError:
        top_n = 5

    script_dir = os.path.dirname(os.path.abspath(script))
    if script_dir:
        sys.path.insert(0, script_dir)
    sys.argv = [script, *args[1:]]

    config_path = os.environ.get("KEEL_OPT_CONFIG")
    warm_mode = bool(config_path)
    observe_targets: list[str] = []
    raw_observe = os.environ.get("KEEL_OBSERVE_LIBS")
    if raw_observe:
        try:
            parsed_observe = json.loads(raw_observe)
            if isinstance(parsed_observe, list):
                observe_targets = [
                    str(item) for item in parsed_observe if isinstance(item, str) and item.strip()
                ]
        except (TypeError, ValueError):
            observe_targets = []
    tree = None
    changed = False
    try:
        import ast

        with open(script, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source, filename=script)
        if warm_mode:
            config: dict = {}
            try:
                with open(config_path, "r", encoding="utf-8") as handle:
                    loaded = json.load(handle)
                if isinstance(loaded, dict):
                    config = loaded
            except (OSError, json.JSONDecodeError):
                config = {}
            tree, changed = _inject_instrument(tree, config)
        else:
            tree, changed = _inject_observe(tree, source, script)
        if observe_targets:
            tree, lib_changed = _inject_lib_observe(tree, observe_targets)
            changed = changed or lib_changed
    except Exception:
        tree = None
        changed = False

    t_prepare_end = time.monotonic()
    skip_profile = os.environ.get("KEEL_PROFILE_SKIP") == "1"
    if skip_profile:
        profiler = None
    else:
        import cProfile

        profiler = cProfile.Profile()
    exit_code = 0
    exception = None

    script_started = time.monotonic()
    if profiler is not None:
        profiler.enable()
    try:
        if changed and tree is not None:
            _exec_tree(script, tree)
        else:
            import runpy

            runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        if code is None:
            exit_code = 0
        elif isinstance(code, int):
            exit_code = code
        else:
            print(code, file=sys.stderr)
            exit_code = 1
    except BaseException as exc:  # noqa: BLE001 - bootstrap must report every failure
        import traceback

        exit_code = 1
        trace = traceback.format_exc()
        print(trace, file=sys.stderr, end="" if trace.endswith("\n") else "\n")
        exception = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": trace,
        }
    finally:
        if profiler is not None:
            profiler.disable()
    t_script_end = time.monotonic()

    if profiler is None:
        profile_payload = {
            "available": False,
            "skipped": True,
            "total_ms": 0.0,
            "top": [],
        }
    else:
        total_ms, top = _hotspots(profiler, top_n)
        profile_payload = {
            "available": True,
            "skipped": False,
            "total_ms": total_ms,
            "top": top,
        }
    payload = {
        "script": script,
        "exit_code": exit_code,
        "exception": exception,
        "profile": profile_payload,
        "timings": {
            "started_at": _T_MODULE0,
            "module_import_ms": round((t_main - _T_MODULE0) * 1000.0, 3),
            "prepare_ms": round((t_prepare_end - t_main) * 1000.0, 3),
            "script_ms": round((t_script_end - script_started) * 1000.0, 3),
            "profile_skipped": skip_profile,
        },
    }
    if observe_targets:
        lib_observe = sys.modules.get("keel._lib_observe")
        if lib_observe is not None:
            try:
                payload["library_observation"] = lib_observe.get_state()
            except Exception:
                pass
        if "library_observation" not in payload:
            payload["library_observation"] = {
                "enabled": True,
                "installed": False,
                "targets": list(observe_targets),
                "wrapped": [],
                "errors": ["library observer hook was not installed"],
            }
    runtime_module = sys.modules.get("keel.runtime_opt")
    if runtime_module is not None:
        try:
            stats = runtime_module.get_runtime_stats()
            if stats is not None:
                payload["optimization_runtime"] = stats
            observation = runtime_module.get_observation()
            if observation:
                payload["observation"] = observation
            traces_fn = getattr(runtime_module, "get_bytecode_traces", None)
            if callable(traces_fn):
                traces = traces_fn()
                if traces:
                    payload["bytecode_traces"] = traces
        except Exception:
            pass
    _write_profile(profile_out, payload)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
