# Keel M9 计划：Core-1 有限核心语言与原生编译纵向

> 状态：**M9 全部完成（S1–S8，v0.19.0）**。执行纪律：**每步测试先行 → 确认红测 → 实现 → 全量回归 → 更新记录与真实基线/文档 → 本地提交**；除本文件第 5 节允许的强证据调整外，严格按计划推进，不扩范围、不跳步、不通过放宽阈值掩盖失败。
>
> 目标不是重写 Python，而是把 keel 从“继续猜哪些 Python 写法能编”切换到“**明确的小核心语言 + 通用编译器 + 边界运行时 + 机器门禁**”。

## 1. 背景与目标

v0.18.0 已完成字节码热点特化、控制流/容器/字符串/批量 I/O、AOT、`keel optimize` AI 闭环与六矩阵 CI，真实负载 8/8 编译、热端到端几何 2.96x Python，微基准 vs 单线程 `clang -O3` C 几何 1.36x。但当前路线仍有一个结构性上限：

- 优化器面对的是**完整动态 Python**：类型/形状、别名、异常、副作用、动态属性、元编程等情况没有边界，只能靠逐类模式特化和回退，覆盖越广，特殊情况越多。
- “任意 Python 全自动达到 C 级”不是可收敛目标；必须在语言层做一个取舍。

**M9 总目标**：定义 **Keel Core-1**（Python 兼容语法的有限核心子集 + 强制语义契约），先打通一个**端到端可用的最小原生编译纵向**：

1. Core-1 规范可机器检查（语法 + 类型/形状 + 不可变性/别名 + 错误 + 外部效应边界）；
2. Core-1 程序由 `keel` 直接编译成本机可执行代码（C 后端 → clang/gcc → 机器码），不依赖 Python 解释器执行热路径；
3. 同一份 Core-1 源码有精确参考解释器和差分/边界测试，结果与纯 Python 语义一致（超出核心的语义必须显式报错或由边界处理）；
4. AI/Agent 只被允许产出通过 `keel core check` 的 Core-1 代码；不通过就拒绝并给中文原因/改法；
5. 旧 Python 代码先支持“纯热函数迁移到 Core-1”，生态库走边界，不承诺整包自动等价翻译。

### 可度量的总验收目标（基线 v0.18.0）

| 指标 | v0.18.0 基线 | M9 目标 |
|---|---|---|
| 语言契约 | 无正式受限语言规范；支持写法由字节码特化器隐式决定 | `docs/CORE1_SPEC.md`（v0）+ 机器校验器；合法/非法语料各 ≥20 条，文档与校验器一致 |
| 语法/语义门禁 | 仅运行时优化/回退，无“仅允许核心语法”的静态门禁 | `keel core check FILE [--json]`：通过/拒绝确定、带位置/中文原因/改法；不执行用户代码、不写工作区；JSON schema `keel.m9.corecheck.v1` |
| 原生执行路径 | 单函数/热点内核走 C，其余仍 Python 解释器；整脚本不原生执行 | Core-1 程序整体编译成本机可执行文件/共享库并运行；热路径无 Python 字节码执行 |
| 正确性 | 现有 372 tests + 差分/fuzz/守卫 | Core-1 参考解释器 vs 纯 Python vs C 后端三方差分矩阵零不匹配；边界/溢出/除零/越界/空数组/递归均有明确语义与测试 |
| 性能 | 8 负载热几何 2.96x Python；微基准 vs C 1.36x（现有热点内核） | Core-1 基准集 5 个（算术循环/数组归约/矩阵/过滤聚合/递归函数）；v0 相对单线程 `clang -O3` C 几何 ≥0.85x，S6 优化后 ≥1.0x；相对 CPython 几何 ≥10x；热启动命中缓存无需重新编译 |
| 使用体验 | `keel build`/`run`/`optimize` 主命令 | Core-1 文件复用 `keel build`/`keel run` 主入口自动识别并走原生路径；报告明确 `backend=core1-native`、缓存命中/回退原因；非 Core-1 文件保留现有热点路径，不静默降级 |
| Agent 工作流 | `keel optimize` 可给普通 Python 提示词/候选 | Core-1 提示词/技能与 `keel core check` 机器门禁：Agent 产物不合规直接拒绝、不能进入编译/合并；热函数迁移工具原型可把常见纯计算 Python 函数翻译为 Core-1 并给出未迁移原因 |
| 跨平台与发布 | macOS/Ubuntu × Python 3.12/3.13/3.14 六矩阵 success | 同六矩阵保持实机成功；Core-1 C 后端在 macOS clang / Ubuntu gcc 真编译通过；发布 `keel-rt 0.19.0`（或按版本规划统一）并记录真实证据 |

## 2. Core-1 契约（本计划要落的边界）

> 原则：**语法尽量贴近 Python，语义必须窄且确定**。Core-1 是 Python 的一个受限方言，不是新语言；但“能通过 Core-1 校验”意味着程序接受以下全部约束。

### 2.1 Core-1 v0 元语法（M9 实现范围）

