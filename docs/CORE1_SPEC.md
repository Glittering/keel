# Keel Core-1 语言规范（v0）

> 版本：Core-1 v0（M9）。校验入口：`keel core check FILE [--json]`，JSON schema：`keel.m9.corecheck.v1`。
>
> Core-1 是 Python 的有限子集 + 强制语义契约。通过 Core-1 检查意味着程序可以被确定地编译到原生机器码；**不是完整 Python**。边界外能力留在 CPython/FFI/标准库。

## 1. 总原则

- 只支持静态可分析、语义确定的写法；不支持动态特性。
- 核心内是纯函数 + 显式局部状态；外部效应只允许规范声明的 `extern`/内置边界。
- `int` 对应 int64（溢出检查）、`float` 对应 IEEE 754 float64、`bool` 为 true/false；`list[T]` 是 T 为标量的同构一维连续数组。
- `keel core check` 只做静态 AST 语法+语义检查，绝不执行用户代码、不写缓存/工作区。
- 校验失败返回非 0；诊断含 `code`、行/列、中文原因、改法提示（`hint`）。硬门禁失败不得进入编译/合并。

## 2. 允许的 Core-1 v0 写法

### 2.1 模块与入口

- 顶层只允许函数定义（含 `main`）以及受限的 record/enum 声明；普通 `class`（继承/装饰器/方法/赋值）、顶层执行语句、顶层 `import` 仍禁止。
- 不需要/不允许 import；外部能力由规范声明的边界提供。

### 2.2 类型（M9-S2 强制标注，S1 先做语法校验；S6 数据扩展）

- **record（固定布局值类型）**：
  ```python
  class Point:
      x: int
      y: float
  ```
  顶层 `class` 只含 `字段: 类型` 注解且无赋值；字段允许 `int/float/bool` 或已声明 record，至少 1 个字段，字段名唯一；构造 `Point(1, 2.0)`；字段读 `p.x`、写 `p.x = v`、复合赋值 `p.x += v`，支持嵌套 `p.inner.x`。按值语义：赋值/传参/返回均复制，record 不能形成递归/循环嵌套（`core.type.record_cycle`）。
- **enum（标签联合）**：
  ```python
  class Shape:
      class Circle:
          radius: float
      class Rect:
          width: float
          height: float
      class Origin:
          pass
  ```
  enum 体内只允许嵌套 variant `class`，variant 字段允许标量或 record，``pass`` 表示无载荷 variant；构造 `Shape.Circle(2.0)` / `Shape.Origin()`；只能用 `match` 分支解构，不能直接字段访问或算术/比较。
- **Result / Option**：标注 `Result[T, E]`（成功 `T`、错误 `E`）与 `Option[T]`（`T` 仅允许标量或 record）；构造 `Ok(v)` / `Err(e)` / `Some(v)` / `Nothing()` 必须由赋值标注、返回值或形参提供明确类型上下文，否则报 `core.type.untyped_result` / `core.type.untyped_option`。错误以值显式返回，不使用隐式异常/`raise`/`try`。
- **受限 `match`**：subject 必须是局部变量且类型为 enum/Result/Option；case 仅允许位置模式 `case Shape.Circle(r):`、`case Ok(v):`、`case Nothing():`；不支持 guard/字面量/通配 `case _`/OR 模式；静态穷尽检查要求每个 variant 恰好出现一次（缺失 `core.type.match_exhaustive`、重复 `core.type.match_duplicate`），运行时未知 tag 触发确定性错误 `core.runtime.invalid_tag`。
- **基础外部边界（仅 `main` 可调用）**：`print_int(x: int)`、`print_float(x: float)`、`print_bool(x: bool)` 写 stdout（格式与 `print` 一致）；`input_int() -> int`、`input_float() -> float` 从 stdin 按行读取一个值；`input_int_array(n: int) -> list[int]`、`input_float_array(n: int) -> list[float]` 从下一行读取 n 个空白分隔的数值（长度不符/格式非法/越界/负长度统一 `core.runtime.input_error`）；`print_int_array(xs: list[int])`、`print_float_array(xs: list[float])` 以空格分隔打印一行；纯函数/普通函数内调用报 `core.effect.pure_function`；extern 作为独立 IR 指令，优化器不得删除、内联、移动或重排。输入 EOF/格式错误/超出 int64 统一报 `core.runtime.input_error`。
- 标量：`int`、`float`、`bool`。

