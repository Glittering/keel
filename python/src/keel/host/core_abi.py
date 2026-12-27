"""Python Host binding for Core-1 C ABI v1 shared libraries.

Loads a generated ABI manifest + shared library, validates manifest/hash/symbol
integrity, performs strict Python-side type/shape preflight, and maps C status
codes + thread-local error details into structured Python exceptions.
"""

from __future__ import annotations

import array as _array
import atexit
import ctypes
import hashlib
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

ABI_SCHEMA = "keel.m13.coreabi.v1"
ABI_VERSION = 1

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1

_SCALAR_CTYPES = {
    "int": ctypes.c_int64,
    "float": ctypes.c_double,
    "bool": ctypes.c_uint8,
}
_ARRAY_ELEM_CTYPES = {
    "list[int]": ctypes.c_int64,
    "list[float]": ctypes.c_double,
    "list[bool]": ctypes.c_uint8,
}
_ARRAY_ELEMS = {"int": "int64", "float": "float64", "bool": "bool"}


class CoreAbiError(RuntimeError):
    """Base error for Core-1 ABI loading/validation failures."""


class CoreAbiTypeError(CoreAbiError):
    """Python-side type/arity/shape/range preflight failure (before C call)."""


class CoreAbiArgumentError(CoreAbiError):
    """C ABI boundary argument error (status 2), e.g. NULL/negative length."""

    def __init__(self, code: str, message: str = "", status: int | None = 2):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(f"{code}: {message}" if message else code)


class CoreRuntimeError(CoreAbiError):
    """Structured Core-1 runtime error returned through the ABI."""

    def __init__(self, code: str, message: str = "", status: int | None = 1):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(f"{code}: {message}" if message else code)


class CoreBufferTooSmallError(CoreRuntimeError):
    """Output buffer capacity insufficient (status 3); required_length is set."""

    def __init__(
        self,
        required_length: int,
        code: str = "core.abi.buffer_too_small",
        message: str = "输出缓冲区容量不足",
    ):
        self.required_length = int(required_length)
        super().__init__(code, message, status=3)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_hash(value: str) -> str:
    text = str(value).strip().lower()
    if text.startswith("sha256:"):
        return text[len("sha256:") :]
    return text


def _safe_child(root: Path, name: str, label: str) -> Path:
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise CoreAbiError(f"manifest 中 {label} 文件名非法")
    path = root / name
    if not path.is_file():
        raise CoreAbiError(f"manifest 指向的 {label} 文件不存在：{path}")
    return path


