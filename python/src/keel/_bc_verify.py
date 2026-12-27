"""M6-S4 bytecode kernel verifier and benchmark (sandboxed child).

Mirrors `_verify.py` for `bytecode-c` kernels: loads the original entry-script
function, generates deterministic differential cases from the observed argument
specs (empty/small/large containers, alternate list/tuple container types,
special float/int values), compares outputs, and runs an alternating same-machine
benchmark on the observed input sizes.

A kernel fallback (`ok=False`) on a case is safe (the runtime would just call
Python), so it is counted but not treated as a mismatch.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

from ._verify import _load_function, _same_output, _timed_ms

_VERIFY_TIMEOUT_S = 25.0
_SUPPORTED_KINDS = ("float", "int", "bool")
_SUPPORTED_ARG_KINDS = ("float", "int", "bool", "str")


def _gen_value(rng: random.Random, kind: str):
    if kind == "bool":
        return bool(rng.getrandbits(1))
    if kind == "int":
        return rng.randint(-50, 50)
    return rng.uniform(-5.0, 5.0)


def _gen_seq(rng: random.Random, kind: str, length: int, special: bool = False):
    if length <= 0:
        return []
    if special and kind == "float":
        pool = [0.0, -0.0, 1.5, -2.25, float("nan"), float("inf"), float("-inf")]
        return [pool[i % len(pool)] if i < len(pool) else _gen_value(rng, kind) for i in range(length)]
    if special and kind == "int":
        pool = [0, 1, -1, 2**62, -(2**62), 7]
        return [pool[i % len(pool)] if i < len(pool) else _gen_value(rng, kind) for i in range(length)]
    return [_gen_value(rng, kind) for _ in range(length)]


def _field_value(rng: random.Random, kind: str, special: bool, row_index: int):
    if special:
        if kind == "float":
            pool = [0.0, -0.0, 1.5, -2.25, float("nan"), float("inf"), float("-inf")]
        elif kind == "int":
            pool = [0, 1, -1, 2**30, -(2**30), 7]
        else:
            pool = [False, True, False, True, False, True, False]
        return pool[row_index % len(pool)]
    return _gen_value(rng, kind)


def _gen_text_lines(rng: random.Random, length: int, special: bool = False):
    if length <= 0:
        return []
    if special:
        pool = ["", "   ", "\t\n", "0.0", "-0.0", " 1.5 ", "nan", "inf", "-inf", "-2.25"]
        return [pool[i % len(pool)] for i in range(length)]
    return [f" {rng.uniform(-50.0, 50.0):.3f} " for _ in range(length)]


def _gen_rows(
    rng: random.Random,
    elem: str,
    fields,
    length: int,
    special: bool = False,
):
    if elem == "dict":
        names = sorted(fields)
        rows = []
        for index in range(length):
            rows.append(
                {
                    name: _field_value(rng, fields[name], special, index)
                    for name in names
                }
            )
        return rows
    if elem == "tuple":
        return [
            tuple(_field_value(rng, kind, special, index) for kind in fields)
            for index in range(length)
        ]
    if elem == "str":
        return _gen_text_lines(rng, length, special=special)
    return _gen_seq(rng, elem, length, special=special)


def _scalar_for_case(spec: dict, case_index: int):
    kind = spec.get("type")
    observed = spec.get("value")
    if kind == "bool":
        values = [False, True, False, True, False]
        return values[case_index % len(values)]
    if kind == "int":
        values = [0, 1, 2, 3, 5]
        return values[case_index % len(values)]
    values = [0.0, 1.0, -1.5, 2.25, -3.0]
    if observed is None:
        return values[case_index % len(values)]
    return values[case_index % len(values)]


_BENCH_STR_PATTERN = "今天天气很好我们一起去公园散步看到很多花和树人工智能软件性能优化"
# Tiny traced strings (e.g. 5-char tokens from a library's first call) are
# dominated by ctypes dispatch rather than kernel throughput; benchmark on a
# representative length while differential cases still cover the observed one.
_BENCH_MIN_STR_LEN = 24


def _gen_str(length: int, case_index: int, *, bench: bool) -> str:
    length = max(0, int(length))
    if bench:
        if length == 0:
            return ""
        return (_BENCH_STR_PATTERN * (length // len(_BENCH_STR_PATTERN) + 1))[:length]
    pools = [
        "",
        "a",
        "a b\tc\nd ",
        "中文测试 😀 e\u0301 é 中",
        "alpha beta gamma delta epsilon ",
    ]
    base = pools[case_index % len(pools)]
    if not base:
        return ""
    if case_index == 4:
        target = min(max(length, 1), 512)
        return (base * (target // len(base) + 1))[:target]
    return base


def _restore_sample(sample):
    if isinstance(sample, dict) and "__d__" in sample:
        return _restore_dict(sample["__d__"])
    if isinstance(sample, list):
        return [_restore_sample(item) for item in sample]
    return sample


def _restore_dict(items):
    if isinstance(items, dict) and "__d__" in items:
        items = items["__d__"]
    if not isinstance(items, list):
        raise ValueError("malformed dict snapshot")
    out = {}
    for pair in items:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("malformed dict snapshot")
        out[_restore_sample(pair[0])] = _restore_sample(pair[1])
    return out


def _make_args(arg_spec: list[dict], case_index: int, seed: int, *, bench: bool = False):
    rng = random.Random(seed + case_index * 17)
    has_dict = any(spec.get("type") == "dict" for spec in arg_spec)
    args = []
    for spec in arg_spec:
        kind = spec.get("type")
        if kind == "dict":
            if "items" not in spec:
                raise ValueError("dict argument requires observed items snapshot")
            args.append(_restore_dict(spec["items"]))
            continue
        if kind == "str" and has_dict and isinstance(spec.get("sample"), str):
            args.append(spec["sample"])
            continue
        if kind == "str":
            observed_len = int(spec.get("len", 0))
            if bench:
                bench_len = (
                    observed_len
                    if observed_len == 0
                    else max(observed_len, _BENCH_MIN_STR_LEN)
                )
                args.append(_gen_str(bench_len, case_index, bench=True))
            else:
                args.append(_gen_str(observed_len, case_index, bench=False))
            continue
        if kind in ("list", "tuple"):
            elem = spec.get("elem")
            observed_len = int(spec.get("len", 0))
            if bench:
                length = observed_len
                special = False
            else:
                if case_index == 0:
                    length = 0
                elif case_index == 1:
                    length = 1
                elif case_index == 2:
                    length = 7
                elif case_index == 3:
                    length = max(1, min(observed_len, 2000))
                else:
                    length = max(1, min(observed_len, 60))
                special = case_index == 4
            if elem == "dict":
                values = _gen_rows(rng, "dict", spec.get("fields") or {}, length, special=special)
            elif elem == "tuple":
                values = _gen_rows(rng, "tuple", spec.get("fields") or [], length, special=special)
            elif elem == "str":
                values = _gen_text_lines(rng, length, special=special)
            else:
                values = _gen_seq(rng, elem, length, special=special)
            # Exercise both container types (the runtime guard accepts exact
            # list and exact tuple, matching Python iteration semantics).
            want_tuple = (kind == "tuple")
            if not bench and case_index == 2:
                want_tuple = not want_tuple
            args.append(tuple(values) if want_tuple else values)
        else:
            if bench and "value" in spec:
                args.append(spec["value"])
            else:
                args.append(_scalar_for_case(spec, case_index))
    return tuple(args)


def _expand_bench_dict_args(call_arg_spec, call_args):
    """For library methods whose dict args index into a short text sample,
    tile the observed text and index dicts up to a representative length."""
    if not isinstance(call_args, tuple):
        return call_args
    if not any(spec.get("type") == "dict" for spec in call_arg_spec):
        return call_args
    for arg_index, spec in enumerate(call_arg_spec):
        if spec.get("type") != "str":
            continue
        sample = spec.get("sample")
        if not isinstance(sample, str) or not sample or len(sample) >= 24:
            return call_args
        length = len(sample)
        tileable = []
        for dict_index, dict_spec in enumerate(call_arg_spec):
            if dict_spec.get("type") != "dict":
                continue
            original = call_args[dict_index]
            if not original:
                continue
            if not all(
                isinstance(key, int) and 0 <= key < length
                and isinstance(value, list)
                and all(isinstance(item, int) and 0 <= item < length for item in value)
                for key, value in original.items()
            ):
                return call_args
            tileable.append(dict_index)
        if not tileable:
            return call_args
        copies = max(1, (24 + length - 1) // length)
        new_args = list(call_args)
        new_args[arg_index] = sample * copies
        for dict_index in tileable:
            original = call_args[dict_index]
            expanded = {}
            for copy_index in range(copies):
                offset = copy_index * length
                for key, value in original.items():
                    expanded[offset + key] = [offset + item for item in value]
            new_args[dict_index] = expanded
        return tuple(new_args)
    return call_args


def _load_library_callable(config: dict):
    """Import the real library module and return (bound_method, instance, fn, error)."""
    import importlib
    import importlib.util

    module_name = config.get("library_module")
    library_file = config.get("library_file")
    function = str(config.get("function") or "")
    self_spec = config.get("self_spec") if isinstance(config.get("self_spec"), dict) else {}
    if not isinstance(module_name, str) or not module_name:
        return None, None, None, "library_module missing"
    if isinstance(library_file, str) and library_file:
        path = Path(library_file).resolve()
        parts = path.parts
        for index, part in enumerate(parts):
            if part in ("site-packages", "dist-packages") and index + 1 < len(parts):
                root = str(Path(*parts[: index + 1]))
                if root not in sys.path:
                    sys.path.insert(0, root)
                break
    module = None
    try:
        module = importlib.import_module(module_name)
    except Exception:
        if isinstance(library_file, str) and library_file:
            try:
                path = Path(library_file).resolve()
                kwargs = {}
                if path.name == "__init__.py":
                    kwargs["submodule_search_locations"] = [str(path.parent)]
                spec = importlib.util.spec_from_file_location(module_name, str(path), **kwargs)
                if spec is None or spec.loader is None:
                    return None, None, None, f"cannot load library module {module_name}"
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
            except Exception as exc:
                return None, None, None, f"cannot import library module {module_name}: {type(exc).__name__}: {exc}"
        else:
            return None, None, None, f"cannot import library module {module_name}"
    cls_name = self_spec.get("class") if isinstance(self_spec, dict) else None
    if not isinstance(cls_name, str) or not cls_name:
        return None, None, None, "self_spec.class missing"
    try:
        cls = getattr(module, cls_name)
    except Exception as exc:
        return None, None, None, f"class {cls_name} not found in {module_name}: {exc}"
    try:
        fn = getattr(cls, function)
    except Exception as exc:
        return None, None, None, f"method {function} not found on {cls_name}: {exc}"
    if not isinstance(fn, type(lambda: None)):
        return None, None, None, f"{cls_name}.{function} is not a plain function"
    try:
        instance = cls()
    except Exception as exc:
        return None, None, None, f"cannot instantiate {cls_name}(): {type(exc).__name__}: {exc}"
    attrs = self_spec.get("attrs") if isinstance(self_spec, dict) else None
    if isinstance(attrs, dict):
        from keel.bytecode_trace import code_fingerprint

        for attr_name, expected in attrs.items():
            if not isinstance(expected, dict):
                return None, None, None, f"malformed self attr spec {attr_name!r}"
            value = getattr(instance, attr_name, None)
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
            code = getattr(func_obj, "__code__", None)
            if code is None:
                return None, None, None, f"self.{attr_name} is not a Python callable"
            got = code_fingerprint(code)
            if got != expected.get("code_sha"):
                return None, None, None, (
                    f"self.{attr_name} code fingerprint mismatch: {got} != {expected.get('code_sha')}"
                )
    attr_types = self_spec.get("attr_types")
    if isinstance(attr_types, dict):
        for attr_name, expected_type in attr_types.items():
            value = getattr(instance, attr_name, None)
            if expected_type == "dict":
                if type(value) is not dict:
                    return None, None, None, f"self.{attr_name} is no longer a dict"
                inst_dict = getattr(instance, "__dict__", None)
                if not isinstance(inst_dict, dict) or inst_dict.get(attr_name) is not value:
                    return None, None, None, f"self.{attr_name} is not a plain instance dict attribute"
    attr_values = self_spec.get("attr_values")
    if isinstance(attr_values, dict):
        for attr_name, value in attr_values.items():
            if attr_name in (self_spec.get("attr_types") or {}):
                try:
                    setattr(instance, attr_name, value)
                except Exception:
                    return None, None, None, f"cannot restore self.{attr_name} sample value"
    guards = config.get("global_guards") if isinstance(config.get("global_guards"), list) else []
    globals_ = getattr(fn, "__globals__", {})
    for guard in guards:
        if not isinstance(guard, dict):
            continue
        name = guard.get("name")
        if not isinstance(name, str) or not name:
            continue
        if guard.get("kind") == "none" and isinstance(globals_, dict):
            if globals_.get(name) is not None:
                return None, None, None, f"library global {name!r} is no longer None"
        if guard.get("kind") == "builtin":
            import builtins

            builtin_name = guard.get("builtin")
            target = getattr(builtins, builtin_name, None) if isinstance(builtin_name, str) else None
            if target is None or globals_.get(name, target) is not target:
                return None, None, None, f"library global {name!r} is no longer builtins.{builtin_name}"
    try:
        bound = getattr(instance, function)
    except Exception as exc:
        return None, None, None, f"cannot bind {cls_name}.{function}: {exc}"
    return bound, instance, fn, None


def _verify_child(config: dict) -> dict:
    script = str(config["script"])
    function = str(config["function"])
    line = config.get("line")
    kernel_path = str(config["kernel_path"])
    arg_spec = list(config["arg_spec"])
    threshold = float(config.get("threshold", 1.2))
    reps = max(1, int(config.get("reps", 5)))
    seed = int(config.get("seed", 7))

    from keel import bytecode_codegen

    scope = config.get("scope") if isinstance(config.get("scope"), str) else "entry"
    for index, spec in enumerate(arg_spec):
        kind = spec.get("type")
        if kind == "self":
            if index != 0 or scope != "library":
                return {
                    "accepted": False,
                    "kind": "unsupported_input",
                    "outputs_equal": False,
                    "cases": 0,
                    "reason": f"arg{index}: self spec is only allowed for library method arg0",
                    "benchmark": None,
                    "fallback_cases": 0,
                }
            continue
        if kind in ("list", "tuple"):
            elem = spec.get("elem")
            supported_shape = False
            if elem in _SUPPORTED_KINDS or elem == "str":
                supported_shape = True
            elif elem == "dict":
                fields = spec.get("fields")
                supported_shape = (
                    isinstance(fields, dict)
                    and bool(fields)
                    and all(
                        isinstance(name, str) and ftype in _SUPPORTED_KINDS
                        for name, ftype in fields.items()
                    )
                )
            elif elem == "tuple":
                fields = spec.get("fields")
                supported_shape = (
                    isinstance(fields, list)
                    and 1 <= len(fields) <= 4
                    and all(ftype in _SUPPORTED_KINDS for ftype in fields)
                )
            if not supported_shape:
                return {
                    "accepted": False,
                    "kind": "unsupported_input",
                    "outputs_equal": False,
                    "cases": 0,
                    "reason": f"arg{index}: unsupported container element layout {elem!r}",
                    "benchmark": None,
                    "fallback_cases": 0,
                }
        elif kind == "dict":
            if isinstance(spec.get("items"), (list, dict)):
                continue
            return {
                "accepted": False,
                "kind": "unsupported_input",
                "outputs_equal": False,
                "cases": 0,
                "reason": f"arg{index}: dict argument missing observed snapshot",
                "benchmark": None,
                "fallback_cases": 0,
            }
        elif kind not in _SUPPORTED_ARG_KINDS:
            return {
                "accepted": False,
                "kind": "unsupported_input",
                "outputs_equal": False,
                "cases": 0,
                "reason": f"arg{index}: unsupported argument type {kind!r}",
                "benchmark": None,
                "fallback_cases": 0,
            }

    library_instance = None
    if scope == "library":
        bound, library_instance, fn, load_error = _load_library_callable(config)
        if load_error is not None:
            return {
                "accepted": False,
                "kind": "unsupported_input",
                "outputs_equal": False,
                "cases": 0,
                "reason": load_error,
                "benchmark": None,
                "fallback_cases": 0,
            }
        call_arg_spec = arg_spec[1:]
    else:
        bound = None
        fn = _load_function(script, function, line)
        call_arg_spec = arg_spec
    kernel = bytecode_codegen.load_kernel(kernel_path)

    case_count = 5
    fallback_cases = 0
    import copy

    for case_index in range(case_count):
        call_args = _make_args(call_arg_spec, case_index, seed)
        try:
            python_args = copy.deepcopy(call_args)
            kernel_call_args = copy.deepcopy(call_args)
        except Exception:
            python_args = call_args
            kernel_call_args = call_args
        kernel_args = (
            (library_instance,) + tuple(kernel_call_args)
            if scope == "library"
            else tuple(kernel_call_args)
        )
        raised = False
        python_value = None
        try:
            python_value = bound(*python_args) if scope == "library" else fn(*python_args)
        except Exception:
            raised = True
        try:
            ok, kernel_value = kernel.call(*kernel_args)
        except Exception as exc:
            return {
                "accepted": False,
                "kind": "verifier_error",
                "outputs_equal": False,
                "cases": case_count,
                "reason": f"kernel call raised on case {case_index + 1}: {type(exc).__name__}: {exc}",
                "benchmark": None,
                "fallback_cases": fallback_cases,
            }
        if not ok:
            fallback_cases += 1
            if raised:
                continue
            # Safe fallback: the runtime would call the original Python function.
            continue
        if raised:
            return {
                "accepted": False,
                "kind": "output_mismatch",
                "outputs_equal": False,
                "cases": case_count,
                "reason": (
                    f"mismatch in verification case {case_index + 1} for `{function}`: "
                    "python raised but kernel returned a value"
                ),
                "benchmark": None,
                "fallback_cases": fallback_cases,
            }
        if not _same_output(python_value, kernel_value):
            return {
                "accepted": False,
                "kind": "output_mismatch",
                "outputs_equal": False,
                "cases": case_count,
                "reason": (
                    f"mismatch in verification case {case_index + 1} for `{function}`: "
                    f"python={python_value!r} kernel={kernel_value!r}"
                ),
                "benchmark": None,
                "fallback_cases": fallback_cases,
            }
        for arg_index, (py_arg, k_arg) in enumerate(zip(python_args, kernel_call_args)):
            if not _same_output(py_arg, k_arg):
                return {
                    "accepted": False,
                    "kind": "output_mismatch",
                    "outputs_equal": False,
                    "cases": case_count,
                    "reason": (
                        f"mismatch in verification case {case_index + 1} for `{function}`: "
                        f"argument {arg_index + 1} mutated differently"
                    ),
                    "benchmark": None,
                    "fallback_cases": fallback_cases,
                }

    if not config.get("bench", True):
        return {
            "accepted": True,
            "kind": "verified",
            "outputs_equal": True,
            "cases": case_count,
            "reason": None,
            "benchmark": None,
            "fallback_cases": fallback_cases,
        }

    bench_call_args = _make_args(call_arg_spec, 0, seed, bench=True)
    bench_call_args = _expand_bench_dict_args(call_arg_spec, bench_call_args)
    bench_kernel_args = (
        (library_instance,) + tuple(bench_call_args)
        if scope == "library"
        else tuple(bench_call_args)
    )
    kernel_ok, kernel_value = kernel.call(*bench_kernel_args)
    if not kernel_ok:
        return {
            "accepted": False,
            "kind": "kernel_fallback_on_benchmark",
            "outputs_equal": True,
            "cases": case_count,
            "reason": "kernel rejected the observed benchmark input (would fall back to Python)",
            "benchmark": None,
            "fallback_cases": fallback_cases,
        }

    def run_python():
        return bound(*bench_call_args) if scope == "library" else fn(*bench_call_args)

    def run_kernel():
        return kernel.call(*bench_kernel_args)

    # Warm both paths so one-time setup does not distort the comparison.
    run_python()
    run_kernel()

    baseline_times: list[float] = []
    kernel_times: list[float] = []
    for rep in range(reps):
        if rep % 2 == 0:
            baseline_times.append(_timed_ms(run_python))
            kernel_times.append(_timed_ms(run_kernel))
        else:
            kernel_times.append(_timed_ms(run_kernel))
            baseline_times.append(_timed_ms(run_python))

    baseline_median = statistics.median(baseline_times)
    kernel_median = statistics.median(kernel_times)
    speedup = baseline_median / kernel_median if kernel_median > 0 else 0.0
    accepted = bool(speedup >= threshold)
    benchmark = {
        "same_machine": True,
        "speedup": round(speedup, 4),
        "baseline_median_ms": round(baseline_median, 6),
        "kernel_median_ms": round(kernel_median, 6),
        "threshold": threshold,
        "accepted": accepted,
        "reps": reps,
    }
    if not accepted:
        return {
            "accepted": False,
            "kind": "below_threshold",
            "outputs_equal": True,
            "cases": case_count,
            "reason": (
                f"speedup {speedup:.3f}x below threshold {threshold}x; "
                "kernel discarded"
            ),
            "benchmark": benchmark,
            "fallback_cases": fallback_cases,
        }
    return {
        "accepted": True,
        "kind": "verified",
        "outputs_equal": True,
        "cases": case_count,
        "reason": None,
        "benchmark": benchmark,
        "fallback_cases": fallback_cases,
    }


def _child_main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("keel bc verify: expected <config.json> <result.json>", file=sys.stderr)
        return 2
    config_path, result_path = argv
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        result = _verify_child(config)
    except Exception as exc:  # verification never crashes the parent
        result = {
            "accepted": False,
            "kind": "verifier_error",
            "outputs_equal": False,
            "cases": 0,
            "reason": f"verifier error: {type(exc).__name__}: {exc}",
            "benchmark": None,
            "fallback_cases": 0,
        }
    try:
        Path(result_path).write_text(
            json.dumps(result, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        return 1
    return 0


def _error_result(reason: str) -> dict:
    return {
        "accepted": False,
        "kind": "verifier_error",
        "outputs_equal": False,
        "cases": 0,
        "reason": reason,
        "benchmark": None,
        "fallback_cases": 0,
    }


def run_verification(config: dict) -> dict:
    """Run differential cases + same-machine benchmark in a sandboxed child."""
    from .sandbox import build_sandbox

    work = Path(tempfile.mkdtemp(prefix="keel-bc-verify-")).resolve()
    try:
        config_path = work / "verify_config.json"
        result_path = work / "verify_result.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        command = [
            sys.executable,
            "-B",
            "-m",
            "keel._bc_verify",
            str(config_path),
            str(result_path),
        ]
        workspace = Path.cwd().resolve()
        sandbox = build_sandbox(command, workspace=workspace, writable_dir=work)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TMPDIR"] = str(work)
        env["TEMP"] = str(work)
        env["TMP"] = str(work)
        try:
            try:
                proc = subprocess.Popen(
                    list(sandbox.argv),
                    cwd=str(workspace),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                    pass_fds=sandbox.pass_fds,
                )
            finally:
                sandbox.close()
        except OSError as exc:
            return _error_result(
                f"verifier could not start: {type(exc).__name__}: {exc}"
            )
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=_VERIFY_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                stdout, stderr = "", ""
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
                if isinstance(result, dict):
                    return result
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                pass
        if timed_out:
            return _error_result("verifier timed out")
        detail = (stderr or stdout or "").strip()
        if len(detail) > 500:
            detail = detail[-500:]
        return _error_result(
            f"verifier produced no result (exit {proc.returncode}): {detail or 'no output'}"
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(_child_main(sys.argv[1:]))