| 类别 | 允许 | 必须满足的语义规则 |
|---|---|---|
| 模块 | 顶层函数定义、常量、`main()` 入口 | 无动态 import；仅允许静态内置/标准 extern；模块图静态 |
| 类型 | `int`（int64 检查溢出）、`float`（IEEE float64）、`bool`、`list[int/float/bool]`（一维连续数组） | 函数参数/返回类型强制标注；列表元素类型单一且确定；拒绝任意动态混装 |
| 表达式 | 字面量、变量、算术 `+ - * / // %`、比较、`and/or/not`、条件表达式、下标、`len(list)`、函数调用 | 溢出/除零行为在规范中明确；不做隐式 Python 对象协议；`//`/`%` 按规范固定语义 |
| 变量/赋值 | `x = expr`、`x += expr`、`xs[i] = expr` | 变量作用域静态；只允许局部数组/局部变量变异；禁止隐式全局可变状态 |
| 控制流 | `if/elif/else`、`while`、`for i in range(...)`、`break`、`continue`、`return` | 结构化 CFG；循环变量/边界语义与 Python 一致（Core-1 类型范围内） |
| 函数 | 顶层 `def f(a: T, ...) -> T:`；支持递归 | 默认纯函数；无默认参数/`*args`/`**kwargs`/闭包/装饰器/生成器；调用目标静态可见 |
| 外部边界 | 只允许规范声明的 `extern`/内置 I/O（如 `print_*`，M10 扩展文件/FFI） | 外部效应显式、类型明确、不得出现在纯函数内部；优化器只优化纯核心 |
| 错误模型 | 核心内确定性错误：越界、除零、int64 溢出、显式 `raise` 属于错误路径（M9 先拒绝隐式异常） | 错误不得被优化器当作未定义行为；错误码/终止行为可测试 |
| 并行 | v0 不放入语法 | M10 以后用受限 `parallel_map`/归约原语，保证顺序与确定性 |

### 2.2 M9 明确拒绝（边界外，不是 Core-1 的失败）

`eval`/`exec`、动态 import、`class`/元类/描述符魔法、动态属性、monkey patch、闭包、生成器、`try/except/finally`、任意异常/栈帧/traceback 反射、任意对象图/循环引用、`dict`/`set`/`str` 方法调用、无限精度大整数、线程/async、任意 C 扩展回调。

这些能力后续按三层处理：

1. **Core-1 内可表达** → 编译器通用 pass（不是业务特例）；
2. **标准库/生态库** → M10 的 extern/FFI 边界（numpy/pandas/文件/网络等保持原生实现）；
3. **动态/反射/元编程** → 保留 CPython 慢路径，Core-1 门禁拒绝或仅迁移其中可提取的纯计算函数。

### 2.3 关键原则

- **语法少不等于性能达标**：真正保证 C 级优化的是上面的类型/别名/纯度/错误/边界契约；`keel core check` 必须同时检查语法和语义。
- **参考解释器作为语义锚点**：Core-1 IR 先由小解释器执行，C 后端与它逐位差分；不依赖“看起来对”的 C 代码。
- **不静默回退**：Core-1 文件编译/验证失败必须报错并定位，不得悄悄退回 Python 当成成功；只有非 Core-1 文件才走现有热点路径。
- **AI 只产候选**：Agent 生成的 Core-1 代码/内核必须通过 `keel core check` + 差分/基准门禁；AI 不改变语义标准。

## 3. 路线与阶段

| 阶段 | 版本 | 步骤 | 主题 |
|---|---|---|---|
| **M9-P0 契约与门禁** | v0.19.0-pre | S1 Core-1 规范与语法校验 → S2 类型/别名/效应语义校验 | 先把“什么能写”变成机器可执行契约 |
| **M9-P1 原生编译纵向** | v0.19.0-rc | S3 Core-1 类型化 IR 与参考解释器 → S4 最小 C 后端与原生可执行 → S5 `keel build/run` 接入、缓存、沙箱与报告 | 打通一份 Core-1 源码到本机机器码的完整路径 |
| **M9-P2 数据、迁移与发布** | v0.19.0 | S6 v0 数据扩展（记录/枚举/Result + 基础输出边界）→ S7 Agent Core-1 工作流与旧 Python 热函数迁移原型 → S8 语料、基准、CI 六矩阵与发布收尾 | 让真实任务和 AI 工作流接入，完成实机发布 |

**M9 之后（方向，不在本轮实现）**

- **M10（v0.20.0）**：Core-1 v1 数据与生态边界——`str/bytes`、`dict/map`、静态模块、完整 `extern`/FFI（numpy/pandas/文件/JSON）、Python 热函数自动迁移覆盖率、Core-1 上的向量化/并行原语、AOT/缓存完善。
- **M11（v1.0）**：真实代码库迁移工具链、标准库边界、包级兼容层、内核/基准语料库与 v1.0 稳定契约。

## 4. 步骤明细（每步测试先行，先验收标准后实现）

### S1 Core-1 规范与语法校验（`docs/CORE1_SPEC.md`、`python/src/keel/corelang/`、`cli.py`；`tests/test_m9_core_spec.py`）

- **状态**：✅ 已完成（2026-12-26；红测 `b073771`，实现见后续提交；6/6 通过）。

