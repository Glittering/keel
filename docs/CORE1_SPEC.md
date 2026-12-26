# Keel Core-1 语言规范（v0）

> 版本：Core-1 v0（M9）。校验入口：`keel core check FILE [--json]`，JSON schema：`keel.m9.corecheck.v1`。
>
> Core-1 是 Python 的有限子集 + 强制语义契约。通过 Core-1 检查意味着程序可以被确定地编译到原生机器码；**不是完整 Python**。边界外能力留在 CPython/FFI/标准库。

## 1. 总原则

- 只支持静态可分析、语义确定的写法；不支持动态特性。
- 核心内是纯函数 + 显式局部状态；外部效应只允许规范声明的 `extern`/内置边界。
- `int` 对应 int64（溢出检查）、`float` 对应 IEEE 754 float64、`bool` 为 true/false；`list[T]` 是 T 为标量的同构一维连续数组。
- `keel core check` 只做静态 AST 检查，绝不执行用户代码、不写缓存/工作区。
- 校验失败返回非 0；诊断含 `code`、行/列、中文原因、改法提示（`hint`）。硬门禁失败不得进入编译/合并。

## 2. 允许的 Core-1 v0 写法

### 2.1 模块与入口

- 顶层只允许函数定义（含 `main`），不允许顶层执行语句、顶层 `import`、`class`。
- 不需要/不允许 import；外部能力由规范声明的边界提供。

### 2.2 类型（M9-S2 强制标注，S1 先做语法校验）

- 标量：`int`、`float`、`bool`。
- 唯一数组类型写法：`list[int]`、`list[float]`、`list[bool]`。
- 函数参数/返回值必须显式标注（S2 检查）；局部变量可标注并在需要时推断。
- 不支持 `str/bytes/None/dict/set/tuple/class/任意对象` 类型。

### 2.3 表达式

- 字面量：int、float、bool；不支持字符串/None/bytes/complex。
- 变量名、算术 `+ - * / // %`、一元 `+ - not`、比较 `== != < <= > >=`、`and/or`、条件表达式 `a if cond else b`、下标 `xs[i]`、`len(list)`、函数调用（位置参数）、列表字面量 `[a, b, c]`。
- 禁止幂 `**`、位运算、成员 `in`、身份 `is`、属性访问 `obj.attr`、切片 `xs[a:b]`、解包 `*`、海象 `:=`、lambda/推导式/生成器。

### 2.4 语句与控制流

- 赋值/注解赋值/复合赋值（`x = expr`、`x: int = expr`、`x += expr`、`xs[i] = expr`）。
- `if/elif/else`、`while`（不支持 `while ... else`）、`for i in range(...)`（v0 只允许 range，不支持 `for ... else`）、`break`、`continue`、`return`。
- 表达式语句只允许函数调用（如 `print(42)`）；不支持 `pass`/`del`/`global`/`nonlocal`。
- 禁止 `try/except/finally`、`with`、`raise`、`assert`、`match/case`、`yield`、`async/await`、嵌套函数/闭包/装饰器/默认参数/`*args`/`**kwargs`。

### 2.5 函数

- 顶层 `def name(args...) -> T:`，普通位置参数；支持递归。
- 默认纯函数：不能做 I/O/动态/全局可变写入；外部调用只能是白名单内置（`range`/`len`/`print`/`int`/`float`/`bool`/`abs`）或规范声明的 `extern`（M9 后续步骤加入）。

## 3. 禁止项目与诊断码

`keel core check` 对以下情况给出结构化诊断（每个码在 `python/src/keel/corelang/syntax.py` 的 `SYNTAX_RULE_CODES` 中，文档必须与实现一致）：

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

## 4. 语义契约（M9-S2+ 实现）

- **类型/形状**：函数参数/返回和数组元素类型必须确定且单一，拒绝隐式动态混装。
- **可变性/别名**：参数数组按只读处理，函数内只能修改局部数组；禁止把共享可变数组逃逸到全局/外部；需要状态时显式传入并返回。
- **纯函数与效应**：核心纯函数不得 I/O/时间/随机/系统调用；外部函数由 `extern` 白名单声明，效应显式。
- **错误**：越界、除零、int64 溢出是确定的可观测错误（不当作未定义行为）；核心内不使用隐式异常/try。
- **数值**：int64 溢出检查；float64 遵循 IEEE 754（含 NaN/±0 规则在 M9-S3 固定并测试）。
- **优化边界**：只优化纯核心；extern 调用不得被内联/重排/消除。

## 5. 示例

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

## 6. CLI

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
- `keel core check` 不执行用户代码、不写缓存、不修改工作区。
