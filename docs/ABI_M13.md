# Keel M13 Core-1 C ABI v1 契约（Phase 1 基线）

> 状态：Phase 1 实现基线（P1.1 设计冻结，P1.2–P1.5 实现与验收）；ABI v1。
> 目标：Host Python 与 Core-1 原生代码之间建立**最小、稳定、可验证、进程内**的调用边界；保留现有独立可执行文件路径，不把它替换掉。

## 1. 产物与命名

`compile_core_library(source, ...)`（以及 `keel core build FILE --emit-lib OUT_DIR`）输出一个目录，包含：

| 文件 | 说明 |
|---|---|
| `core1_lib.c` | 自包含 C11 源码：既有 Core-1 运行时/内部函数 + 导出包装函数 |
| `core1.h` | 稳定 C 头文件：ABI 版本、错误查询、导出函数原型 |
| `libkeelcore1.dylib`（macOS）/ `libkeelcore1.so`（Linux） | 动态库；导出符号受可见性控制 |
| `manifest.json` | ABI manifest，schema 为 `keel.m13.coreabi.v1` |

ABI 版本：`KEEL_CORE1_ABI_VERSION = 1`。

导出符号：

- 每个可导出 Core-1 函数 `<name>` 导出 `keel_core1_fn_<name>`；
- 固定辅助符号：
  - `int32_t keel_core1_abi_version(void)`；
  - `const char *keel_core1_last_error_code(void)`；
  - `const char *keel_core1_last_error_message(void)`。
- 内部函数/运行时 helper/分配状态不得作为公开动态符号导出（用 `static` + `-fvisibility=hidden` + 导出标记）。

## 2. 哪些函数可导出

仅导出满足以下条件的顶层函数：

1. 名称不是 `main`（`main` 保持程序入口语义，可能有 I/O/effect，不进入库 ABI）；
2. 函数体不含 `print`/`extern` 等外部效应指令（纯计算函数）；
3. 参数与返回值属于 Phase 1 ABI 支持的类型：
   - 标量：`int`（C `int64_t`）、`float`（C `double`）、`bool`（C `uint8_t`）；
   - 一维数组：`list[int]`、`list[float]`、`list[bool]`；
   - 固定字段 `record`：字段只能是标量或嵌套 record，禁止递归/数组/动态类型；按值传递与写入输出指针，布局由生成头和 manifest 显式描述（P1.5 实现并测试）。
4. 其他类型（enum/Result/Option/不支持的复合类型）不导出；后续阶段按需求另立任务，不在 Phase 1 静默扩展。

如果模块没有任何可导出函数，`compile_core_library` 返回明确编译错误（含 `core.abi.no_exportable_functions` 语义的中文诊断），但不得影响现有 `compile_core` 可执行文件路径。

## 3. 调用约定

### 3.1 返回值与状态码

所有导出函数返回 `int32_t` 状态码，不 panic/abort/exit，不向 stdout/stderr 输出：

| 状态码 | 常量 | 含义 |
|---|---|---|
| 0 | `KEEL_CORE1_OK` | 成功 |
| 1 | `KEEL_CORE1_ERR_RUNTIME` | Core-1 运行时错误（溢出、除零、越界、非法 tag 等） |
| 2 | `KEEL_CORE1_ERR_INVALID_ARGUMENT` | ABI 边界参数非法（NULL 指针、负长度、缺少输出指针、重入调用等） |
| 3 | `KEEL_CORE1_ERR_BUFFER_TOO_SMALL` | 输出缓冲区容量不足（同时写出所需长度） |

错误详情通过**当前线程**的 `keel_core1_last_error_code()` / `keel_core1_last_error_message()` 读取；每次导出函数调用开始时清空上次错误。错误码为稳定字符串（如 `core.runtime.div_zero`、`core.abi.buffer_too_small`、`core.abi.null_argument`、`core.abi.invalid_argument`）。

### 3.2 参数与返回值 C 原型

设标量 C 类型映射为 `int→int64_t`、`float→double`、`bool→uint8_t`；数组元素 C 类型为 `int64_t/double/uint8_t`。