- **先写测试**：
  1. 规范完整性：`docs/CORE1_SPEC.md` 包含元语法表、类型/错误/边界规则、禁止项、版本号和 CLI 示例；测试断言文档中的允许/禁止清单与校验器使用的规则表一致（避免文档和实现漂移）。
  2. 合法语料：至少 20 个 Core-1 合法程序（标量算术、if/while/for range、递归、数组读写、多函数、main、边界整数/NaN 字面量等）通过校验。
  3. 非法语料：至少 25 个典型越界写法（import 动态、`eval`、`class`、闭包、`lambda`、默认参数、`try`、`dict`、`set`、`str` 方法、生成器、async、动态属性、全局写、任意 `__` 魔法等）逐条拒绝，返回结构化诊断：`code`、`line`、`col`、中文原因、改法提示；退出码非 0。
  4. 无副作用：校验/拒绝过程不执行用户代码、不写 workspace/cache；`--json` schema=`keel.m9.corecheck.v1`，包含 `ok/files/diagnostics` 字段。
  5. CLI 表面：`keel core check FILE [--json]` 可用，原有 `keel --version/doctor/run/build/optimize/bench` 表面测试不回归。
- **实现方向**：新增 `corelang` 包（AST 读取、规则表、白名单、诊断渲染），`keel core check` 只做静态 AST 检查；规则表单一来源供文档断言；不引入第三方依赖。
- **验收标准**：`tests/test_m9_core_spec.py` 全绿；所有非法语料有明确中文诊断；文档/校验器一致；全量回归通过；记录 D/F。

### S2 类型/形状/别名/效应语义校验（`corelang/typecheck.py`、`validate.py`、`cli.py`；`tests/test_m9_core_types.py`）

- **状态**：✅ 已完成（2026-12-26；红测 `cc9ebef`，S1 基线红 43 failures/1 error，实现后 5/5 + S1 6/6 通过）。

- **先写测试**：
  1. 函数签名/返回类型必须显式标注；参数/返回值类型不匹配、未知类型、`list` 元素类型混装、未初始化使用、重复定义、不可达/缺少 return 均拒绝并给位置+中文原因。
  2. 形状规则：`list[T]` 只允许 T 为 `int/float/bool`；`range` 仅接受 int 表达式；下标只对数组；`len` 只对数组；算术只允许声明类型组合（不做隐式 bool→int 魔法混算，或按规范明示）；检查越界不可静态证明时保留运行时检查，不把“可能越界”当合法编译错误。
  3. 别名/可变性：函数参数列表按只读处理（函数内 `xs[i] = ...` 拒绝，除非未来显式 `mut` 扩展）；禁止全局变量写入；禁止把同一可变数组传入需要写权限的调用或逃逸到全局；局部数组可写且生命周期可静态追踪；校验器必须区分参数和局部变量。
  4. 效应：只有白名单纯内置/已声明 `extern` 可调用；未声明函数调用、动态 import、属性调用拒绝；纯函数内禁止调用 extern；错误/溢出/除零按 Core-1 错误语义处理（禁止 `try` 捕获隐式异常）。
  5. 合法语料回归：S1 合法程序全部通过语义检查；类型标注错误修正后通过。
- **实现方向**：在 AST 上做单遍/多遍静态类型与作用域检查、局部数组写权限标记、纯度/effect 传播；诊断带 `keel.core.<category>` 编码；不执行代码。
- **验收标准**：`tests/test_m9_core_types.py` 全绿；S1 合法语料仍通过；全量回归通过；更新 `docs/CORE1_SPEC.md` 中类型/别名条目；记录 D/F。

### S3 Core-1 类型化 IR 与参考解释器（`corelang/ir.py`、`ir_build.py`、`interp.py`、`ir_opt.py`；`tests/test_m9_core_ir.py`）

- **状态**：✅ 已完成（2026-12-26；红测 `8b960ae`，实现后 13/13 通过）。

- **先写测试**：
  1. AST → 类型化 Core IR：基本块/SSA 形式或明确 CFG、带类型操作数、函数表、数组分配/读取/写入、错误边；非法 AST 不应到达 IR。
  2. 参考解释器执行 IR：算术（含 int64 溢出检查、除零、`//`/`%` 负数和边界）、if/while/range/break/continue、函数调用/递归、数组边界检查、空数组/单元素、嵌套循环；错误必须变成规范定义的可观测错误，不崩溃解释器。
  3. 语义差分：对每个 Core-1 合法程序，在 int64 不溢出且类型一致的输入上，参考解释器输出与纯 Python 执行逐位一致（含 `-0.0`、NaN 比较/传播按规范）；溢出/除零/越界用例与规范一致。
  4. Fuzz：至少 100 个随机 Core-1 标量/控制流/数组小程序，解释执行不挂起（有步数上限），与 Python 参照一致或按规范报错。
  5. IR 优化基础测试：常量折叠、死代码消除、循环不变量外提在 IR 层可验证且不改变解释结果。
- **实现方向**：定义稳定的 Core IR 数据结构与 JSON 可序列化 dump；解释器为测试/语义锚点，不是性能路径；错误模型结构化；不做 Python 对象通用语义。
- **验收标准**：`tests/test_m9_core_ir.py` 全绿；100 fuzz 零不匹配；全量回归通过；记录 D/F。

### S4 最小 C 后端与原生可执行（`corelang/codegen_c.py`、`native.py`；`tests/test_m9_core_native.py`）