- 标量：`int`、`float`、`bool`。
- 唯一数组类型写法：`list[int]`、`list[float]`、`list[bool]`；不支持 `list[record]` / `list[enum]`（报 `core.type.list_element`）。
- 函数参数/返回值必须显式标注（S2 检查）；局部变量可标注并在需要时推断。
- 不支持 `str/bytes/None/dict/set/tuple/任意对象/普通 class` 类型；record/enum/Result/Option 仅按上面受限规则使用。

### 2.3 表达式

- 字面量：int、float、bool；不支持字符串/None/bytes/complex。
- 变量名、算术 `+ - * / // %`、一元 `+ - not`、比较 `== != < <= > >=`、`and/or`、条件表达式 `a if cond else b`、下标 `xs[i]`、`len(list)`、函数调用（位置参数）、列表字面量 `[a, b, c]`。
- 禁止幂 `**`、位运算、成员 `in`、身份 `is`、属性访问 `obj.attr`、切片 `xs[a:b]`、解包 `*`、海象 `:=`、lambda/推导式/生成器。

### 2.4 语句与控制流

- 赋值/注解赋值/复合赋值（`x = expr`、`x: int = expr`、`x += expr`、`xs[i] = expr`）。
- `if/elif/else`、`while`（不支持 `while ... else`）、`for i in range(...)`（v0 只允许 range，不支持 `for ... else`）、`break`、`continue`、`return`。
- 表达式语句只允许函数调用（如 `print(42)`）；不支持 `pass`/`del`/`global`/`nonlocal`。
- 禁止 `try/except/finally`、`with`、`raise`、`assert`、一般 `match/case`（仅允许受上述约束的 enum/Result/Option 变体分支）、`yield`、`async/await`、嵌套函数/闭包/装饰器/默认参数/`*args`/`**kwargs`。

### 2.5 函数

- 顶层 `def name(args...) -> T:`，普通位置参数；支持递归。
- 默认纯函数：不能做 I/O/动态/全局可变写入；外部调用只能是白名单内置（`range`/`len`/`print`/`print_int`/`print_float`/`print_bool`/`input_int`/`input_float`/`int`/`float`/`bool`/`abs`，其中 I/O 仅 `main` 可用）或规范声明的 `extern`。

## 3. 禁止项目与诊断码

`keel core check` 对以下语法情况给出结构化诊断（每个码在 `python/src/keel/corelang/syntax.py` 的 `SYNTAX_RULE_CODES` 中，文档必须与实现一致）：

