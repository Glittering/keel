"""M11-S2: opt-in read-only observation of third-party library functions.

Invoked only when the user passes `--observe-lib <module-or-file>` to
`keel run/build`. The installer registers a narrow import hook that, after the
target module finishes importing, wraps its functions/methods with
`runtime_opt.observe`. Nothing in the library source file is modified, and
without the CLI flag this module is never imported.

The wrapped functions still execute normally; the observer only records the
first-call signature and one bounded bytecode trace on cold runs.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

_STATE: dict = {
    "enabled": False,
    "installed": False,
    "targets": [],
    "wrapped": [],
    "errors": [],
}
_WRAPPED_IDS: set[int] = set()


def _normalise_target(raw: str) -> dict:
    text = str(raw).strip()
    path = Path(text)
    looks_like_path = (
        os.sep in text
        or (os.altsep is not None and os.altsep in text)
        or text.endswith(".py")
    )
    try:
        exists = path.exists()
    except OSError:
        exists = False
    if exists or looks_like_path:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        return {"kind": "path", "value": str(resolved), "is_dir": resolved.is_dir()}
    return {"kind": "module", "value": text, "is_dir": False}


def _top_name_for_path(target: dict) -> str | None:
    path = Path(target["value"])
    parts = path.parts
    for index, part in enumerate(parts):
        if part in ("site-packages", "dist-packages") and index + 1 < len(parts):
            name = parts[index + 1]
            if name.endswith(".py"):
                name = name[:-3]
            return None if name == "__init__" else name
    if path.is_dir():
        return path.name
    name = path.name
    if name == "__init__.py":
        return path.parent.name
    return name[:-3] if name.endswith(".py") else name


def _name_matches(target: dict, fullname: str) -> bool:
    if target["kind"] == "module":
        root = target["value"]
        return fullname == root or fullname.startswith(root + ".")
    top = _top_name_for_path(target)
    return top is None or fullname == top or fullname.startswith(top + ".")


def _origin_matches(target: dict, origin: str | None) -> bool:
    if not origin:
        return False
    try:
        origin_path = Path(origin).resolve()
    except OSError:
        origin_path = Path(origin)
    target_path = Path(target["value"])
    try:
        target_resolved = target_path.resolve()
    except OSError:
        target_resolved = target_path
    if target["is_dir"]:
        try:
            origin_path.relative_to(target_resolved)
            return True
        except ValueError:
            return False
    if origin_path == target_resolved:
        return True
    if target_resolved.name == "__init__.py":
        try:
            origin_path.relative_to(target_resolved.parent)
            return True
        except ValueError:
            return False
    return False


def _should_observe(targets: list[dict], fullname: str, origin: str | None) -> dict | None:
    for target in targets:
        if not _name_matches(target, fullname):
            continue
        if target["kind"] == "module":
            return target
        if _origin_matches(target, origin):
            return target
    return None


def _record_wrapped(fn, *, module_name: str, kind: str) -> None:
    entry = {
        "function": getattr(fn, "__name__", "<unknown>"),
        "qualname": getattr(fn, "__qualname__", getattr(fn, "__name__", "<unknown>")),
        "module": module_name,
        "file": getattr(getattr(fn, "__code__", None), "co_filename", None),
        "line": getattr(getattr(fn, "__code__", None), "co_firstlineno", 0),
        "kind": kind,
    }
    _STATE["wrapped"].append(entry)


def _should_wrap_object(obj, *, target: dict, module_name: str) -> bool:
    obj_module = getattr(obj, "__module__", None)
    if not isinstance(obj_module, str):
        return False
    if target["kind"] == "module":
        root = target["value"]
        return obj_module == root or obj_module.startswith(root + ".")
    return obj_module == module_name


def _wrap_for_mode(fn):
    """Cold runs observe with scope=library; warm runs dispatch cached kernels."""
    from . import runtime_opt

    line = int(getattr(getattr(fn, "__code__", None), "co_firstlineno", 0) or 0)
    name = getattr(fn, "__name__", "<unknown>")
    if os.environ.get("KEEL_OPT_CONFIG"):
        wrapper = runtime_opt.instrument(fn, name, line)
        if wrapper is fn:
            return None
        return wrapper
    return runtime_opt.observe(fn, name, line, scope="library")


def _patch_module(module, target: dict) -> None:
    module_name = getattr(module, "__name__", "")
    for name, obj in list(vars(module).items()):
        if isinstance(obj, types.FunctionType):
            if getattr(obj, "__keel_lib_wrapped__", False):
                continue
            if id(obj) in _WRAPPED_IDS:
                continue
            if not _should_wrap_object(obj, target=target, module_name=module_name):
                continue
            try:
                wrapper = _wrap_for_mode(obj)
                if wrapper is None:
                    continue
                wrapper.__keel_lib_wrapped__ = True
                setattr(module, name, wrapper)
                _WRAPPED_IDS.add(id(obj))
                _record_wrapped(obj, module_name=module_name, kind="function")
            except Exception as exc:  # observation is best-effort
                _STATE["errors"].append(
                    f"{module_name}.{name}: {type(exc).__name__}: {exc}"
                )
            continue
        if not isinstance(obj, type):
            continue
        if getattr(obj, "__module__", None) != module_name:
            continue
        for attr, raw in list(vars(obj).items()):
            kind = None
            factory = None
            fn = None
            if isinstance(raw, staticmethod):
                fn = raw.__func__
                kind = "staticmethod"
                factory = staticmethod
            elif isinstance(raw, classmethod):
                fn = raw.__func__
                kind = "classmethod"
                factory = classmethod
            elif isinstance(raw, types.FunctionType):
                fn = raw
                kind = "method"
            if not isinstance(fn, types.FunctionType):
                continue
            if getattr(fn, "__keel_lib_wrapped__", False) or id(fn) in _WRAPPED_IDS:
                continue
            if not _should_wrap_object(fn, target=target, module_name=module_name):
                continue
            try:
                wrapper = _wrap_for_mode(fn)
                if wrapper is None:
                    continue
                wrapper.__keel_lib_wrapped__ = True
                setattr(obj, attr, factory(wrapper) if factory is not None else wrapper)
                _WRAPPED_IDS.add(id(fn))
                _record_wrapped(fn, module_name=module_name, kind=kind or "method")
            except Exception as exc:
                _STATE["errors"].append(
                    f"{module_name}.{getattr(obj, '__name__', '?')}.{attr}: "
                    f"{type(exc).__name__}: {exc}"
                )


class _ObservingLoader:
    def __init__(self, loader, target: dict):
        self._loader = loader
        self._target = target

    def create_module(self, spec):
        create = getattr(self._loader, "create_module", None)
        return create(spec) if callable(create) else None

    def exec_module(self, module) -> None:
        self._loader.exec_module(module)
        try:
            _patch_module(module, self._target)
        except Exception as exc:
            _STATE["errors"].append(
                f"{getattr(module, '__name__', '?')}: {type(exc).__name__}: {exc}"
            )

    def __getattr__(self, name):
        return getattr(self._loader, name)


class _ObservingFinder:
    def __init__(self, targets: list[dict]):
        self._targets = targets

    def find_spec(self, fullname, path=None, target=None):
        matched_name = any(_name_matches(item, fullname) for item in self._targets)
        if not matched_name:
            return None
        from importlib.machinery import PathFinder

        spec = PathFinder.find_spec(fullname, path, target)
        if spec is None or spec.loader is None:
            return None
        matched = _should_observe(self._targets, fullname, spec.origin)
        if matched is None:
            return None
        if not hasattr(spec.loader, "exec_module"):
            return None
        if not isinstance(getattr(spec, "origin", None), str) or not spec.origin.endswith(".py"):
            return None
        spec.loader = _ObservingLoader(spec.loader, matched)
        return spec


def install(targets: list[str] | tuple[str, ...] | None) -> dict:
    """Install the read-only import hook for the requested modules/files."""
    cleaned = [str(item) for item in (targets or []) if str(item).strip()]
    _STATE["enabled"] = bool(cleaned)
    _STATE["targets"] = cleaned
    _STATE["wrapped"] = []
    _STATE["errors"] = []
    if not cleaned:
        return get_state()
    normalised = [_normalise_target(item) for item in cleaned]
    _STATE["_normalised"] = normalised
    finder = _ObservingFinder(normalised)
    sys.meta_path.insert(0, finder)
    _STATE["installed"] = True
    _STATE["_finder"] = finder
    return get_state()


def get_state() -> dict:
    return {
        "enabled": bool(_STATE.get("enabled")),
        "installed": bool(_STATE.get("installed")),
        "targets": list(_STATE.get("targets") or []),
        "wrapped": list(_STATE.get("wrapped") or []),
        "errors": list(_STATE.get("errors") or []),
    }


def uninstall() -> None:
    finder = _STATE.get("_finder")
    if finder is not None:
        try:
            sys.meta_path.remove(finder)
        except ValueError:
            pass
        _STATE["_finder"] = None
    _STATE["installed"] = False