- **先写测试**：
  1. 生成 C11 源码并真实编译：标量、算术/比较/条件、if/while/for range、break/continue、函数/递归、一维 `list[int/float/bool]` 读写、`print`/返回值；核心路径不调用 Python C API。
  2. 编译成功条件：宿主真实 `clang`/`cc` 通过 `-O3 -std=c11`（CI Ubuntu 用 gcc、macOS 用 clang，均真编译）；编译器不可用/编译失败返回明确中文错误和 C 源码临时路径（便于诊断），不伪造成功。
  3. 三方差分：对 Core-1 语料矩阵（边界值、溢出、除零、越界、递归、空数组、NaN/±0）依次跑参考解释器、C 可执行、纯 Python 参照；输出/退出码/错误类型一致（规范允许的差异必须显式写入文档）。
  4. 安全：C 后端生成越界/除零/溢出检查，不把错误变成 UB；开启 `-fsanitize=address,undefined` 的夹具测试（宿主支持时）无内存错误/未定义行为。
  5. 基准：5 个 Core-1 基准程序（算术循环、数组归约、二维矩阵、过滤聚合、递归函数）生成可执行；相对同算法单线程 `clang -O3` C 参考几何 ≥0.85x（本机/专用主机；CI 用 `@perf_gate`/不依赖绝对计时），相对 CPython 几何 ≥10x；记录原始数据。
- **实现方向**：C 后端先覆盖 v0 最小类型/语句，参考解释器为差分基准；统一错误码/输出封装；后续 S6 再扩数据；任何无法编译的 Core-1 构造必须在 S1/S2 门禁拒绝，不能在 S4 才悄悄失败。
- **验收标准**：`tests/test_m9_core_native.py` 全绿；三方差分零不匹配；ASan/UBSan 夹具无错误；性能门禁达标；全量回归通过；记录 D/F。

### S5 `keel build/run` Core-1 原生接入、缓存、沙箱与报告（`corelang/detect.py`、`native.py`、`runner.py`、`cli.py`、`report.py`；`tests/test_m9_core_cli.py`）

- **先写测试**：
  1. 自动识别：`keel build/run FILE` 若 FILE 通过 `core check`（语法+语义）则走 Core-1 原生路径，记录/报告 `backend=core1-native`、`core_version=1`、编译/缓存/执行信息；非 Core-1 文件走现有字节码热点路径，报告中明确 `core_check` 未通过原因，不静默当 Core-1 处理。
  2. 缓存/AOT：缓存 key 由 Core-1 源码哈希 + 编译器版本/参数 + 平台/硬件决定；命中不重新编译、无编译器也可运行；源码/编译器/硬件变化自动重建；篡改缓存产物拒绝并回退到安全重建/错误。
  3. 沙箱/配额：Core-1 可执行文件仍在 keel 沙箱与 wall/CPU/内存配额下运行；超时/超内存/非零退出正确归因；不绕过现有安全策略。
  4. 报告/UX：`keel build` 中文摘要说明“Core-1 原生已编译/已缓存/错误原因”；`keel run` 行为与纯 Python 一致；`keel core check` 诊断可直接指导修复；`keel doctor` 检查 Core-1 后端编译器可用性。
  5. 回归：现有 `keel build/run` 对普通 Python 脚本（examples/workloads）行为不变，全量测试保持绿。
- **实现方向**：`keel` 主入口统一分发：Core-1 检查通过走原生，否则保留旧路径；先不强制所有文件 Core-1；缓存放 `<workspace>/.keel/core-cache/`（可用 `KEEL_CACHE_DIR` 覆盖），缓存命中零编译器调用；不改变现有配额默认值/沙箱逻辑。
- **验收标准**：`tests/test_m9_core_cli.py` 全绿；Core-1 热运行无 Python 执行路径、无重新编译；普通 Python 路径回归通过；全量回归通过；记录 D/F。

### S6 Core-1 v0 数据扩展与基础外部边界（`corelang/typecheck.py`、`ir.py`、`codegen_c.py`、`runtime.c`；`tests/test_m9_core_data.py`）

- **状态**：✅ 已完成（2026-12-26；红测 `36ac706`，实现 12/12、S1–S5 定向 57/57、全量仅既有计时抖动定向重跑通过；记录 D063/F053）。

- **先写测试**：
  1. 记录/枚举：固定字段 record（值语义/固定布局，字段类型静态）、枚举/标签联合（分支穷尽检查、默认拒绝未知标签）；字段读写、按值传递/返回、嵌套 record（无引用环）。
  2. `Result`/错误值：`Result[T, E]` 与 `Option[T]` 基础构造/模式分支（或等价显式错误返回），错误路径与核心内确定性错误一致；禁止隐式异常。
  3. 基础边界：`print_int/print_float/print_bool` 或等价 stdout extern，以及最小输入/参数边界（不引入完整网络/文件/FFI）；extern 由规范声明、类型显式、不得被优化器内联/改变顺序。
  4. 精确语义：字段布局/枚举分支/Result 构造和分支在参考解释器、C 后端、纯 Python 参照三方一致；record/枚举类型错误在 S2/S6 校验阶段拒绝并给中文诊断。
  5. 性能：加入 record/enum 的 Core-1 基准（如结构化行过滤聚合）相对单线程 C 参考 ≥0.85x（本机/专用主机），不拖累 S4 标量/数组基准。
- **实现方向**：C 侧用固定 struct/tagged union + 静态布局，避免通用对象系统；runtime 保持小而明确；不把 `str/dict` 塞进 M9 v0（留给 M10，防止范围爆炸）。
- **验收标准**：`tests/test_m9_core_data.py` 全绿；三方差分零不匹配；S4 性能门禁不回归；全量回归通过；更新 `docs/CORE1_SPEC.md`；记录 D/F。