| 规则码 | 含义 |
|---|---|
| `core.syntax.python_syntax` | Python 解析错误 |
| `core.syntax.import` | 禁止 import / from import |
| `core.syntax.class` | 禁止 class / 元类 / 动态属性 |
| `core.syntax.lambda` | 禁止 lambda/闭包 |
| `core.syntax.comprehension` | 禁止推导式/生成器表达式 |
| `core.syntax.yield` | 禁止 yield/生成器 |
| `core.syntax.function_signature` | 禁止默认参数/*args/**kwargs/仅关键字参数 |
| `core.syntax.function_nested` | 只允许顶层函数 |
| `core.syntax.decorator` | 禁止装饰器 |
| `core.syntax.try` | 禁止 try/except/finally |
| `core.syntax.with` | 禁止 with |
| `core.syntax.raise` | 禁止 raise |
| `core.syntax.assert` | 禁止 assert |
| `core.syntax.async` | 禁止 async/await |
| `core.syntax.dict_set` | 禁止 dict/set 字面量（M10 再支持 typed dict） |
| `core.syntax.tuple` | 禁止 tuple/解包/多目标赋值（v0） |
| `core.syntax.literal` | 只允许 int/float/bool 字面量；禁止 str/None/f-string |
| `core.syntax.attribute` | 禁止属性访问 obj.attr |
| `core.syntax.banned_name` | 禁止 eval/exec/open/__import__ 等动态/反射/系统名称 |
| `core.syntax.global_nonlocal` | 禁止 global/nonlocal 共享可变状态 |
| `core.syntax.delete` | 禁止 del |
| `core.syntax.slice` | 禁止切片 |
| `core.syntax.operator` | 只允许 + - * / // % 及对应一元/比较/复合赋值 |
| `core.syntax.call` | 只允许位置参数普通函数调用；禁止关键字/*展开/属性调用 |
| `core.syntax.for_iter` | for 只允许 range(...) |
| `core.syntax.else_clause` | 禁止 while/for ... else |
| `core.syntax.top_level` | 顶层只允许函数定义 |
| `core.syntax.named_expr` | 禁止海象运算符 := |
| `core.syntax.match` | 禁止 match/case |
| `core.syntax.statement` | 禁止其他语句（pass/非调用表达式语句等） |
| `core.syntax.type_annotation` | 注解只允许 int/float/bool/list[...] |
| `core.syntax.loop_control` | return/break/continue 必须在正确上下文 |

## 4. 语义契约（M9-S2 已实现）

`keel core check` 先跑语法门禁，语法通过后立即跑以下静态语义检查；两者都只读 AST，不执行代码、不写缓存/工作区。

### 4.1 类型与形状

- 标量只有 `int`、`float`、`bool`；数组只有一维 `list[int/float/bool]`，不支持嵌套 list。空列表字面量只允许出现在有 `list[T]` 类型上下文的位置（`xs: list[int] = []`、返回 `list[T]`、传给 `list[T]` 形参、赋给已有 `list[T]` 变量）；裸赋值 `xs = []` 报 `core.type.untyped_list`。
- 整数字面量必须在 int64 范围内；`-9223372036854775808` 作为负字面量合法，超出报 `core.type.int_literal_range`。
- 函数参数与返回值必须显式标注（缺失报 `core.type.missing_annotation`）；所有顶层函数名/参数名不能重定义内置名，不能重复定义同名函数/参数/同一变量的二次类型标注。
- 变量类型固定：普通赋值推断首次类型，之后只能赋相同类型；不隐式 `int -> float` 赋值（需显式 `float(x)`）；条件表达式两分支必须同类型。
- 算术：`+ - *` 同 int 得 int，涉及 float 得 float（仅数值 int/float 混合提升）；`/` 恒为 float；`//`、`%` 同 int 得 int、涉及 float 得 float。`bool`/`list` 不参与算术，须显式 `int()/float()` 转换。
- 比较：`== !=` 支持同类型标量或 int/float 数值混比；`< <= > >=` 只支持 int/float（bool 仅 `== !=`）；`and/or/not` 与 `if/while/条件表达式` 条件必须是 `bool`。
- 下标仅用于 `list`，下标必须是 `int`；`len()` 只接受 `list`；`for` 的 `range` 参数必须是 `int`；`int()/float()/bool()` 接受标量，`abs()` 只接受 int/float。
- 函数调用：实参数量/类型必须与顶层函数签名完全一致；`range` 只能出现在 `for i in range(...)` 头，不能当普通表达式值。
- `main()` 必须存在、零参数、返回 int/float/bool 标量。
- 控制流静态确定：使用前必须已在所有路径初始化（未初始化报 `core.type.unbound_var`）；每条可达路径必须以 return 结束；return/break/continue 之后不可达；循环变量只在循环体内确定可用。

### 4.2 别名/可变性

- **参数数组只读**：函数参数 `list[T]` 在函数内不能写入元素（直接写报 `core.alias.param_write`）；需要输出时写新分配的局部数组或返回标量。
- 局部数组（列表字面量初始化或新返回的数组）可写；局部数组可赋给局部别名并写（同属局部所有权）。
- 把参数数组赋给局部变量形成只读别名，通过别名写入报 `core.alias.readonly_write`；跨分支赋值若某路径为只读别名，合并后按只读处理。
- 禁止返回参数/只读别名数组（报 `core.alias.escape_return`）；函数返回 `list[T]` 时必须返回新分配的局部数组。
- 全局共享可变状态不在 Core-1：语法层已禁止顶层变量与 `global/nonlocal`；数组参数一律只读，因此不把可变数组传入需要写权限的调用（v0 没有可变参数扩展）。

### 4.3 纯度与效应

- 顶层普通函数默认纯函数；允许的白名单内置：`len/int/float/bool/abs`（纯）与 `print`（有输出效应）。
- `print` 只允许出现在 `main` 入口；纯函数内调用 `print` 报 `core.effect.pure_function`（`main` 调用的辅助函数也不能打印）。
- 调用未声明函数、把局部变量当函数调用报 `core.effect.unknown_call`；函数名不能当值使用。
- 核心内无 `try/except`、无隐式异常捕获；越界/除零/int64 溢出在运行时是确定的 Core-1 错误（由 S3/S4 实现并测试）。

### 4.4 语义诊断码

以下码位于 `python/src/keel/corelang/typecheck.py` 的 `SEMANTIC_RULE_CODES`，文档与实现由测试锁定一致：

| 规则码 | 含义 |
|---|---|
| `core.type.missing_annotation` | 参数/返回值缺少类型标注 |
| `core.type.unknown_type` | 不支持的 Core-1 类型标注 |
| `core.type.duplicate_def` | 重复函数/参数/变量二次标注 |
| `core.type.builtin_redefined` | 重定义/赋值内置名 |
| `core.type.unbound_var` | 变量在使用前未初始化（或分支未全部初始化） |
| `core.type.retype` | 变量类型改变 |
| `core.type.assign_type` | 赋值/数组元素/复合赋值类型不匹配 |
| `core.type.return_type` | 返回值类型与函数声明不匹配 |
| `core.type.missing_return` | 存在未返回路径/缺少 return |
| `core.type.unreachable` | return/break/continue 后有不可达代码 |
| `core.type.arg_type` | 函数调用实参类型不匹配 |
| `core.type.arity` | 函数/内置调用参数个数不匹配 |
| `core.type.missing_initializer` | 局部变量类型标注未初始化 |
| `core.type.int_literal_range` | 整数字面量超出 Core-1 int64 范围 |
| `core.type.mixed_list` | 列表字面量元素类型混装 |
| `core.type.untyped_list` | 空列表字面量无法推断类型 |
| `core.type.list_element` | 不支持嵌套 list 元素 |
| `core.type.not_indexable` | 对非 list 使用下标 |
| `core.type.index_type` | 下标不是 int |
| `core.type.range_arg` | range 参数不是 int |
| `core.type.builtin_arg` | 内置函数参数类型/值不合法 |
| `core.type.builtin_call` | range 被当作普通表达式调用 |
| `core.type.arith_types` | 算术运算类型不合法（含 bool/list） |
| `core.type.unary_type` | 一元 +/- 操作数类型不合法 |
| `core.type.bool_operand` | and/or/not 操作数不是 bool |
| `core.type.compare_types` | 比较两侧类型不兼容/对 bool 排序 |
| `core.type.condition_type` | if/while/条件表达式条件不是 bool |
| `core.type.ifexp_types` | 条件表达式两分支类型不一致 |
| `core.type.void_value` | 把 void（如 print）当值使用 |
| `core.type.missing_main` | 缺少 main() 入口 |
| `core.type.main_signature` | main 有参数或返回非标量 |
| `core.type.function_value` | 函数名当值使用 |
| `core.alias.param_write` | 写入只读函数参数数组（参数数组只读） |
| `core.alias.readonly_write` | 通过只读别名写入参数数组 |
| `core.alias.escape_return` | 返回参数/只读别名数组导致别名逃逸 |
| `core.effect.pure_function` | 纯函数内调用 print 等外部效应 |
| `core.effect.unknown_call` | 调用未声明函数/非函数局部变量 |
| `core.type.record_field_type` | record/enum 字段类型不是标量/record（含 list 字段） |
| `core.type.record_cycle` | record 递归/循环嵌套 |
| `core.type.record_arity` | record 构造参数数量与字段数不符 |
| `core.type.record_field` | record 字段不存在/对非 record 访问字段/enum 直接字段访问 |
| `core.type.enum_variant` | enum 变体不存在或把变体当普通值/未知变体构造 |
| `core.type.enum_arity` | enum 变体构造参数数量不符 |
| `core.type.enum_duplicate` | enum 变体重复定义 |
| `core.type.match_subject` | match 对象不是 enum/Result/Option 局部变量 |
| `core.type.match_pattern` | match 模式/绑定/字段数/类型不匹配 |
| `core.type.match_exhaustive` | match 未覆盖全部变体 |
| `core.type.match_duplicate` | match 同一变体重复分支 |
| `core.type.untyped_result` | `Ok`/`Err` 缺少 `Result[T, E]` 类型上下文 |
| `core.type.untyped_option` | `Some`/`Nothing` 缺少 `Option[T]` 类型上下文 |

## 5. 运行语义与运行时错误码（M9-S3 参考解释器）

- Core-1 类型化 IR 使用稳定 JSON schema `keel.m9.coreir.v1`（`core_version=1`），可由 `keel.corelang.build_ir` 生成、`CoreModule.to_json/from_json` 往返。
- 参考解释器 `interpret(module, entry="main", args=(), step_limit=1_000_000)` 按 Python 参考语义执行：int64 溢出检查、IEEE double（含 `inf`/`nan`/`-0.0`）、`//` 与 `%` 采用 Python floor 符号规则、负数下标按长度归一化。
- 运行时错误是确定性的 `CoreRuntimeError`，错误码由 `RUNTIME_ERROR_CODES` 锁定并与本节一致：

| 运行时错误码 | 含义 |
|---|---|
| `core.runtime.overflow` | int64 加减乘、取负、绝对值、`INT64_MIN // -1` 溢出 |
| `core.runtime.div_zero` | 整数或浮点 `/`、`//`、`%` 除数为零（含 `-0.0`） |
| `core.runtime.index_oob` | 数组读写下标越界（含负数归一化后越界） |
| `core.runtime.range_step_zero` | `range(..., 0)` 步长为零 |
| `core.runtime.invalid_cast` | 非有限或超出 int64 范围的 float 转 int 等非法转换 |
| `core.runtime.step_limit` | 超过解释器步数上限（覆盖死循环/递归过深） |
| `core.runtime.readonly_write` | 运行时尝试写入只读数组参数（静态别名检查已优先禁止） |
| `core.runtime.invalid_tag` | enum/Result/Option 遇到未知标签（C 后端默认分支兜底） |
| `core.runtime.input_error` | stdin 输入 EOF、格式非法或整数超出 int64 范围 |

- `optimize_ir(module)` 提供保守 IR 优化：块内常量折叠、无用常量和拷贝删除（DCE）、循环不变量外提（LICM，仅提升单定义纯标量临时量，避免改变零次循环语义）。优化前后参考解释结果必须一致。

### 5.1 C 原生后端（M9-S4）

- `generate_c(module)` 将优化后的 Core-1 IR 生成为**自包含 C11**（不依赖 Python C API、不调用 CPython 运行时）：入口符号为 `core_fn_main`，运行 `main` 设置 `setjmp`；运行期确定性错误通过 `longjmp` 返回并输出规范 `core.runtime.*` 错误码，成功时向 `KEEL_CORE1_RESULT_FILE` 写入结果（float 以 16 位十六进制位模式往返）。
- `compile_core(source, ...)` 调用宿主真实 C 编译器（`clang`/`cc`/`gcc` 探测）编译为原生可执行文件；默认 `-std=c11 -O3 -ffp-contract=off`，ASan/UBSan 夹具使用 `-std=c11 -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined`。编译器不可用/编译失败抛 `NativeCompileError`，包含中文原因与生成的 C 源文件路径；不伪造成功。
- `run_native(artifact)` 运行生成的机器码并解析 stdout/错误码/返回值；越界、除零、溢出、非法转换等运行时错误必须与参考解释器逐项一致，不能变成 C 未定义行为。
- 静态安全分析 `corelang/ir_range.py` 只用于移除可证明安全的检查，不改变语义：证明不溢出时使用直接 C 算术，证明 Python floor `//`/`%` 与 C 一致（或 `%` 仅用于零值比较）时使用直接 C 运算符，证明下标在静态长度范围内时直接访问连续数组；任何不确定情形保留完整检查与规范错误路径。
- 参考示例、差分矩阵和 ASan/UBSan 夹具见 `tests/test_m9_core_native.py`；C 后端性能门禁为相对同算法单线程 `clang -O3` C 几何 ≥0.85x、相对 CPython 几何 ≥10x。

## 6. 示例

```python
def total(xs: list[float]) -> float:
    s: float = 0.0
    for i in range(len(xs)):
        s += xs[i]
    return s


def main() -> float:
    ys: list[float] = [1.0, 2.0, 3.5]
    return total(ys)
```

## 7. CLI

```text
keel core check FILE [--json]
```

- 退出码：0 通过；1 Core-1 违规；2 文件不存在/读取失败。
- `--json` 输出：

```json
{
  "schema": "keel.m9.corecheck.v1",
  "core_version": 1,
  "ok": true,
  "file": "app.py",
  "diagnostics": []
}
```

- 诊断项字段：`code`、`line`、`col`（1 起始）、`reason`（中文）、`hint`（改法）。
- `keel core check` 执行语法门禁（S1）+ 类型/形状/别名/效应语义检查（S2），不执行用户代码、不写缓存、不修改工作区。

### 5.2 CLI 接入与原生缓存（M9-S5）

- `keel build FILE` / `keel run FILE` 会先自动执行 `core check`（语法+语义，纯静态、不执行用户代码）：
  - 通过时自动走 Core-1 原生路径（`execution_backend=core1-native`、`core_version=1`），记录并报告编译/缓存/编译器/执行信息；`run` 保持程序自身 stdout 行为，并将原生运行时错误映射为 `CoreRuntimeError`。
  - 未通过时保留现有 Python 字节码热点路径，记录 `core_check` 未通过诊断，并在 `report.md` 的 `## Core-1 检查` 给出首条 code/reason/hint，不静默按 Core-1 执行。
- 原生可执行缓存位于 `<workspace>/.keel/core-cache/<base_key>/<entry_key>/`（设置 `KEEL_CACHE_DIR` 时为 `<dir>/core-cache/`）；缓存 key 覆盖 Core-1 源码哈希、编译参数、平台/硬件指纹以及编译器路径+版本。命中缓存时无需编译器即可运行；源码/硬件/编译器变化自动重建；缓存 exe/C 文件哈希校验失败会被拒绝并安全重建（无编译器时报中文错误）。
- Core-1 原生可执行文件仍在 keel 沙箱（macOS `sandbox-exec` / Linux `bwrap`）与 wall/CPU/内存配额下运行；超时、超内存、非零退出和 `core.runtime.*` 错误码分别归因，不绕过既有安全策略。
- `keel doctor` 增加 `core1_compiler` 检查项，报告 Core-1 后端 C 编译器路径/版本或中文修复建议。


### 5.3 数据扩展与输入输出边界（M9-S6）

- record 在 C 后端生成固定字段 C `struct`（嵌套 record 内嵌值）；enum 生成 `int32_t tag` + 具名 variant payload `union`；`Result[T, E]` / `Option[T]` 为每个具体类型生成固定 tagged struct typedef；不引入通用对象系统/堆分配 record。
- 参考解释器在 `interpret(module, stdin_text="")` 注入 stdin 文本；原生运行 `run_native(artifact, input_text=None)` 透传 stdin；两者与手写 Python 参照在 record/enum/Result/Option 输出、返回值和输入错误上保持一致。
- `print_int/print_float/print_bool` 是 stdout extern，`input_int/input_float` 是 stdin extern，均只允许在 `main` 中调用；IR `extern` 指令对优化器是不透明副作用，常量折叠/DCE/LICM 不得删除、移动、内联或重排。
- 数据扩展基准（结构化 record/enum 行过滤聚合）相对同算法单线程 `clang -O3` C 参考几何 ≥0.85x；S4 标量/数组基准门槛不回归。


### 8. 工具链与版本（v0.19.0）

- `keel core check <file> [--json]`：静态语法+语义+IR 检查（`keel.m9.corecheck.v1`），失败退出 1。
- `keel core migrate <file> --function <name> [--json] [--out DIR] [--apply]`：旧 Python 纯函数 -> Core-1 候选（`keel.m9.coremigrate.v1`），默认只读；`--apply` 需要 git 干净/HEAD/提案校验并保留 backup/diff。
- Agent 门禁：`keel.corelang.agent_gate.validate_agent_output(source)`（`keel.m9.agent_gate.v1`，不写工作区）；候选必须通过 `keel core check` 才可进入编译/合并。
- 语料与基准：`bench/core/corpus/manifest.json`（`keel.m9.corecorpus.v1`）、`bench/core/run_core_bench.py`（`keel.m9.corebench.v1` + baseline 门禁）、`bench/core/ci_core1.py`（CI 语料+原生冒烟）。