class CoreLibrary:
    """Loaded Core-1 shared library with manifest-driven typed call wrappers."""

    def __init__(
        self,
        *,
        manifest_path: Path,
        manifest: dict[str, Any],
        dll: ctypes.CDLL,
        functions: dict[str, dict[str, Any]],
        record_types: dict[str, type[ctypes.Structure]],
        record_fields: dict[str, list[dict[str, str]]],
    ):
        self.manifest_path = manifest_path
        self.manifest = manifest
        self._dll = dll
        self._functions = functions
        self._record_types = record_types
        self._record_fields = record_fields
        self._abi_version = int(dll.keel_core1_abi_version())
        if self._abi_version != int(manifest["abi_version"]):
            raise CoreAbiError(
                f"共享库 ABI 版本 {self._abi_version} 与 manifest {manifest['abi_version']} 不一致"
            )

    @property
    def abi_version(self) -> int:
        return self._abi_version

    @property
    def functions(self) -> list[str]:
        return sorted(self._functions)

    @property
    def records(self) -> list[str]:
        return sorted(self._record_types)

    def record_type(self, name: str) -> type[ctypes.Structure]:
        """Return the ctypes Structure class whose layout matches core1.h."""
        cls = self._record_types.get(name)
        if cls is None:
            raise CoreAbiError(f"Core-1 ABI 库没有导出 record 类型：{name}")
        return cls

    @staticmethod
    def _build_record_types(raw_records: Any) -> tuple[dict[str, type[ctypes.Structure]], dict[str, list[dict[str, str]]]]:
        if raw_records is None:
            raw_records = []
        if not isinstance(raw_records, list):
            raise CoreAbiError("manifest.records 必须是列表")
        fields_by_name: dict[str, list[dict[str, str]]] = {}
        for raw in raw_records:
            if not isinstance(raw, dict):
                raise CoreAbiError("manifest record 条目必须是对象")
            name = raw.get("name")
            if not isinstance(name, str) or not name.isidentifier():
                raise CoreAbiError(f"manifest record 名称非法：{name!r}")
            if name in fields_by_name:
                raise CoreAbiError(f"manifest record 重复：{name}")
            raw_fields = raw.get("fields")
            if not isinstance(raw_fields, list):
                raise CoreAbiError(f"record {name} 的 fields 必须是列表")
            fields: list[dict[str, str]] = []
            seen_fields: set[str] = set()
            for rf in raw_fields:
                if not isinstance(rf, dict):
                    raise CoreAbiError(f"record {name} 的字段条目必须是对象")
                fname = rf.get("name")
                ftype = rf.get("type")
                if not isinstance(fname, str) or not fname.isidentifier() or fname.startswith("_"):
                    raise CoreAbiError(f"record {name} 字段名非法：{fname!r}")
                if fname in seen_fields:
                    raise CoreAbiError(f"record {name} 字段重复：{fname}")
                if not isinstance(ftype, str) or (ftype not in _SCALAR_CTYPES and not ftype.startswith("record:")):
                    raise CoreAbiError(f"record {name} 字段 {fname} 类型不受支持：{ftype!r}")
                seen_fields.add(fname)
                fields.append({"name": fname, "type": ftype})
            fields_by_name[name] = fields

        classes: dict[str, type[ctypes.Structure]] = {}
        visiting: set[str] = set()

        def build(name: str) -> type[ctypes.Structure]:
            if name in classes:
                return classes[name]
            if name in visiting:
                raise CoreAbiError(f"manifest record 存在递归定义：{name}")
            if name not in fields_by_name:
                raise CoreAbiError(f"record 引用了未声明类型：{name}")
            visiting.add(name)
            fields = fields_by_name[name]
            c_fields: list[tuple[str, Any]] = []
            for f in fields:
                ftype = f["type"]
                if ftype in _SCALAR_CTYPES:
                    c_fields.append((f["name"], _SCALAR_CTYPES[ftype]))
                else:
                    nested = ftype[len("record:") :]
                    c_fields.append((f["name"], build(nested)))
            visiting.remove(name)
            if not c_fields:
                # Matches the generated C placeholder field for an empty record.
                c_fields = [("_dummy", ctypes.c_int32)]
            rec_cls = type(
                f"CoreRecord_{name}",
                (ctypes.Structure,),
                {"_fields_": c_fields, "__module__": __name__},
            )
            classes[name] = rec_cls
            return rec_cls

        for name in fields_by_name:
            build(name)
        return classes, fields_by_name

    @classmethod
    def load(cls, path: str | Path) -> "CoreLibrary":
        given = Path(path)
        manifest_path = given / "manifest.json" if given.is_dir() else given
        if not manifest_path.is_file():
            raise CoreAbiError(f"找不到 Core-1 ABI manifest：{manifest_path}")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CoreAbiError(f"Core-1 ABI manifest 无法解析：{exc}") from exc
        if not isinstance(manifest, dict):
            raise CoreAbiError("Core-1 ABI manifest 不是 JSON 对象")
        if manifest.get("schema") != ABI_SCHEMA:
            raise CoreAbiError(f"Core-1 ABI manifest schema 不匹配：{manifest.get('schema')!r}")
        if manifest.get("abi_version") != ABI_VERSION:
            raise CoreAbiError(
                f"不支持的 Core-1 ABI 版本：{manifest.get('abi_version')!r}（期望 {ABI_VERSION}）"
            )
        root = manifest_path.parent
        library_name = str(manifest.get("library_name") or "")
        library_path = _safe_child(root, library_name, "共享库")
        expected_lib_hash = _normalize_hash(str(manifest.get("library_sha256") or ""))
        if not expected_lib_hash:
            raise CoreAbiError("manifest 缺少 library_sha256")
        if _sha256_file(library_path) != expected_lib_hash:
            raise CoreAbiError("Core-1 共享库校验失败（可能被篡改）")
        for key, name_key, label in (
            ("header_sha256", "header_name", "头文件"),
            ("c_sha256", "c_name", "C 源码"),
        ):
            if manifest.get(key) and manifest.get(name_key):
                aux = _safe_child(root, str(manifest[name_key]), label)
                if _sha256_file(aux) != _normalize_hash(str(manifest[key])):
                    raise CoreAbiError(f"Core-1 {label}校验失败（可能被篡改）")

        # dlopen (glibc) and dyld cache loaded images by pathname.  A rebuilt
        # cache entry reuses the same path, so loading it in a long-lived host
        # process can otherwise return the stale mapping (and on Linux crash
        # when the previous mapping's file was overwritten in place).  Load
        # each CoreLibrary from a private copy with a unique pathname.
        temp_dir = Path(tempfile.mkdtemp(prefix="keel-coreabi-load-"))
        loaded_path = temp_dir / library_path.name
        try:
            shutil.copyfile(library_path, loaded_path)
        except OSError as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise CoreAbiError(f"无法准备 Core-1 共享库加载副本：{exc}") from exc

        def _cleanup_loaded_copy() -> None:
            try:
                loaded_path.unlink(missing_ok=True)
            except OSError:
                pass
            shutil.rmtree(temp_dir, ignore_errors=True)

        atexit.register(_cleanup_loaded_copy)
        try:
            dll = ctypes.CDLL(str(loaded_path))
        except OSError as exc:
            _cleanup_loaded_copy()
            raise CoreAbiError(f"无法加载 Core-1 共享库：{exc}") from exc
        try:
            dll.keel_core1_abi_version.argtypes = []
            dll.keel_core1_abi_version.restype = ctypes.c_int32
            dll.keel_core1_last_error_code.argtypes = []
            dll.keel_core1_last_error_code.restype = ctypes.c_char_p
            dll.keel_core1_last_error_message.argtypes = []
            dll.keel_core1_last_error_message.restype = ctypes.c_char_p
        except AttributeError as exc:
            raise CoreAbiError(f"Core-1 共享库缺少必要 ABI 辅助符号：{exc}") from exc

        record_types, record_fields = cls._build_record_types(manifest.get("records"))
        manifest_funcs = manifest.get("functions")
        if not isinstance(manifest_funcs, list):
            raise CoreAbiError("manifest.functions 必须是列表")
        functions: dict[str, dict[str, Any]] = {}
        for raw in manifest_funcs:
            meta = cls._validate_function_meta(raw, record_fields)
            name = meta["name"]
            if name in functions:
                raise CoreAbiError(f"manifest 中函数重复：{name}")
            try:
                fn = getattr(dll, meta["symbol"])
            except AttributeError as exc:
                raise CoreAbiError(f"共享库缺少导出符号：{meta['symbol']}") from exc
            fn.argtypes = cls._argtypes_for(meta, record_types)
            fn.restype = ctypes.c_int32
            meta["_c_fn"] = fn
            functions[name] = meta

        exports = manifest.get("exports")
        if isinstance(exports, list):
            for symbol in exports:
                if not isinstance(symbol, str) or not symbol:
                    raise CoreAbiError("manifest.exports 含非法符号名")
                try:
                    getattr(dll, symbol)
                except AttributeError as exc:
                    raise CoreAbiError(f"共享库缺少 manifest 声明导出符号：{symbol}") from exc

        lib = cls(
            manifest_path=manifest_path,
            manifest=manifest,
            dll=dll,
            functions=functions,
            record_types=record_types,
            record_fields=record_fields,
        )
        if lib._abi_version != ABI_VERSION:
            raise CoreAbiError(
                f"Core-1 共享库 ABI 版本不受支持：{lib._abi_version}（期望 {ABI_VERSION}）"
            )
        return lib

    @staticmethod
    def _validate_type_info(
        raw: Any,
        *,
        is_param: bool,
        record_fields: dict[str, list[dict[str, str]]] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise CoreAbiError("manifest 类型信息必须是对象")
        type_name = raw.get("type")
        shape = raw.get("shape")
        if type_name in _SCALAR_CTYPES:
            if shape != "scalar":
                raise CoreAbiError(f"类型 {type_name} 的 shape 必须是 scalar")
            return {"type": type_name, "shape": "scalar"}
        if type_name in _ARRAY_ELEM_CTYPES:
            if shape != "array":
                raise CoreAbiError(f"类型 {type_name} 的 shape 必须是 array")
            elem = type_name[5:-1]
            if raw.get("element") != elem:
                raise CoreAbiError(f"类型 {type_name} 的 element 信息不匹配")
            return {"type": type_name, "shape": "array", "element": elem}
        if isinstance(type_name, str) and type_name.startswith("record:"):
            name = type_name[len("record:") :]
            if shape != "record":
                raise CoreAbiError(f"类型 {type_name} 的 shape 必须是 record")
            if raw.get("name") != name:
                raise CoreAbiError(f"类型 {type_name} 的 name 信息不匹配")
            if record_fields is None or name not in record_fields:
                raise CoreAbiError(f"manifest 引用了未声明 record：{name}")
            return {"type": type_name, "shape": "record", "name": name}
        raise CoreAbiError(f"不支持的 ABI 类型：{type_name!r}")

    @classmethod
    def _validate_function_meta(
        cls,
        raw: Any,
        record_fields: dict[str, list[dict[str, str]]] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise CoreAbiError("manifest 函数条目必须是对象")
        name = raw.get("name")
        symbol = raw.get("symbol")
        if not isinstance(name, str) or not name or not name.isidentifier():
            raise CoreAbiError("manifest 函数名非法")
        if symbol != f"keel_core1_fn_{name}":
            raise CoreAbiError(f"manifest 函数符号不符合约定：{symbol!r}")
        raw_params = raw.get("params")
        if not isinstance(raw_params, list):
            raise CoreAbiError(f"函数 {name} 的 params 必须是列表")
        params = []
        for idx, p in enumerate(raw_params):
            info = cls._validate_type_info(p, is_param=True, record_fields=record_fields)
            if info["shape"] != "record":
                info["name"] = f"arg{idx}"
            params.append(info)
        ret = cls._validate_type_info(raw.get("return"), is_param=False, record_fields=record_fields)
        return {"name": name, "symbol": symbol, "params": params, "return": ret}

    @staticmethod
    def _argtypes_for(meta: dict[str, Any], record_types: dict[str, type[ctypes.Structure]]) -> list[Any]:
        argtypes: list[Any] = []
        for p in meta["params"]:
            if p["shape"] == "scalar":
                argtypes.append(_SCALAR_CTYPES[p["type"]])
            elif p["shape"] == "record":
                argtypes.append(record_types[p["name"]])
            else:
                argtypes.append(ctypes.c_void_p)
                argtypes.append(ctypes.c_int64)
        ret = meta["return"]
        if ret["shape"] == "scalar":
            argtypes.append(ctypes.POINTER(_SCALAR_CTYPES[ret["type"]]))
        elif ret["shape"] == "record":
            argtypes.append(ctypes.POINTER(record_types[ret["name"]]))
        else:
            argtypes.append(ctypes.c_void_p)
            argtypes.append(ctypes.c_int64)
            argtypes.append(ctypes.POINTER(ctypes.c_int64))
        return argtypes

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        functions = self.__dict__.get("_functions", {})
        meta = functions.get(name)
        if meta is None:
            raise AttributeError(f"Core-1 ABI 库没有导出函数：{name}")

        def invoke(*args, out_capacity=None):
            return self._invoke(meta, args, out_capacity)

        invoke.__name__ = name
        invoke.__doc__ = f"Call Core-1 ABI function {name}({', '.join(p['type'] for p in meta['params'])}) -> {meta['return']['type']}"
        # Cache the bound invoker so hot call paths do not rebuild a closure
        # and docstring on every attribute access.
        self.__dict__[name] = invoke
        return invoke

    def call(self, name: str, args: tuple[Any, ...] | list[Any], *, out_capacity: int | None = None) -> Any:
        meta = self._functions.get(name)
        if meta is None:
            raise CoreAbiError(f"Core-1 ABI 库没有导出函数：{name}")
        if not isinstance(args, (tuple, list)):
            raise CoreAbiTypeError("call() 的 args 必须是 tuple/list")
        return self._invoke(meta, tuple(args), out_capacity)

    # ---- strict preflight + invocation -----------------------------------

    @staticmethod
    def _check_int(value: Any, label: str) -> int:
        if type(value) is not int:
            raise CoreAbiTypeError(f"{label} 期望 int（不接受 bool/float/字符串），得到 {type(value).__name__}")
        if value < _INT64_MIN or value > _INT64_MAX:
            raise CoreAbiTypeError(f"{label} 超出 int64 范围：{value}")
        return value

    @staticmethod
    def _check_float(value: Any, label: str) -> float:
        if type(value) is not float:
            raise CoreAbiTypeError(f"{label} 期望 float（接受 int/非 float 会破坏类型约定），得到 {type(value).__name__}")
        return value

    @staticmethod
    def _check_bool(value: Any, label: str) -> bool:
        if type(value) is not bool:
            raise CoreAbiTypeError(f"{label} 期望 bool（不接受 0/1 整型），得到 {type(value).__name__}")
        return value

    def _prepare_scalar(self, type_name: str, value: Any, label: str):
        if type_name == "int":
            return ctypes.c_int64(self._check_int(value, label))
        if type_name == "float":
            return ctypes.c_double(self._check_float(value, label))
        return ctypes.c_uint8(1 if self._check_bool(value, label) else 0)

    def _prepare_record(self, record_name: str, value: Any, label: str) -> ctypes.Structure:
        if type(value) is not dict:
            raise CoreAbiTypeError(f"{label} 期望 record {record_name} 字典，得到 {type(value).__name__}")
        fields = self._record_fields[record_name]
        expected = {f["name"] for f in fields}
        actual = set(value.keys())
        if actual != expected:
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            parts = []
            if missing:
                parts.append(f"缺少字段 {missing}")
            if extra:
                parts.append(f"多余字段 {extra}")
            raise CoreAbiTypeError(f"{label} record {record_name} 字段不匹配：{'；'.join(parts)}")
        obj = self._record_types[record_name]()
        for field in fields:
            fname = field["name"]
            ftype = field["type"]
            flabel = f"{label}.{fname}"
            fval = value[fname]
            if ftype == "int":
                setattr(obj, fname, self._check_int(fval, flabel))
            elif ftype == "float":
                setattr(obj, fname, self._check_float(fval, flabel))
            elif ftype == "bool":
                setattr(obj, fname, 1 if self._check_bool(fval, flabel) else 0)
            else:
                nested = ftype[len("record:") :]
                setattr(obj, fname, self._prepare_record(nested, fval, flabel))
        return obj

    def _decode_record(self, record_name: str, obj: ctypes.Structure) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for field in self._record_fields[record_name]:
            fname = field["name"]
            ftype = field["type"]
            raw = getattr(obj, fname)
            if ftype == "bool":
                out[fname] = bool(raw)
            elif ftype == "int":
                out[fname] = int(raw)
            elif ftype == "float":
                out[fname] = float(raw)
            else:
                out[fname] = self._decode_record(ftype[len("record:") :], raw)
        return out

    def _prepare_array(self, meta: dict[str, Any], value: Any, label: str):
        if not isinstance(value, (list, tuple)):
            raise CoreAbiTypeError(f"{label} 期望一维数组 list/tuple，得到 {type(value).__name__}")
        type_name = meta["type"]
        elem = meta["element"]
        n = len(value)
        if elem == "int":
            if n > 0 and set(map(type, value)) != {int}:
                raise CoreAbiTypeError(f"{label} 期望元素全部为 int（严格拒绝 bool/float/字符串等）")
            try:
                if type(value) is list:
                    arr = _array.array("q")
                    arr.fromlist(value)
                else:
                    arr = _array.array("q", value)
            except OverflowError as exc:
                raise CoreAbiTypeError(f"{label} 存在超出 int64 范围的元素") from exc
            if n == 0:
                return None, ctypes.c_int64(0), arr
            ptr_value = arr.buffer_info()[0]
            return ctypes.c_void_p(ptr_value), ctypes.c_int64(len(arr)), arr
        if elem == "float":
            if n > 0 and set(map(type, value)) != {float}:
                raise CoreAbiTypeError(f"{label} 期望元素全部为 float（严格拒绝 int/bool/字符串等）")
            # list.fromlist avoids the generic iterable constructor path.
            if type(value) is list:
                arr = _array.array("d")
                arr.fromlist(value)
            else:
                arr = _array.array("d", value)
            if n == 0:
                return None, ctypes.c_int64(0), arr
            ptr_value = arr.buffer_info()[0]
            return ctypes.c_void_p(ptr_value), ctypes.c_int64(len(arr)), arr
        if n > 0 and set(map(type, value)) != {bool}:
            raise CoreAbiTypeError(f"{label} 期望元素全部为 bool（严格拒绝 0/1 整型）")
        # Already validated: bool is an int subclass, so bytes() packs 0/1 quickly.
        byte_values = bytearray(bytes(value))
        if n == 0:
            return None, ctypes.c_int64(0), byte_values
        arr = (ctypes.c_uint8 * n).from_buffer(byte_values)
        return ctypes.cast(arr, ctypes.c_void_p), ctypes.c_int64(n), (arr, byte_values)

    def _last_error(self) -> tuple[str, str]:
        code_raw = self._dll.keel_core1_last_error_code()
        msg_raw = self._dll.keel_core1_last_error_message()
        code = code_raw.decode("utf-8", "replace") if code_raw else "core.runtime.unknown"
        msg = msg_raw.decode("utf-8", "replace") if msg_raw else ""
        return code, msg

    def _raise_for_status(self, status: int, *, required_length: int | None = None) -> None:
        code, msg = self._last_error()
        if status == 1:
            raise CoreRuntimeError(code, msg, status=1)
        if status == 2:
            raise CoreAbiArgumentError(code, msg, status=2)
        if status == 3:
            raise CoreBufferTooSmallError(
                required_length if required_length is not None else 0,
                code=code or "core.abi.buffer_too_small",
                message=msg or "输出缓冲区容量不足",
            )
        raise CoreAbiError(f"Core-1 ABI 调用失败（状态码 {status}）：{code}: {msg}")

    def _invoke(self, meta: dict[str, Any], args: tuple[Any, ...], out_capacity: int | None) -> Any:
        params = meta["params"]
        if len(args) != len(params):
            raise CoreAbiTypeError(
                f"函数 {meta['name']} 需要 {len(params)} 个参数，实际传入 {len(args)} 个"
            )
        ret = meta["return"]
        if ret["shape"] in ("scalar", "record") and out_capacity is not None:
            raise CoreAbiTypeError(f"函数 {meta['name']} 返回 {ret['shape']}，不接受 out_capacity")
        capacity: int | None = None
        if ret["shape"] == "array" and out_capacity is not None:
            if type(out_capacity) is not int or out_capacity < 0:
                raise CoreAbiTypeError(f"out_capacity 必须是非负 int，得到 {out_capacity!r}")
            capacity = out_capacity

        c_args: list[Any] = []
        keepalive: list[Any] = []
        for idx, param in enumerate(params):
            label = f"{meta['name']} 参数 arg{idx}"
            value = args[idx]
            if param["shape"] == "scalar":
                c_args.append(self._prepare_scalar(param["type"], value, label))
            elif param["shape"] == "record":
                c_args.append(self._prepare_record(param["name"], value, label))
            else:
                ptr, length, arr = self._prepare_array(param, value, label)
                c_args.extend([ptr, length])
                keepalive.append(arr)

        fn = meta["_c_fn"]
        if ret["shape"] == "scalar":
            out = _SCALAR_CTYPES[ret["type"]]()
            status = fn(*c_args, ctypes.byref(out))
            if status != 0:
                self._raise_for_status(status)
            if ret["type"] == "bool":
                return bool(out.value)
            return out.value
        if ret["shape"] == "record":
            out = self._record_types[ret["name"]]()
            status = fn(*c_args, ctypes.byref(out))
            if status != 0:
                self._raise_for_status(status)
            return self._decode_record(ret["name"], out)

        # Array return: explicit capacity (one call) or automatic two-phase query.
        ctype = _ARRAY_ELEM_CTYPES[ret["type"]]
        if capacity is None:
            out_len = ctypes.c_int64(0)
            status = fn(*c_args, None, ctypes.c_int64(0), ctypes.byref(out_len))
            if status == 0:
                return []
            if status == 3:
                required = int(out_len.value)
                if required < 0:
                    raise CoreAbiError(f"Core-1 返回了非法所需长度：{required}")
                if required == 0:
                    return []
                buf = (ctype * required)()
                second_len = ctypes.c_int64(0)
                status2 = fn(
                    *c_args,
                    ctypes.cast(buf, ctypes.c_void_p),
                    ctypes.c_int64(required),
                    ctypes.byref(second_len),
                )
                if status2 != 0:
                    self._raise_for_status(status2, required_length=int(second_len.value))
                n = int(second_len.value)
                if n < 0 or n > required:
                    raise CoreAbiError(f"Core-1 返回了非法结果长度：{n}")
                return self._decode_array(ret, buf, n)
            self._raise_for_status(status)
            raise AssertionError("unreachable")

        if capacity == 0:
            buf = None
            ptr = None
        else:
            buf = (ctype * capacity)()
            ptr = ctypes.cast(buf, ctypes.c_void_p)
        out_len = ctypes.c_int64(0)
        status = fn(*c_args, ptr, ctypes.c_int64(capacity), ctypes.byref(out_len))
        if status == 3:
            raise CoreBufferTooSmallError(int(out_len.value))
        if status != 0:
            self._raise_for_status(status)
        n = int(out_len.value)
        if n < 0 or n > capacity:
            raise CoreAbiError(f"Core-1 返回了非法结果长度：{n}")
        if n == 0:
            return []
        return self._decode_array(ret, buf, n)

    @staticmethod
    def _decode_array(ret: dict[str, Any], buf: Any, n: int) -> list[Any]:
        if ret["element"] == "bool":
            return [bool(buf[i]) for i in range(n)]
        if ret["element"] == "int":
            return [int(buf[i]) for i in range(n)]
        return [float(buf[i]) for i in range(n)]


__all__ = [
    "ABI_SCHEMA",
    "ABI_VERSION",
    "CoreAbiArgumentError",
    "CoreAbiError",
    "CoreAbiTypeError",
    "CoreBufferTooSmallError",
    "CoreLibrary",
    "CoreRuntimeError",
]