### S7 Agent Core-1 工作流与旧 Python 热函数迁移原型（`corelang/migrate.py`、`optimize.py`、`skills/keel/SKILL.md`；`tests/test_m9_core_agent.py`）

- **状态**：✅ 已完成（2026-12-26；红测 `7e8e3fd`，9/9 通过，定向 89/89，全量 438 tests OK skipped=2；记录 D064/F054）。

- **先写测试**：
  1. Agent 门禁：给定一个只输出 Core-1 的提示词模板/技能入口；模拟 Agent 返回合法 Core-1 → 通过 `keel core check` 并可编译；返回越界语法/动态特性 → 明确拒绝进入编译/合并，报告违规项和改法；不得修改工作区。
  2. 迁移原型：对典型纯计算 Python 函数（标量循环、数组循环、简单条件/聚合、纯递归）用 `keel core migrate FILE --function NAME`（或等价内部/CLI入口）生成 Core-1 候选：通过 `keel core check`、三方差分与基准后输出；不支持的写法逐条给出中文原因（动态 dict、闭包、异常、属性调用、生成器等），不伪造成功。
  3. 迁移边界：生成候选前不改源文件；写入只在显式 `--apply`/分支或输出目录，保持工作区干净；测试保护/白名单/证据门禁复用现有 M4 规则。
  4. 现有 `keel optimize` 集成：对不可编译热点若适合 Core-1 迁移，提示词里加入 Core-1 规范摘要/校验命令/改写目标；候选仍走现有证据管线；原有 `test_m7_optimize`/`test_m8_optimize` 不回归。
  5. 端到端：一个旧 Python 计算脚本经迁移原型得到 Core-1 版本，`keel build/run` 走原生路径，输出与 Python 一致，性能记录真实基准。
- **实现方向**：迁移器只做 AST 可证明的纯计算函数子集（与 Core-1 v0 对齐），不尝试整包翻译；Agent skill 和提示词把 `keel core check` 作为硬门禁；不把 LLM 放进编译热路径。
- **验收标准**：`tests/test_m9_core_agent.py` 全绿；合法候选可编译、非法候选零进入；迁移原型至少覆盖 5 类纯函数；全量回归通过；记录 D/F。

### S8 语料、基准、CI 六矩阵与 v0.19.0 发布收尾（`bench/core/`、`.github/workflows/ci.yml`、`docs/`、版本文件；`tests/test_m9_release.py`）

- **先写测试**：
  1. Core-1 语料库：合法/非法语料数量与类别覆盖测试；5+ Core-1 基准脚本确定性输出，基准 JSON schema 化，记录相对 C/Python、编译耗时、缓存命中、热启动；门禁在回退/验证不匹配/性能回退时失败。
  2. 文档/版本：版本 `0.19.0` 在 `pyproject.toml`/`keel.__init__`/`cli.STAGE` 三处一致；README/CORE1_SPEC/ARCHITECTURE/DECISIONS/findings 更新 Core-1 状态、用法、限制、Core-1 与普通 Python 的分界；无未完成 S 残留。
  3. CI：现有六矩阵（macOS/Ubuntu × Python 3.12/3.13/3.14）增加 Core-1 检查/原生编译冒烟（Ubuntu gcc、macOS clang 真编译）与 bench 门禁；保持 `keel doctor`、全量 unittest、可执行 `bench/run_ci.sh`；推送后实机记录 run id。
  4. 发布：wheel/sdist 构建 + `twine check`；全新 venv 安装 `keel-rt 0.19.0` 后 `keel --version/doctor/core check/build/run` 冒烟；tag/PyPI/GitHub Release 真实记录（不伪造未执行项）。
- **实现**：刷新真实基线；文档与 decision/finding 收尾；按 M8 纪律提交、推送、等待并修复 CI 直到六矩阵全绿；发布动作按真实凭证执行并记录。
- **验收标准**：`tests/test_m9_release.py` 全绿；全量回归通过；Core-1 基准门禁通过；CI 六矩阵实机全绿；发布产物/tag/Release/PyPI 记录完整。

## 5. 测试与提交纪律

1. **测试先行**：每步先写/提交红测（确认失败），再写实现使其转绿；红测与实现分开提交。
2. **全量回归**：每步跑 `PYTHONPATH=python/src .venv/bin/python -m unittest discover -s tests`；失败必须定位根因，不允许放宽断言/静默 skip；共享 CI 计时按 D048/D056 处理，产品 1.2x 门槛、差分/验证/沙箱规则不放松。
3. **真实基线**：Core-1 性能数字只能由真实可执行运行产生；共享机噪声用配对中位数/复跑取证并记录日志路径；不能手写数字。
4. **文档同步**：每步更新 `docs/PLAN_M9.md` 状态、`docs/DECISIONS.md`、`findings.md`、`progress.md`、`task_plan.md`；涉及 CLI/用法更新 README/SKILL/ARCHITECTURE。
5. **提交与 CI**：本地提交身份 `keel <keel@localhost>`；红测/实现分开；每阶段推送 `main` 并检查 Actions 六矩阵；CI 失败修复后才算完成。
6. **不伪造/AI 不越过门禁**：未实机项如实记录；AI 产物只能是候选，必须通过门禁；不通过降低安全/验证/性能阈值换取通过。

## 6. 允许的调整（必须强证据并记录）