- 标量参数：直接按值传入 `T argN`；
- 输入数组参数：`const E *argN, int64_t argN_len`（Host 拥有只读输入缓冲区；`argN_len == 0` 时允许 `argN == NULL`；`len < 0` 或 `len > 0 && ptr == NULL` 返回状态 2）；
- 标量返回值：末尾增加 `T *out`（必须非 NULL，成功时写入结果）；
- 数组返回值：末尾增加 `E *out, int64_t out_cap, int64_t *out_len`：
  - Host 分配并拥有 `out` 缓冲区；`out_cap` 为可写元素个数（不得为负）；
  - 成功时写入元素并令 `*out_len = 结果长度`（可能小于 `out_cap`）；
  - 结果长度 > `out_cap` 时返回状态 3，令 `*out_len = 所需长度`，不越界写；此时 `out` 可以为 NULL（用于查询长度）；
  - 空结果数组在 `out_cap >= 0` 时成功，`*out_len = 0`（`out` 可为 NULL）；
  - `out_len == NULL` 返回状态 2；`out_cap < 0` 返回状态 2。

- record 参数：按值传入 `CoreT_r_<Name> argN`（类型定义在 `core1.h`，字段顺序即声明顺序，使用平台 C 自然对齐/填充）；
- record 返回值：末尾增加 `CoreT_r_<Name> *out`（必须非 NULL，成功时写入结构体；嵌套 record 内嵌同布局）；
- record 不含动态长度/指针字段，不涉及跨分配器内存；Host 传入 dict 时先按 manifest 严格校验键集合与字段类型，再转换成本地结构体。

示例：

```c
/* class Point { x: int; y: float }，def move(p: Point, dx: int) -> Point */
int32_t keel_core1_fn_move(CoreT_r_Point arg0, int64_t arg1, CoreT_r_Point *out);

/* def add(a: int, b: int) -> int */
int32_t keel_core1_fn_add(int64_t arg0, int64_t arg1, int64_t *out);

/* def sum_ints(xs: list[int]) -> int */
int32_t keel_core1_fn_sum_ints(const int64_t *arg0, int64_t arg0_len, int64_t *out);

/* def make_pair(a: int, b: int) -> list[int] */
int32_t keel_core1_fn_make_pair(int64_t arg0, int64_t arg1,
                                int64_t *out, int64_t out_cap, int64_t *out_len);
```

### 3.3 所有权、生命周期、错误处理

- **输入缓冲区**：Host 拥有，调用期间保持有效；Core-1 参数数组只读（Core-1 类型系统已禁止写参数数组），wrapper 直接借用该只读缓冲区（零拷贝，不跨分配器分配/释放），调用后 Host 数据不被修改。绑定层保证调用期间源数组对象保持存活；调用返回后不保留任何指针。
- **输出缓冲区**：Host 拥有；Core-1 只写入 `min(结果长度, out_cap)` 范围（结果超容量时不写越界）；不返回需要跨分配器 `free` 的内存。
- **临时内存**：Core-1 内部 `core_alloc` 的分配归属本次调用的线程局部上下文，调用返回前（含错误/长跳转路径）统一清理；不允许悬空引用。
- **并发**：错误状态、分配链表、`setjmp` 上下文均为线程局部（`_Thread_local`）或每调用上下文；同一动态库可被多个线程同时调用，错误/分配不串线。同一线程重入导出函数返回状态 2（`core.abi.reentrant`），不做共享可变全局状态。
- **可执行文件模式**：现有 `generate_c` 的 `main` 使用同一运行时上下文，但保留原有 stdout/结果文件/stderr 错误格式；行为与性能口径不因 ABI 改造回归。

## 4. Manifest schema `keel.m13.coreabi.v1`

```json
{
  "schema": "keel.m13.coreabi.v1",
  "abi_version": 1,
  "source_hash": "sha256:...",
  "platform": {"system": "Darwin", "machine": "arm64", "...": "..."},
  "hardware": "...",
  "compiler": {"path": "...", "version": "..."},
  "library_name": "libkeelcore1.dylib",
  "header_name": "core1.h",
  "c_name": "core1_lib.c",
  "library_sha256": "...",
  "header_sha256": "...",
  "c_sha256": "...",
  "functions": [
    {
      "name": "add",
      "symbol": "keel_core1_fn_add",
      "params": [
        {"name": "arg0", "type": "int", "shape": "scalar"},
        {"name": "arg1", "type": "int", "shape": "scalar"}
      ],
      "return": {"type": "int", "shape": "scalar"}
    },
    {
      "name": "make_pair",
      "symbol": "keel_core1_fn_make_pair",
      "params": [
        {"name": "arg0", "type": "int", "shape": "scalar"},
        {"name": "arg1", "type": "int", "shape": "scalar"}
      ],
      "return": {"type": "list[int]", "shape": "array", "element": "int"}
    }
  ],
  "records": [
    {
      "name": "Point",
      "fields": [
        {"name": "x", "type": "int"},
        {"name": "y", "type": "float"}
      ]
    }
  ],
  "exports": ["keel_core1_fn_add", "keel_core1_fn_make_pair"]
}
```

约定：

- `shape`：`scalar`、`array` 或 `record`；数组元素类型写在 `element`；record 类型字符串为 `record:<Name>`，并带 `"name": "<Name>"`；
- `records`：所有可跨 ABI 的固定字段 record 声明（`fields` 顺序即 C 结构体字段顺序；支持嵌套 `record:<Inner>`）；生成头 `core1.h` 以 `CoreT_r_<Name>` 定义相同布局，Host 加载时构建对应 `ctypes.Structure` 并公开 `lib.record_type(name)`；
- `exports` 至少包含所有 `functions[].symbol` 以及 ABI 固定辅助符号（manifest 可只列函数符号，加载时校验辅助符号存在；实现固定列出完整导出集合以便审计）；
- 加载器必须校验：schema、`abi_version == 1`、文件存在、`library_sha256`/`header_sha256`/`c_sha256`（存在时）、函数符号存在；不匹配抛 `CoreAbiError`，不进入 `ctypes` 调用。
- 缓存条目可在此 manifest 上增加缓存元数据（`base_key/entry_key/cache...`），但不得改变上述 ABI 字段语义。

## 5. Python Host 绑定（`keel.host.core_abi`）

公开入口：

- `CoreLibrary.load(path)`：`path` 可为产物目录或 `manifest.json` 路径；
- `lib.<function_name>(*args, out_capacity=None)`：按 manifest 生成/校验调用代理；
- `lib.call(name, args, out_capacity=None)`：显式按名称调用；
- `lib.record_type(name)`：返回与 `core1.h` 布局一致的 `ctypes.Structure` 子类，`lib.records` 列出可用 record；
- 异常：
  - `CoreAbiError`：加载/manifest/ABI 版本/哈希/符号问题；
  - `CoreAbiTypeError(CoreAbiError)`：Python 类型/参数个数/形状/范围预检失败（**在进入 C 之前**抛出）；
  - `CoreRuntimeError(CoreAbiError)`：C 状态码 1，带 `.code` / `.message`；
  - `CoreAbiArgumentError(CoreAbiError)`：C 状态码 2；
  - `CoreBufferTooSmallError(CoreRuntimeError)`：C 状态码 3，带 `.required_length`。

类型/预检规则（严格、无隐式转换）：

- `int`：仅 `type(value) is int`；拒绝 `bool`、`float`、字符串；范围 `[-2^63, 2^63-1]`；
- `float`：仅 `type(value) is float`；拒绝 `int`/`bool`/字符串；
- `bool`：仅 `type(value) is bool`；拒绝 `0/1` 整型；
- 数组：**实现统一为显式转换**：接受 Python `list`/`tuple`（逐元素严格类型检查）或内部数组容器；拒绝字符串/bytes、嵌套数组、元素类型不符；一维；对 bool 数组仅接受 `bool` 元素；对 int 数组拒绝 bool/float 元素；
- record：仅接受 `type(value) is dict`，键集合必须与字段集合完全一致（缺字段/多字段均拒绝），字段递归按上述标量/record 规则预检；返回值为嵌套 dict（标量严格对应 int/float/bool，嵌套 record 为 dict）；
- 输出数组：默认 `out_capacity=None` 时先查询所需长度再分配重试（空结果一次完成）；显式 `out_capacity` 为 `int` 且 `>=0`，容量不足抛 `CoreBufferTooSmallError`（带 `required_length`）；标量/record 函数传 `out_capacity` 抛 `CoreAbiTypeError`；
- 返回 Python 原生值：int/float/bool、list（元素类型严格对应）或 record dict。

## 6. 先写红测与验收映射

红测文件：`tests/test_m13_core_abi.py`（P1.1 先写，运行应因 API 尚未实现而失败；记录失败输出后再实现）。
验收覆盖：
- 标量类型/范围/返回值与参考一致；
- 固定 record：manifest/头文件/ctypes 布局一致（sizeof/offsetof 对比 C harness）、按值与嵌套传递/返回正确、非法 dict/字段类型预检拒绝；
- 数组输入/输出、空数组、大数组、容量不足、输入不被修改；
- 类型/长度/布局预检在 C 调用前生效；
- 运行时错误码/消息映射、错误后恢复；
- manifest/ABI/哈希/符号校验与篡改拒绝；
- 导出符号可见性；
- 重复调用内存生命周期、线程并发安全；
- ASan/UBSan 构建与 C harness 干净运行（平台不支持时记录跳过原因）；
- 现有 Core-1 可执行文件/runner 回归。