- 真实编译器/平台限制（如 gcc/clang/C11 差异、整数/浮点边缘语义）→ 记录最小复现、CI 日志、替代方案，且只能影响受限项；
- 无法在不删验证/守卫/安全的前提下达到的性能目标 → 保留原始数据、修订目标并记录 D/F，不静默放宽；
- 共享 runner 计时噪声 → 用同机标定/配对中位数/`@perf_gate` 处理，不改变本地门槛；
- 外部依赖/网络/PyPI 不可用 → 记录未实机项后续补齐，不写成成功。

## 7. 非目标（M9 明确不做）

- 不重写 CPython 解释器，不做完整 Python 静态编译器；
- 不承诺任意 Python 包源码自动等价翻译成 Core-1；M9 只迁移纯热函数原型 + 边界保留 CPython；
- 不实现完整 `str/dict/set/类/元编程/线程/async` 核心语义（归 M10/M11）；
- 不引入 LLM 到编译热路径；AI 只产生候选并接受门禁；
- 不扩 Windows/GPU/网络服务；不绕过沙箱、配额、差分/测试/基准证据门禁。

## 8. 执行记录

- 2026-12-26：M9 计划草案创建；确认后严格从 S1 开始，先写红测再实现。
- 2026-12-26：**S2 完成**。红测提交 `cc9ebef`（`tests/test_m9_core_types.py` 5 条/43 非法子用例）；在 S1 基线 `2244147` 临时工作树复现红（43 failures/1 error，`/tmp/keel_m9_s2_red.log`）。实现 `corelang/typecheck.py`（静态类型/形状/别名/效应、控制流确定赋值与确定返回、不可达、main 校验；36 个 `core.*` 语义码）、`corelang/validate.py`（语法门禁→语义检查组合入口）、CLI 改用 `check_file`；`docs/CORE1_SPEC.md` 补全 §4 类型/别名/效应规则与语义码表。`tests.test_m9_core_types` 5/5 + `tests.test_m9_core_spec` 6/6 通过；未改版本（0.18.0）、未改产品门禁。记录 D059/F049。S2 全量回归 `/tmp/keel_m9_s2_full.log`：383 tests OK (skipped=2)。S2 CI：run `51900842597`（commit `33d251c`）attempt 1 六矩阵全部 success。下一步：S3 类型化 IR + 参考解释器。
- 2026-12-26：**S1 完成**。红测提交 `b073771`（`tests/test_m9_core_spec.py` 6 条）首跑全红；实现 `docs/CORE1_SPEC.md`（v0 契约 + 32 个诊断码表）、`python/src/keel/corelang/{__init__,syntax}.py`（纯 AST 静态校验、不执行用户代码/不写缓存）、CLI `keel core check FILE [--json]`（JSON schema `keel.m9.corecheck.v1`，退出码 0/1/2，中文 reason/hint）。`tests.test_m9_core_spec` 6/6 通过；`test_m8_release` + `test_m7_platform` 15 条通过（1 skip）；全量回归 `/tmp/keel_m9_s1_full.log`：378 tests 中 2 条既有计时用例受本机高负载（load ~6，node 119% CPU）抖动失败（`call_chain` e2e 1.9176x/1.2435x < 2.0x；`whole_process_hot_startup` 602.9ms ≥ 510.7ms）；冷却后定向重跑均通过（`/tmp/keel_m9_s1_rerun.log`、`/tmp/keel_m9_s1_callchain_rerun2.log`），未改任何阈值/产品门禁。未改版本（仍 0.18.0，S8 统一升 0.19.0）。记录 D058/F048。S1 CI：run `51897827295`（commit `2244147`；attempt 1/2/3 因 macOS 3.12 排队超时取消后重跑，attempt 3 六矩阵 macOS/Ubuntu × Python 3.12/3.13/3.14 全部 success）。
- 2026-12-26：**S3 完成**。红测提交 `8b960ae`（`tests/test_m9_core_ir.py` 13 tests：IR JSON/结构、标量/控制流/递归/数组/空数组/print、float IEEE、运行时错误码、int64 范围、100 fuzz、常量折叠/DCE/LICM、CLI 兼容、运行时码文档一致；首跑 1 failure + 27 errors）。实现 `corelang/ir.py`（`Inst`/`Term`/`BasicBlock`/`CoreFunction`/`CoreModule`，schema `keel.m9.coreir.v1` 往返）、`ir_build.py`（`build_ir`：`check_source` 门禁→AST 降到类型化 CFG IR，含短路 `and/or`/链式比较/条件表达式/for range CFG/参数寄存器）、`interp.py`（`interpret` 参考解释器：int64 溢出/除法/取模/类型转换/数组只读/步数上限，`RUNTIME_ERROR_CODES` 7 个确定性错误码）、`ir_opt.py`（`optimize_ir`：块内常量折叠、DCE、保守 LICM）；`typecheck.py` 调整 S2：支持带类型上下文的空列表（`xs: list[int] = []`/返回/传参）、新增第 37 个语义码 `core.type.int_literal_range`（int64 范围与 `-9223372036854775808` 负字面量特判）；`docs/CORE1_SPEC.md` 补 §5 运行语义/7 个运行时错误码/空列表与 int64 字面量契约；红测文件内一处明显笔误断言（`assertEqual(len(reg_types), len(set(reg_types)) or len(reg_types))`）修正为合法寄存器类型集合断言（见 D060/F050）。验证：`tests.test_m9_core_ir` 13/13、`tests.test_m9_core_types` 5/5、`tests.test_m9_core_spec` 6/6；全量 `/tmp/keel_m9_s3_full.log` 396 tests 中仅 `test_m7_rows...test_other_bench_cases_stay_within_regression_tolerance` 因高负载（load ~3.7）nested_loops 11.7325x < 11.79x 失败，定向重跑 `/tmp/keel_m9_s3_rerun.log` 通过（未改阈值）。下一步：S4 最小 C 后端与原生可执行。
- 2026-12-26：**S3 CI 实机**：实现提交 `00c1b4c`（含红测 `8b960ae`、测试笔误修正 `95092f1`）run `51909961079` attempt 1 六矩阵（macOS/Ubuntu × Python 3.12/3.13/3.14）全部 success。
- 2026-12-26：**S4 完成**。红测 `e9c62f5`（`tests/test_m9_core_native.py` 9 tests：C11 自包含/无 Python C API、真实编译、标量/分支/循环/递归/list 读写、三方差分（解释器/C/Python）、确定性运行时错误码、编译器不可用中文报错与源码路径、ASan+UBSan、五基准性能门禁），另补 `390b224`（4 处测试夹具/参考 C 笔误修正 + 2 条范围分析回归：有界过滤累加器可证明溢出安全、可能溢出的检查加法仍保留运行时错误）。实现 `corelang/codegen_c.py`（Core-1 IR → 自包含 C11：`setjmp/longjmp` 统一错误模型，checked/inline runtime helpers、输出/结果文件封装、float 16 位十六进制往返、真实 C 编译 `-std=c11 -O3 -ffp-contract=off` 与 `-fsanitize=address,undefined` 夹具）、`corelang/native.py`（`find_c_compiler`/`compile_core`/`run_native`/`NativeArtifact`/`NativeCompileError`/`NativeRunResult`）、`corelang/ir_range.py`（静态区间分析：`no_overflow`/`int_direct`/`safe_index`/`c_mod_safe`；计数循环迭代上界 + 有界累加器绝对值上界证明，安全时生成直接 C 算术/list 访问，使循环可被 clang 自动向量化）；`corelang/__init__.py` 导出 S4 API。未降低 0.85x/10x 门禁；最新全量运行基准 `/tmp/keel_m9_s4_bench.json`：vs C 几何 `0.9687x`（算术 0.995、数组 1.053、矩阵 1.166、过滤 0.682、递归 1.023），vs CPython 几何 `13.87x`。验证：`tests.test_m9_core_native` 11/11；全量 `/tmp/keel_m9_s4_full.log` 407 tests OK (skipped=2)。记录 D061/F051。下一步：S5 `keel build/run` Core-1 原生接入、缓存、沙箱与报告。
- 2026-12-26：**S5 完成**。红测 `3ada691`（`tests/test_m9_core_cli.py` 10 tests：Core-1 自动识别/非 Core-1 回退原因、源码/硬件/编译器缓存 key、命中零编译器、篡改拒绝重建/无编译器报错、wall/内存配额与沙箱元数据、运行时错误归因、构建/运行/报告/doctor 中文 UX、`core check` 与 build 诊断一致），首跑 9 failures + 1 error。实现 `corelang/detect.py`（`detect_file/detect_source` 自动判定与 `keel.m9.corecheck.v1` 诊断记录）、`corelang/native_cache.py`（内容寻址缓存 `<workspace>/.keel/core-cache/<base_key>/<entry_key>/`，`KEEL_CACHE_DIR` 覆盖为 `<dir>/core-cache`；base key 含源码哈希/编译参数/平台/硬件，entry key 再含编译器路径+版本；manifest 校验 exe/C 文件 sha256，篡改即拒绝并在有编译器时安全重建、无编译器时报中文错误；命中不探测编译器也可运行）、`runner.py`（`run_script` 先 `detect_file`（等价 `core check`）再分发：Core-1 走 `_run_core1_script`，复用 `build_sandbox`/`_wait_with_limits`/CPU RLIMIT/内存 RSS 采样，墙钟/内存/CPU 超限或 `core.runtime.*` 正确归因；非 Core-1 记录 `core_check` 失败诊断并保留旧字节码热点路径；`native.py` 编译器探测支持 `KEEL_CC`/`CC`）、`report.py`（Core-1 专用 Markdown/终端摘要：已编译/已缓存/已重建/编译失败原因；非 Core-1 报告 `## Core-1 检查` 原因与修复提示）、`doctor.py`（新增 `core1_compiler` 检查项）。验证：`tests.test_m9_core_cli` 10/10；`tests.test_m7_platform` + `tests.test_m9_core_native` 19/19（1 skip）；全量 `/tmp/keel_m9_s5_full.log` 417 tests 中仅既有高负载计时用例 `test_m8_callchain...e2e_speedup_at_least_2x` 抖动失败（1.9306x < 2.0x），冷却后定向重跑通过（未改阈值）。记录 D062/F052。下一步：S6 Core-1 v0 数据扩展与基础外部边界（先写 `tests/test_m9_core_data.py` 红测）。
- 2026-12-26：**S5 CI 实机**：实现提交 `dbae4c0` + 文档提交 `51361b1` 推送 `main`；run `51953203698` attempt 1 Ubuntu 3 项与 macOS 3.13/3.14 success，macOS 3.12 排队超时取消；attempt 2 重跑后六矩阵（macOS/Ubuntu × Python 3.12/3.13/3.14）全部 success。下一步：S6 Core-1 v0 数据扩展与基础外部边界。
- 2026-12-26：**S6 完成**。红测 `36ac706`（`tests/test_m9_core_data.py` 12 tests：record 值语义/嵌套字段三方对照、record 非法声明与类型错误中文诊断、enum/Result/Option + 穷尽 match 三方对照、缺失/重复/未知变体/未定上下文诊断、未知 tag 运行时 `invalid_tag`、普通函数调用 extern 拒绝、`print_*/input_*` 边界与输入错误、优化器保持 extern 顺序、规范同步、结构化 record 基准 vs clang C ≥0.85x）。实现 `corelang/typerep.py` 共享类型表示；`syntax.py`/`typecheck.py` 扩展 record/enum/Result/Option/受限 match/字段/边界 extern 语法语义门禁（新增 13 个 `core.type.*` 语义码 + 2 个运行时码）并修复属性调用诊断；`ir.py`/`ir_build.py` 新增声明表与 `record_new/field_get/field_set/variant_new/variant_tag/variant_get/extern/fail` 及 match 分支 copy 合并；`interp.py` 实现复合值深拷贝与 stdin 注入；`codegen_c.py` 新增 `_TypeEnv`（固定 struct/tagged union/Result/Option typedef、新指令与 extern/fail 代码生成）；`ir_range.py` 复合类型 top 与新指令保守处理；`native.py` `run_native` 支持 `input_text`；`docs/CORE1_SPEC.md` 同步。测试夹具修正：冻结 `Inst` 改用 `dataclasses.replace`；C 基准参考补 `floor_mod` 对齐 Core-1 floor `%`（未放宽门槛）。验证：`tests.test_m9_core_data` 12/12；`test_m9_core_spec + types + ir + native + cli + data` 57/57；全量 `/tmp/keel_m9_s6_full.log` 429 tests 中仅既有高负载计时用例 `test_m8_pipeline.IoBatchPipelineTests.test_io_batch_workload_end_to_end_speedup` 抖动失败（1.928x < 2.0x），冷却定向重跑 `/tmp/keel_m9_s6_rerun.log` 通过（未改阈值）。记录 D063/F053。下一步：提交实现并推送验证 CI 六矩阵，然后进入 S7 Agent Core-1 工作流与旧 Python 热函数迁移原型（先写 `tests/test_m9_core_agent.py` 红测）。
- 2026-12-26：**S6 CI 实机**：实现提交 `f1279e8` + 文档提交 `9439d44` 推送 `main`；run `51959778015` 六矩阵（macOS/Ubuntu × Python 3.12/3.13/3.14）全部 success（macOS 多次排队超时，按既有流程 `gh run rerun --failed` 补跑直至全绿，未改任何测试或阈值）。下一步：S7 Agent Core-1 工作流与旧 Python 热函数迁移原型（先写 `tests/test_m9_core_agent.py` 红测）。
- 2026-12-26：**S7 完成**。红测 `7e8e3fd`（`tests/test_m9_core_agent.py` 9 tests）。新增 `corelang/agent_gate.py`（只输出 Core-1 提示词、`validate_agent_output` 纯函数门禁=check_source+build_ir、中文诊断、PROMPT_SUMMARY/optimize_guidance）；新增 `corelang/migrate.py` 与 `keel core migrate FILE --function NAME [--json] [--out DIR] [--apply]`：支持 5 类纯计算函数（标量循环、数组循环、条件聚合、纯递归、record 构造/字段聚合）三方对照，其余写法逐条中文原因且 candidate=None/不改源文件；`--apply` 要求 git 仓库+HEAD+已跟踪干净+`agent.validate_proposal`，写 backup/diff 并原子替换；optimize 提示词/报告/optimize.md 加入 Core-1 引导；SKILL.md 记录门禁与迁移。测试夹具修正 git 临时目录唯一化（不放宽断言）。验证：`tests.test_m9_core_agent` 9/9；M7/M8/M9 定向 89/89；全量 `/tmp/keel_m9_s7_full.log` 438 tests OK（skipped=2，312.763s）；实测 `sum_linear(50000000)` Python 0.8209s vs Core-1 原生 0.0168s（48.8x）。记录 D064/F054。下一步：提交推送并验证 CI 六矩阵，随后 M9-S8 语料/基准/CI 六矩阵/v0.19.0 发布收尾。
- 2026-12-26：**S7 CI 实机**：`e8f213a` + `b512b44` 推送 `main`，run `51969085805` 六矩阵全部 success。S7 验收通过，下一步 S8。


## 执行记录：S8（完成）

- 红测 `tests/test_m9_release.py`（commit `46818f4`）先提交并确认失败；实现语料 26 合法/47 非法 + `bench/core` 7 项基准（5 项 S4 + record/enum 结构化）+ runner/gate + `ci_core1.py`；CI 六矩阵新增 Core-1 语料、真实 C 编译冒烟与基准门禁；版本统一 `0.19.0`；README/ARCHITECTURE/CORE1_SPEC/DECISIONS D065/findings F055/progress/task_plan/RELEASE_v0.19.0 同步。夹具对齐：enum C 参考 `%.1f` 输出对齐 `6375000.0`，未改 expected/门槛。发布实测与 CI 结果见 `docs/RELEASE_v0.19.0.md`：全量 447 tests OK；CI run `51975717550` 六矩阵 success；tag `v0.19.0` + GitHub Release + PyPI `keel-rt 0.19.0` 已发布。
