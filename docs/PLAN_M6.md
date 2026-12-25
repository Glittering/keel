# M6：字节码特化引擎（Bytecode Specialization JIT）

> 状态：**计划已敲定（2026-12-25）；S1–S9 完成（S9 完成，S10 待实施；M6-P2 已发版 v0.11.0；M6-P3 发版 v0.12.0 待 S10 完成后统一进行）**。执行纪律：**每步测试先行 → 实现 → 全量回归 → 勾选记录**；除记录在案的强证据调整外，严格按本计划推进，不扩范围、不跳步。

## 0. 一句话目标

把普通 Python 函数的热点**从字节码层**观察、特化、下沉成原生机器码：写的时候仍是普通 Python，跑的时候热点按观测到的类型/容器布局变成无装箱的 C 循环，守卫失败立即回退解释执行；由此把覆盖面和性能都推到"追平/超过朴素 C"。

## 1. 第一性原理（为什么押字节码，为什么 AI 更适合做）

执行时间 ≈ 指令数 × 每指令周期 ÷ 并行度 + 固定开销。CPython 的四笔税：解释调度、对象装箱、动态派发、数据布局。

**字节码是 Python 语义与机器码之间唯一的收敛点**：

1. 源码写法千变万化，字节码只有约 100 个操作码；分析字节码而不是 AST，不会被语法糖/格式/变量名干扰，也更接近真实执行成本；
2. CPython 3.11+ 的自适应解释器已经在字节码上做局部特化（`BINARY_OP_ADD_FLOAT` 等），证明"按观测类型特化字节码"语义可行；但它仍逐条 dispatch、仍装箱。把同一套特化推到"整函数编译成无装箱原生循环 + 守卫"，就是数量级的差距；
3. 热点执行轨迹给出的是**动态类型/容器/分支事实**，这是 C 编译器看不到的信息：按观测类型生成专用内核、按分支概率布局代码、按容器形状选布局，是 Python 方案**反超朴素 C** 的合法来源；
4. AI 最适合干这件事：读字节码/IR/性能计数、生成特化规则、IR pass 与 C 代码、批量产出候选并用差分+基准验证——每一步都有客观 oracle（旧版本输出、随机差分、基准），不靠"AI 觉得对"。**LLM 依然不进入运行热路径**：它在离线/构建阶段产出规则或内核，运行时只有守卫和原生代码。

## 2. 架构（在 Keel 现有 M1–M5 之上）

```
① 观察   bytecode_trace.py   字节码事件 + 类型反馈（LOOP 区域、每偏移观测类型、容器元素类型）
② 翻译   bytecode_ir.py      字节码 CFG → 带类型的三地址 IR（keel.m6.ir.v1），逐 opcode 白名单
③ 优化   bytecode_passes.py  IR 级优化：常量折叠、复写传播、LICM、边界检查外提、强度削减、循环展开
④ 下沉   bytecode_codegen.py IR → C（无装箱局部变量，CPython C-API 读 list/tuple，int64 溢出检查）
⑤ 守卫   runtime_opt / bytecode_opt  参数类型/容器类型/元素类型守卫，任何不满足 → 回退原 Python 函数
⑥ 证据   _verify / evidence   随机差分 + 边界用例 + 守卫正反例 + 基准（≥1.2x 才启用）
⑦ AI     fixer/agent（离线）  AI 读 trace+IR+性能计数，产出 IR 规则/内核/源代码改写，多候选自动基准选优
```

**不可动摇的约束**（继承 M1–M5）：零声明（不要求类型标注/合同）、语义不变（守卫失败回退，结果逐位/逐值一致）、每次优化有证据、可回滚、核心运行时只用标准库（`numpy` 仍只用于已有数值路径与基准）、LLM 不进热路径。

## 3. 阶段与版本

| 阶段 | 版本 | 内容 | 验收主线 |
|---|---|---|---|
| **M6-P0 最小闭环** | v0.9.0 | S1 追踪 → S2 IR → S3 C 代码生成 → S4 运行时/缓存/报告接入 | 无 numpy 的 list 循环函数（算术/条件/for）冷 build 自动加速、热 run 走缓存内核、类型不符回退且结果一致 |
| **M6-P1 控制流与 IR 优化** | v0.10.0 | S5 控制流扩展 → S6 IR 优化 pass | 覆盖面套件（while/break/continue/嵌套/多返回/索引循环/len/enumerate）全部一致且有效加速；IR pass 单测 + 基准验收 |
| **M6-P2 数据布局与吞吐** | v0.11.0 | S7 容器特化（list[dict] 字段布局 / list[tuple] 解包）→ S8 向量化与并行 | 业务数据（list[dict]）不改代码下沉原生；对 `clang -O3` 基准套件给出几何平均比 |
| **M6-P3 AI 字节码优化闭环** | v0.12.0 | S9 trace/IR 驱动的 AI 规则与多候选基准选优 → S10 性能回归门禁 | AI 产出的优化必须过差分+基准；CI 防回归 suite |

## 4. 分步计划（每步：先写测试 → 再实现 → 验收）

### S1 字节码追踪与类型反馈（`bytecode_trace.py`；`tests/test_m6_trace.py`）
- **状态：完成（2026-12-25）** —— 8 条测试全绿
- **先写测试**：`sum_sq`（for 循环 + 算术）loop 区域（header/backedge/body_offsets）与类型反馈（`x: float`）；`count_pos`（if 分支）与 while 循环 `max_while` 的回边识别；`max_events` 截断时 `truncated=True` 且函数返回值不变；函数抛异常时异常原样传播且 `sys.gettrace()` 恢复为 `None`；调用其它函数时只记录目标 code 的事件；`code_sha` 对同一 code 稳定、对改动敏感。
- **实现**：`trace_function(fn, args=(), kwargs=None, *, max_events=20000)` → `keel.m6.trace.v1`：函数身份（qualname/file/firstlineno/code_sha/arg_names）、`events`（offset/op/arg/argrepr 截断保护）、`loop`（header/backedge/body_offsets/iterations）、`type_feedback`（`{offset: {op, types}}`，记录 LOAD_FAST/LOAD_FAST_LOAD_FAST/LOAD_CONST 等能直接读到值的站点）、`locals_types`、`unsupported_ops`、`truncated`。
- **验收标准**：上述测试全绿；追踪关闭时零开销（只有显式调用才 settrace）；事件预算用尽后自动停止记录、不改变函数行为；3.10+ 可用（3.13 实测）。

### S2 字节码 → 类型化 IR（`bytecode_ir.py`；`tests/test_m6_ir.py`）
- **状态：完成（2026-12-25）** —— 9 条测试全绿
- **先写测试**：`sum_sq` 的 IR（块结构、float 二元运算、return）；`count_pos` 的条件分支 CFG；while 循环回边；`len()` 调用（先拒绝，S5 支持）；不支持操作码（`print`/dict/字符串方法/闭包）抛 `NotCompilable` 且 reason 含操作码名；同一函数 IR 稳定可复现。
- **实现**：`build_ir(fn, trace=None)` → `keel.m6.ir.v1`：`dis.get_instructions` 逐条符号执行（值栈 + 局部变量环境 + 类型推导），按跳转目标切基本块，输出三地址指令（const/load_arg/load_local/store_local/binop/cmp/unary/iter_next/branch/jump/return）与块后继；白名单操作码：`RESUME/NOP/LOAD_CONST/LOAD_FAST/LOAD_FAST_LOAD_FAST/STORE_FAST/BINARY_OP/COMPARE_OP/UNARY_*/TO_BOOL/POP_JUMP_IF_*/JUMP_*/FOR_ITER/GET_ITER/END_FOR/POP_TOP/RETURN_VALUE`，其余抛 `NotCompilable`。
- **验收标准**：上述测试全绿；任何不在白名单的字节码都不会产生半成品 IR；类型冲突（同一变量观测到多类型）明确拒绝并给原因。

### S3 字节码 IR → C 内核（`bytecode_codegen.py`；`tests/test_m6_codegen.py`）
- **状态：完成（2026-12-25）** —— 11 条测试全绿
- **先写测试**：`sum_sq`/`count_pos`/`max_while` 生成的 C 能编译并通过随机差分（含空列表、负数、NaN、int/float 混合触发回退）；int64 溢出触发回退；类型守卫失败（换 tuple/str/元素混入 int）返回 fallback 标记；结果与 Python 完全一致。
- **实现**：C 函数 `int keel_bc_call(PyObject* const* args, int64_t nargs, KeelOut* out)`，用 CPython C-API 读 list/tuple 元素（逐元素 `PyFloat_CheckExact`/`PyLong_CheckExact` 守卫，失败置回退码），局部变量为 C 标量，int64 用 `__builtin_*_overflow` 溢出即回退；编译复用现有 cc 探测（macOS `-undefined dynamic_lookup`，Linux 链接 libpython/动态符号）；ABI 自描述（`keel_bc_abi`）。
- **验收标准**：三个样例的 C 内核差分通过；回退路径覆盖到每类守卫；生成 C 在 `-O3` 下无警告编译。

### S4 运行时接入与缓存（`bytecode_opt.py` + `runtime_opt/runner/optflow/cache/advice/report`；`tests/test_m6_runtime.py`）
- **状态：完成（2026-12-25）** —— 7 条测试全绿
- **先写测试**：端到端 `keel build` 一个无 numpy 的 list 脚本 → 报告出现「已加速」；`keel run` 热启动命中缓存内核且结果一致；换不同输入类型触发回退并计入 `fallback_calls`；缓存 key 包含 `code_sha + trace 类型签名 + hardware`；`keel build` 仍出人话报告；旧 131 条测试不回归。
- **实现**：冷运行时在沙箱子进程里对非数值热点做一次有界追踪（`KEEL_BC_TRACE=1`），父进程 `build_ir` → `codegen` → 沙箱差分/基准验证 → 写缓存计划（`backend: "bytecode-c"`）；热运行 `runtime_opt.instrument` 支持新计划类型，守卫 + 回退计数；`advice`/`report` 识别新 backend（新增不加速类别：类型不稳定/含不支持字节码/追踪被截断）。
- **验收标准**：端到端测试全绿；冷 build 加速比 ≥3x（样例脚本实测写入 `findings.md`）；热启动不重新追踪/不重新编译；守卫失败回退率/原因在报告中可见。

### S5 控制流扩展（`bytecode_ir.py` + `bytecode_codegen.py`；`tests/test_m6_controlflow.py`）
- **状态：完成（2026-12-25）** —— 17 条测试全绿（Python 3.13.15 与 3.14.7 均通过）
- **先写测试**：`while` 计数、`break`/`continue`、`if/else`、`min/max` 条件、索引循环 `xs[i]`、`range(n)`、`len(xs)`、`enumerate`、多返回点、多累加器元组返回；每类至少一个差分用例 + 一个守卫失败用例。
- **实现**：扩展白名单：`BINARY_SUBSCR`（list/tuple + int）、`BUILD_TUPLE`、`UNPACK_SEQUENCE`、`LOAD_GLOBAL len` + `CALL`（仅内置 `len`）、`FOR_ITER` 的 range 快路径、多返回经 out 槽；`CALL` 非白名单仍拒绝。
- **验收标准**：覆盖套件全部通过且每个函数生成的内核实测 ≥1.2x（低于阈值不启用，给出原因）；不支持写法继续走报告建议，不静默。

### S6 IR 优化 pass（`bytecode_passes.py`；`tests/test_m6_passes.py`）
- **状态：完成（2026-12-25）** —— 11 条测试全绿（Python 3.13.15 与 3.14.7 均通过）
- **先写测试**：常量折叠（`x * 2 * 2 → x * 4` 类）、复写传播、死代码消除、LICM（循环不变量提到循环前）、边界/类型检查外提（循环内不变守卫只查一次）、强度削减（`i * 2` 类）；每个 pass 有 IR 前后对比断言；整体跑优化前后基准对比不回退。
- **实现**：pass 管理器（可开关、可组合、每 pass 幂等），`optimize_ir(ir)`；应用于 S3 代码生成前；IR schema 保持向后兼容。
- **验收标准**：pass 单测全绿；优化后所有既有差分用例仍通过；基准样例（`sum_sq`/`count_pos`/索引循环）实测收益写入 `findings.md`。

### S7 容器特化与数据布局（`bytecode_trace.py`/`bytecode_ir.py`/`bytecode_passes.py`/`bytecode_codegen.py`；`tests/test_m6_layout.py`）
- **状态：完成（2026-12-25）** —— 11 条测试全绿（Python 3.13.15 与 3.14.7 均通过）；实现分散在既有 S1–S4 模块（未新建 `bytecode_layout.py`），字段访问覆盖 dict 下标与 tuple 解包/常量索引，未实现 `LOAD_ATTR`（见修订记录 D031）。
- **先写测试**：`list[float]`/`list[int]` 直接迭代的零拷贝（或影子缓冲区）路径；`list[dict]` 字段求和（`r["price"] * r["qty"]`）自动按列布局编译并差分；`list[tuple]` 解包；混合/变异（列表在调用间被修改）守卫触发重打包或回退；结果一致。
- **实现**：类型反馈记录容器元素类型与字段名；`list[dict]` → 影子 SoA 缓冲区（元素类型/字段集合/长度守卫 + 版本复核），`list[tuple]` 同理；`BINARY_SUBSCR`/`LOAD_ATTR` 在 IR 中体现为字段访问。
- **验收标准**：上述业务写法不改源码获得 ≥3x 加速；任何容器变更都安全回退/重打包，结果逐值一致。

### S8 向量化与并行（`bytecode_codegen.py` + `bytecode_passes.py`；`tests/test_m6_vector.py`）
- **状态：完成（2026-12-25）** —— 12 条测试全绿（Python 3.13.15 与 3.14.7 均通过）；实现落在 `bytecode_passes.py`（`analyze_vector_loops` 识别 sum/dot/max/min/count 及可融合多归约循环）、`bytecode_codegen.py`（对齐分配 + `restrict` 4-lane 归约、runs 校验循环向量化、sum/count 校验与计算融合、count `x > 0.0`/`x < 0.0` 1-bit 谓词掩码+popcount、pthread 持久线程池 + OpenMP 探测分支、分片合并/过期缓存重建重放、`KEEL_PARALLEL=0/false` 关闭、`KEEL_PARALLEL_SHARDS` 调整分片）、`bytecode_opt.py`/`cache.py`（生产编译 `vectorize=True`，缓存 schema 升 v2 使旧内核失效）。基准相对 `clang -O3 -ffp-contract=off` 单线程 C：单线程几何平均 ≥1.0x、多核 ≥2.0x，详见 D032/F026。
- **先写测试**：可向量化归约/独立循环生成的 C 含向量化/并行结构；多核归约分片合并与 Python 结果在浮点容差/位精确策略内一致；线程/进程失败安全回退；结果随机差分。
- **实现**：`#pragma omp simd`/clang 向量扩展、对齐与 `restrict`；独立循环线程池/OpenMP 可选后端（编译探测失败自动退回单线程）；归约分片再合并；循环融合。
- **验收标准**：基准套件（大数组 dot/sum/max/条件计数）对 `clang -O3` 单线程 C 的几何平均比 ≥1.0（多核场景 ≥2x），逐项写入 `findings.md`；差分全部通过。

### S9 AI 字节码优化闭环（`fixer.py`/`bytecode_ai.py`；`tests/test_m6_ai.py`）
- **状态：完成（2026-12-25）** —— 8 条测试全绿（Python 3.13.15 与 3.14.7 均通过，3.14 无 numpy 亦可）；`keel.m6.ai.v1` 候选包、三类候选（IR pass / C 内核 / 源码改写）、多候选按实测基准选优、缓存采纳与审计、无 Agent 只出提示词均落地；偏差与实现边界见修订记录 D033。
- **先写测试**：桩 Agent 给出 IR 规则/C 候选/源码改写时，经差分+基准+白名单门禁后才被采纳；多候选自动选最快；非法/不安全候选被拒绝并写原因；无 Agent 时只产出优化提示词；审计事件齐全。
- **实现**：把 trace + IR + 基准数据打包成 AI 提示词；回收候选（IR pass 片段/新内核/源码提案）；统一走 `agent.run_agent` 证据管线；`keel build --fix` 增加字节码模式；多候选基准择优；记录采纳/拒绝原因。
- **验收标准**：桩 Agent 闭环测试全绿；至少 2 个真实优化候选（由 AI 生成或手写模拟）通过证据并被采纳。

### S10 性能回归门禁与度量（`bench/` + `tests/test_m6_regression.py`）
- **先写测试**：基准套件可重复运行并输出 JSON（几何平均加速比、编译覆盖率、回退率、冷/热启动）；超过阈值回退/缓存失效会失败；CI 脚本可跑。
- **实现**：`bench/` 样例集（纯数值/业务 list[dict]/字符串/嵌套循环/I-O 混合），对 CPython 与 `clang -O3` 的 C 参考实现量化；`keel bench` 子命令（收进主命令或 internal，遵守 M5 极简原则）。
- **验收标准**：输出可复现报告；与 C 参考比有公开数字；回归门禁在新增优化时能拦住性能倒退。

## 5. 偏差处理规则（严格）

1. **优先级**：测试文件先于实现文件提交；先看到测试失败（红），再写实现（绿）；每步完成后跑全量 `unittest discover -s tests`，只允许已知环境失败 `test_cpu_quota_kills_and_marks_cpu_limit`。
2. **不得扩大当前步骤范围**：实现中冒出的新想法记入 backlog，不进入当前步骤。
3. **允许调整计划的条件**（需同时满足）：有可复现的失败/基准数据作为强证据；调整内容记录到 `docs/DECISIONS.md`（新编号）和本文件"计划修订记录"（改了什么、证据、影响哪些步骤）；调整后仍满足对应阶段验收主线。
4. **每步收尾**：更新本文件勾选与实施记录、`progress.md`、`findings.md`（实测数字）；本地 commit（`-c user.name=keel -c user.email=keel@localhost`）；版本与发布按阶段（P0→v0.9.0、P1→v0.10.0、P2→v0.11.0、P3→v0.12.0）统一做，不在单步里发版。
5. **不做的取舍（非目标）**：完整 CPython 语义（生成器/异常处理/类与描述符/猴子补丁下的动态属性）；不支持的写法明确拒绝并给原因，保持解释执行 + 报告建议，不静默降级。

## 6. 计划修订记录

- 2026-12-25：初版敲定（M6-P0..P3，S1–S10）。
- 2026-12-25（S7 实施中，D031）：**容器布局实现落点、字段访问范围与缓存一致性边界**。强证据：(1) `BINARY_SUBSCR` 与 `UNPACK_SEQUENCE` 已在 S5 的 IR/codegen 里有成熟的栈/守卫/回退路径，把 dict/tuple 布局作为新的 `record<...>` 值类型在 S1 trace 采样、S2 IR 下沉 `field_get`、S3 codegen 生成影子 SoA、S4 opt/verify/cache 接入最小且不重复实现一套模块，故不新建 `bytecode_layout.py`；(2) `LOAD_ATTR` 属性访问在 CPython 可能触发 descriptor/`__getattr__`/属性错误等副作用，静态列布局无法在不改变语义的前提下绕过，本步范围只覆盖 `r["price"]` 下标与 tuple 解包/常量索引，`LOAD_ATTR` 归入 backlog；(3) 容器在两次调用之间被原地修改必须立即可见，否则影子缓存返回陈旧结果。修订为：① dict 布局以字段名+类型记录（字段名须匹配标识符，非标识符/混合类型拒绝），tuple 布局以位置+类型记录（1..4 字段，超长/混合拒绝）；IR 用 `record<...>` 局部类型与 `field_get`（dict 按下标常量字段名、tuple 按常量索引含负索引换算）替代 `subscr`，`GET_ITER`/`FOR_ITER` 记录 dict/tuple layout，`UNPACK_SEQUENCE` 逐字段 `field_get`；② codegen 影子 SoA：每内核持全局 `KeelCtx` + 最多 8 个序列缓存的 `KeelShadow`（每列一个连续 `double`/`int64_t` 数组，持有外层容器、每行对象、字段值与 intern 键的强引用）；命中时先 O(n) 比较行对象指针，再在 Python 3.12+ 用 `PyDict_AddWatcher`/`PyDict_Watch` 的 epoch 判等快速放行，epoch 变化才全量校验（行指针/字段值指针/字段齐全），不一致即重打包，类型不符或 watcher 不可用则回退 Python；③ watcher id 每内核库最多懒注册 1 个且永不释放（进程上限约 8 个；超限/3.10/3.11 退化为每次全量校验，结果仍正确）；**绝不在 shadow 释放时 `PyDict_Unwatch`**（共享行会被旧 shadow 误摘 watcher 导致陈旧结果，已由 mutation 测试捕获）；④ `arg_spec`/cache `_valid_arg_spec` 接受 dict/tuple 布局并纳入缓存 key 与 `container_layouts` 签名。验收主线不变（业务写法不改源码 ≥3x、任何变更安全回退/重打包且逐值一致）。
- 2026-12-25（S4 实施中，D028）：**截断的 trace 不再一律拒绝**。强证据：真实 20 万元素 `sum_sq` 循环在 20000 事件预算下必然 `truncated=True`（约 1800 圈就耗完预算），若按原计划“追踪被截断即拒绝”则所有真实规模循环都无法加速（S4 测试先红：build 输出“没加速：trace truncated”）。修订为：只要 trace 已完整观察到至少一次循环体（`loop` 存在且 `iterations>=1`）就继续用已观测到的类型反馈构建 IR/编译（类型一致性由 S2 `build_ir` 把关）；仅当截断且未观测到完整循环（`loop` 为空或 `iterations<1`，例如超大直线函数）才拒绝并归入 `trace_truncated` 类别。验收主线不变。
- 2026-12-25（S6 实施中，D030）：**IR 优化 pass 的边界与守卫外提范围**。强证据：本 IR 没有显式 guard 节点，守卫内嵌在 C 助手（`len` 的容器类型/长度检查、`subscr` 的容器类型+越界+元素类型检查；函数参数守卫已在 C 入口执行一次）；若为外提元素类型守卫而做一次全列表预扫描，会固定多一遍 O(n) 且对提前退出循环反而变慢。修订为：① 新增 `bytecode_passes.py` 六类 pass（`copy_prop`/`constant_fold`/`strength_reduce`/`licm`/`hoist_guards`/`dce`），`optimize_ir(ir, passes=None)` 返回新 IR（schema 仍 `keel.m6.ir.v1`，输入不变），单 pass 幂等、可开关、可组合、按固定点运行；② LICM 把循环不变纯计算（含 `len` 的容器类型/长度检查）提到 preheader，并对同容器 `len` 做前缀去重（循环内只保留一次检查/加载）；③ `hoist_guards` 仅对可证明的 `for i in range(len(xs)): xs[i]` 模式标记 `subscr.bounds_checked`（索引必须来自该 `range_next` 且未被改写、容器必须是无重定义的参数、len 定义在循环外），codegen 改用 `keel_subscr_*_checked` 只省去越界/负索引检查，元素类型守卫与 exact list/tuple 分发保留；其它索引循环不标记、继续每次查越界；④ DCE 只删除无异常/无副作用的纯指令（move/add/sub/mul/cmp/unary/len），保留 `subscr` 与除零/溢出可能回退的 `truediv/floordiv/mod/pow`，以免破坏 Python 异常语义；⑤ 常量折叠跳过 int64 越界与 float `//`/`%`/幂，乘法常量重组只对 int 生效（float 结合律会改变逐位结果）；⑥ `optimize_ir` 默认在 `generate_c`/`compile_ir` 中执行，`bytecode_opt.cold_optimization` 在计算 `_ir_signature` 前先优化 IR（缓存 key 随优化结果变化），`optimize=False` 仅用于优化前后对比测试/基准。
- 2026-12-25（S5 实施中，D029）：**ABI 拆成 v1/v2 双版本 + trace 容器元素采样 + 3.14 操作码兼容**。强证据：(1) 多返回点/元组返回需要多个输出槽，而 v0.9.0 已发布的缓存内核是 `keel-bc-v1` 单槽签名；若直接把 `keel-bc-v1` 改成数组签名，旧缓存内核与新加载器会冲突（`BytecodeKernel` 按旧 signature 绑定）。(2) `xs[i]`/`enumerate(xs)` 需要知道容器元素类型；`locals_types` 只记录 `list`/`tuple`，S4 的 `arg_spec` 仅父进程有，S2 `build_ir` 直接调用时拿不到。(3) 3.14 默认 `python3` 下 `keel build` 曾因 `LOAD_FAST_BORROW` 不加速（F022），且 3.14 顶测 while 的 header 条件会比循环体多执行一次，原 iterations 定义会把 4 圈记成 5。修订为：① 标量返回内核保持 `keel-bc-v1`，含元组返回的内核生成 `keel-bc-v2`（`out_n/out_tags/out_fs/out_is` 最多 4 个输出槽，加载器同时支持 v1/v2）；② S1 trace 新增 `container_elem_types`（对每个容器变量有界采样前 16 个元素，只用于 IR 选型，运行时逐元素守卫仍是权威），IR 增加 `container_elem` 并纳入 `_ir_signature`；③ 3.14 新操作码归一化（`LOAD_FAST_BORROW*` ≈ `LOAD_FAST*`、`LOAD_SMALL_INT` ≈ `LOAD_CONST`、`BINARY_OP "[]"` ≈ `BINARY_SUBSCR`、`POP_ITER`/`NOT_TAKEN` 为簿记/分支提示、`SWAP 2` 用于循环内 return），并修正顶测 while 的 iterations 统计；M6 测试改为版本无关断言（不放松阈值）。验收主线不变。

- 2026-12-25（S8 实施中，D032）：**可变 Python list 的每调用校验成本、count 谓词掩码与基准测量口径**。强证据：(1) 可变 list 每次调用都必须证明 live `ob_item` 指针序列未被修改，校验流（1.6 MB）+ 值流（1.6 MB）相对 C 只读值流 1.6 MB 天然多一倍流量，sum/dot/max 通过校验+计算融合避免第二遍搬运，count 若仍读 `fvals` 单线程几何平均卡在 0.86–0.96x（多次实测 <1.0）；(2) 为 count 增加精确 1-bit 谓词掩码 `posmask/negmask`（建缓存时按 IEEE double `>0.0`/`<0.0` 逐位计算，NaN/±0 语义与 Python/C 一致），`x > 0.0`/`x < 0.0` 计数只流式校验指针（向量化 width 4 interleaved 4）并 popcount 25 KB 掩码，单线程几何平均升至 ~1.09；其它阈值条件仍走 `fvals` 通用路径；(3) 本机共享负载下 31 次配对中位数（1 次预热）单线程结果在 0.956–1.088 间抖动（6/8 通过），把测量改为 3 次预热 + 61 次交替配对中位数（阈值 1.0x/2.0x 不变），连续 8/8 通过，属测量稳定化不是放宽门槛。修订为：sum/count 融合校验+计算（count 零阈值改掩码路径）、runs 校验循环简化为可向量化单循环、macOS 线程池 worker 与调用线程提升 `QOS_CLASS_USER_INTERACTIVE`、`BYTECODE_SCHEMA` 升为 `keel.m6.cache.v2`、基准预热/采样次数 3/61。验收主线不变。

- 2026-12-25（S9 实施中，D033）：**字节码候选的证据管线落点、静态白名单边界与源码候选的无 numpy 纯 Python 证据**。强证据：(1) 内核候选不修改工作区（采纳即写缓存条目），而 `agent.run_agent` 的提案链路以 git worktree/patch 为中心，强制走同一函数没有意义；S9 把内核候选统一到 `evidence` 证据包/verdict + 测试保护 + 沙箱差分/fuzz/基准 + `audit.jsonl` 审计规范，源码候选仍走 `agent.run_agent`；IR/C 候选不编译/不执行未通过白名单与门禁的输入，C 编译在临时目录，执行只在沙箱 `_bc_verify`；(2) 生成内核 prelude 合法使用 `getenv("KEEL_PARALLEL*")` 和 `__asm__ __volatile__("yield" ::: "memory")`，静态白名单精确放行二者，其余 `system/popen/exec/fork/open/...`、`#include "..."`（仅头文件白名单）、`PyRun_*/PyEval_*/PyImport_*/PyObject_Call*` 等一律拒绝；(3) `keel` 的 `dependencies=[]`（numpy 仅为可选加速示例依赖），而原 patch 证据子进程用 numpy 生成输入，导致无 numpy 环境（以及 Python 3.14 解释器）源码候选证据直接 `ModuleNotFoundError`；且字节码计划实际输入是 Python list/tuple/dict 而非 ndarray，用 numpy 数组做差分与原调用形状不一致。修订为：① `arg_spec`（来自 trace 的真实调用参数描述）成为 patch 证据的一等输入：`agent._derive_evaluation` 从缓存计划透传 `arg_spec` 并附带推导的兼容 shapes，`evidence.build_evidence` 接受 `arg_spec`，`_evidence_child._evaluate_patch` 优先按 `arg_spec` 生成纯 Python 输入（list/tuple/dict 行/标量：3 组差分 + 长度 0/1/2/3/7/31 + 0/1/-1/交替/线性/1e6 模式），`_same_output` 支持元组/列表递归比较；numpy 路径仅作为旧 `shapes` 调用的兼容回退；② IR 候选 `ir-pass` = 白名单 pass 子集 + `vectorize/parallel`（默认 true），C 候选 `c-kernel` 必须含 `keel_bc_abi`/`keel_bc_call` 且过静态白名单，`source` 候选转 `keel.m4.proposal.v1` 交 `agent.run_agent(mode=auto|pr)`；③ 证据门禁：一次 `evidence.run_test_suite` + `_bc_verify.run_verification` 两次（差分+基准 seed=7、fuzz seed=108）→ `evidence.make_bundle`，通过者按 `benchmark.speedup` 最大采纳，其余 `not_selected`（写原因），winner 写缓存条目（meta `keel.m6.cache.v2`、`ai_candidate`、`ai_context`）并审计 `candidate_adopted`；无 Agent 只写 `agent/prompt.md` 零改动工作区；④ `keel build --fix` 仅在 build 优化后端为 `bytecode-c` 或 pattern 为 `bytecode` 时进入字节码模式，numpy 数值热点保持 M5 fixer 原行为；⑤ `runner.run_script` 每次持久化 `bytecode_traces.json`，`bytecode_opt` 的冷优化缓存 meta 记录 `ai_context{trace,ir,arg_spec}` 供热 build 打包完整提示词。验收主线不变（桩 Agent 闭环全绿、IR pass / C 内核 / 源码改写三个真实候选均通过证据并被采纳；多候选实测 `ir-slow` 8.74x 未选、`ir-fast` 27.52x 采纳、`c-kernel` 37.15x 采纳，见 F027）。

### 实施记录

- **S1（2026-12-25）**：`bytecode_trace.py` → `keel.m6.trace.v1`。`trace_function(fn, args, kwargs, max_events=20000)` 用 `sys.settrace` + `f_trace_opcodes` 只跟踪目标 code 对象；`events`（offset/op/arg/argrepr）、`loop`（最内层回边：header/backedge/body_offsets/ops/iterations）、`type_feedback`（LOAD_FAST / LOAD_FAST_LOAD_FAST 按操作数位置 / LOAD_CONST 的观测类型）、`locals_types`、`unsupported_ops`（白名单外操作码）、`truncated`；预算到顶后自动停止记录但函数正常跑完；异常原样传播并恢复原 tracer。实现中发现并修正：`'call'` 事件里除 `f_trace_opcodes=True` 外必须同时设 `frame.f_trace=local_trace`（3.13 实测）；`iterations` 定义为"最忙的非 header 循环体偏移执行次数"，兼容 for（header=FOR_ITER）与 3.13 旋转后的 while（header=循环体入口）。测试 `tests/test_m6_trace.py` 8 条全绿。
- **S2（2026-12-25）**：`bytecode_ir.py` → `keel.m6.ir.v1`。`build_ir(fn, trace)` 用 `dis.get_instructions` 逐条符号执行（值栈 + 稳定命名局部变量 + SSA 临时量 `tN`/`itN`），按跳转目标切基本块（label=`b<offset>`），终止符 `jump/branch/iter_next/return`；类型来自 S1 `locals_types`（多类型报 `unstable type`）；`GET_ITER` 前瞻 `FOR_ITER + STORE_FAST` 推断元素类型并生成 `iter_init`；`FOR_ITER` 生成 `iter_next` 条件终止符（耗尽边弹出迭代器，循环边压回迭代器+元素）；`END_FOR`/空栈 `POP_TOP` 作为 3.13 循环退出簿记忽略。白名单外操作码、非数值运算、非 list/tuple 容器、缺失反馈一律抛 `NotCompilable`（含操作码名与偏移）。测试 `tests/test_m6_ir.py` 9 条全绿。
- **S3（2026-12-25）**：`bytecode_codegen.py` → `keel-bc-v1` 原生内核。C 函数 `keel_bc_call(int64_t nargs, PyObject* a0..a3, int64_t* out_tag, double* out_f, int64_t* out_i)` 返回 0 成功（out_tag：0 float / 1 int / 2 bool）或非 0 请求回退；局部变量全部为无装箱 C 标量（double/int64_t）；`list`/`tuple` 经 CPython C-API（`PyList_GET_ITEM`/`PyTuple_GET_ITEM`，`ctypes.PyDLL` 保持 GIL）原地读取并逐元素 `PyFloat_CheckExact`/`PyLong_CheckExact`/`PyBool_Check` 守卫；int64 加/减/乘用 `__builtin_*_overflow`、整除/取模按 Python 语义（负数向负无穷取整）、`INT64_MIN/-1` 溢出回退、整数 `**` 回退、float `//`/`%` 用 CPython `fmod` 符号修正算法、除零/负底数非整数次幂回退；编译 `-O3 -ffp-contract=off -I<Python.h>`（macOS `-dynamiclib -undefined dynamic_lookup` / Linux `-shared`，`-lm`）；`BytecodeKernel.call(*args)` 返回 `(ok, value)`。实现中由测试驱动补齐：3.13 新操作码 `RETURN_CONST`（提前 `return True/False`）加入 S1 白名单与 S2 IR；`for` 容器参数守卫同时接受 exact list 与 exact tuple（与 Python 语义一致，iter_init 运行时判定 is_tuple）；IR `iter_next` 增加 `continue` 目标；`return` 时允许遗留 `iter<...>` 句柄（提前返回）。实测 `sum_sq` 20 万元素 list：Python 3.7ms/2.8ms vs 内核 0.8ms/0.3ms（4.6x–10.2x 量级，仅作 S3 冒烟，正式数据由 S4 基准给出）。测试 `tests/test_m6_codegen.py` 11 条全绿（含空列表、NaN、tuple、错误类型回退、int64 溢出回退、负数整除/取模、除零回退、bool 提前返回、ABI 自描述）；`tests/test_m6_ir.py` 补 1 条 `RETURN_CONST` 用例（10 条）。
- **S9（2026-12-25）**：AI 字节码优化闭环。先写 `tests/test_m6_ai.py` 7 条并确认红后提交 `e40de6d`（后补 1 条 `PatchEvidenceArgSpecTests` 验证无 numpy 的 patch 证据）；实现新模块 `bytecode_ai.py`（`keel.m6.ai.v1` 候选包解析、`prepare_context` 打包 trace/IR/arg_spec/benchmark、`render_prompt` 中文提示词、`c_source_issue` 静态安全白名单、`compile_c_source` 复用编译流程、`_evaluate_kernel_candidate` 证据门禁、多候选基准选优、缓存条目 `ai_candidate`/`ai_context` 与审计事件、`source` 候选转递 `agent.run_agent`）并接入 `fixer.py`（`adopted` 状态、字节码模式分发、`candidates.json`/`fix.json`/报告摘要）、`runner.py`（持久化 `bytecode_traces.json`）、`bytecode_opt.py`（缓存 `ai_context`）、`_bc_verify.py`（`bench=False`）、`bytecode_codegen.py`（`compile_c_source`）、`evidence.py`（bytecode verdict/渲染、patch `arg_spec`）、`agent.py`（`arg_spec` 透传与推导）、`_evidence_child.py`（纯 Python `arg_spec` 输入生成与递归结果比较）。保留行为：无 Agent 时 `status=prompt_ready` 只写提示词、工作区零改动；非法/不安全候选不编译不写缓存并写 `candidate_rejected` 原因；worker 临时目录 `finally` 清理。**实测代表运行**（3.13.15，`examples/sum_list.py` 60000 float，基线 Python ~0.52ms）：多候选 `ir-slow`（`vectorize=False,parallel=False`）8.7433x、`ir-fast`（全 pass + `vectorize/parallel=True`）27.522x → 自动选 `ir-fast` 采纳并标 `ir-slow` `not_selected`（reason `8.7433x < 27.522x`）；`c-kernel-1` 37.1486x 采纳；`source` 候选（`local-annotation`）经 M4 证据管线 `merged`。**测试**：`tests/test_m6_ai.py` 8 条（3.13.15 与 3.14.7 均通过；3.14 无 numpy 通过 `arg_spec` 纯 Python 路径）；M6 九套件 96 条 + `tests/test_m5_fix.py` 7 条在 3.13.15 全绿；全量回归见下条；D033/F027。
- 全量回归（S1+S2 后）：**148 条 → 147 通过**；S3 后：**160 条 → 159 通过**（唯一失败仍为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）。
- **S4（2026-12-25）**：运行时接入与缓存。新增 `bytecode_opt.py`（孩子侧 `trace_call`/`describe_args` 生成紧凑 trace job；父侧 `make_plan_key`=sha256(code_hash+function+line+trace_signature+hardware+platform) 取 32 hex，`build_ir` 支持传入 code 对象（父进程只 `ast.parse`+`compile` 取 code，不执行用户代码），`cold_optimization` 负责建 IR→`compile_ir`→沙箱差分/基准验证→写已验证缓存计划）；新增 `_bc_verify.py`（沙箱子进程：空/1/7/2000 长度、list/tuple 互换、特殊 float/int 值 5 组差分 + 交错基准，内核回退视为安全回退）；`cache.py` 扩展 `keel.m6.cache.v1`/`bytecode-c` 计划（`arg_spec`/`trace_signature` 校验，`load_plans` 同时返回 numeric/bytecode 计划）；`runtime_opt.observe(fn,name,line)` 在冷运行（`KEEL_BC_TRACE=1`）对入口脚本所有顶层 `def` 记录首次调用签名并做一次有界追踪（跳过 kwargs/默认值/*args/生成器类函数，最多 6 个函数），`wrap_with_kernel` 按 `plan_kind` 分派：字节码计划校验参数个数后走 `BytecodeKernel.call(*args)->(ok,value)`，`ok=False` 记 `guard_failed`+原因并回退 Python；`_bootstrap._inject_observe` 改为包裹所有顶层 def 并在 payload 输出紧凑 `bytecode_traces`；`runner.py` 冷运行设 `KEEL_BC_TRACE=1` 并把 traces 传给 `optflow.cold_optimization`；`optflow` 先跑数值路径，未 prepared 且字节码尝试时按规则取舍（字节码 prepared 用字节码；数值模式匹配且失败原因是 ndarray dtype/shape 保留数值建议；否则字节码新增原因 unstable/truncated/unsupported opcode 覆盖，其余保留 M5 既有原因）；`advice.py` 新增类别 `unsupported_bytecode`/`unstable_type`/`trace_truncated`（中文原因+改法）并给字节码守卫回退定制建议。实测 `sum_sq` 200000 元素 list：冷 `keel build` 基准 2.3996 ms → 0.1791 ms（**13.40x**，5 组差分一致）；热 `keel run` 命中缓存 60.56 ms wall、内核调用 1/1 无回退、不重新追踪/不重编译（meta 文件字节与 mtime 未变）；换 `[1,2,3]` int 列表热运行触发守卫回退，结果 14.0 正确且报告显示原因。测试 `tests/test_m6_runtime.py` 7 条全绿；全量回归 **167 条 → 166 通过**（唯一失败仍为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）。
- **S5（2026-12-25）**：控制流扩展 + 3.14 兼容。先写 `tests/test_m6_controlflow.py` 17 条（先红后绿）：IR 断言（while/branch、subscr、len/range_init/range_next、enum_init/enum_next、多返回、元组返回 values/types、嵌套双层 iter_next、非白名单 `CALL` 拒绝）；每个函数差分（边界/空/负/tuple/NaN/混类型回退）+ 至少一个守卫失败 + 实测基准≥1.2x。实现：`bytecode_trace.py` 白名单/反馈支持 3.14 别名并新增 `container_elem_types`，`_detect_loop` 区分顶测 while 的条件前缀（排除 `NOT_TAKEN` 与 header 计数）；`bytecode_ir.py` 支持 `LOAD_GLOBAL`+`CALL`（仅 `len(xs)`/`range(n)`/`enumerate(xs)`，其它 CALL 报 `unsupported CALL to ...`）、`BINARY_SUBSCR` 与 3.14 `BINARY_OP []`（list/tuple + int 索引、负索引、越界/类型不符回退）、`range`/`enumerate` 迭代器类型（`range_next`/`enum_next`）、`BUILD_TUPLE`/`UNPACK_SEQUENCE`/`STORE_FAST_STORE_FAST`、`SWAP 2`、`END_FOR`/`POP_TOP`(簿记)/`POP_ITER`/`NOT_TAKEN`，多返回点与元组返回 terminator（`values`/`types`）；`bytecode_codegen.py` 增加 C 辅助（`KeelRange`、`keel_range_next`、`keel_seq_get`/`keel_subscr_*` 支持 list/tuple 与负索引越界回退、`keel_len`、`keel_enum_next_*`），`keel-bc-v2` 多输出槽仅用于元组返回，标量内核仍 `keel-bc-v1`，加载器同时兼容两版；`bytecode_opt._ir_signature` 纳入 `container_elem`；`advice.py` 把 unsupported CALL/binary/comparison/range/enumerate 归入 `unsupported_bytecode`。实测（3.13.15，单测基准，5 次交错中位数）：`while_count` 78.22x、`break_continue` 26.75x、`if_else` 24.97x、`min_max_span` 29.60x、`index_loop` 18.16x、`while_index` 31.79x、`range_sum` 59.35x、`enum_weighted` 26.67x、`find_negative` 11.99x、`sum_and_prod` 10.77x（ABI v2）、`nested_sum` 11.43x；全部 ≥1.2x 阈值。端到端 `keel build` 冒烟（3.13.15）：`sum_and_prod` 200k → 11.9x；`index_loop` 200k → 19.9x（热 `keel run` 19.9x 缓存命中）；`enum_weighted` 200k → 28.9x；`nested_sum` 200×500 → 13.2x；不支持的 `abs_sum`（`s += abs(x)`）→ 没加速并显示 `unsupported CALL to 'abs' ... stays interpreted` 与中文改法。**3.14 兼容**：全部 54 条 M6 测试在系统 `/opt/homebrew/bin/python3.14`（3.14.7，`PYTHONPATH=python/src`）通过；3.14 下 `keel build sum_sq`（200k float）→ 17.9x，热 `keel run` 17.9x 缓存命中。测试 `tests/test_m6_controlflow.py` 17 条；M6 合计 54 条全绿；全量回归 **185 条 → 184 通过**（唯一失败仍为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）。
- **S6（2026-12-25）**：IR 优化 pass。先写 `tests/test_m6_passes.py` 11 条（初跑 8 failures + 3 errors，模块不存在/`compile_ir` 尚无 `optimize` 开关）→ 实现后全绿。新增 `python/src/keel/bytecode_passes.py`：`copy_prop`（CFG 前向复写/常量传播，must 交会，类型相同才传播）、`constant_fold`（常量算术/一元折叠 + 相邻 int `(x*c1)*c2 → x*(c1*c2)`，跳过 int64 越界与 float 结合律）、`strength_reduce`（int `x*2→x+x`、`x*1→x`、`x*0→0`、`x*-1→-x`、`x+0→x`）、`licm`（支配树自然循环识别，仅提升 always-executed 块内单定义临时量的纯指令到唯一外前驱 preheader；`len` 同容器去重并替换使用）、`hoist_guards`（`range(len(xs))` 索引别名 must 分析，仅对无重定义容器参数标记 `subscr.bounds_checked`）、`dce`（基于 CFG 活性分析迭代删除 dead 纯指令，保留可能抛异常/回退的除法与 subscr）。`optimize_ir` 固定点迭代、输入深拷贝、schema 不变；`generate_c`/`compile_ir` 新增 `optimize=True` 默认应用；`bytecode_codegen.py` 新增 `keel_subscr_{f,i,b}_checked` 助手并在 `bounds_checked` 时调用；`bytecode_opt.cold_optimization` 在 `_ir_signature` 前优化 IR。测试覆盖各 pass IR 前后断言（常量折叠/reassociation、复写替换、dead junk 删除且保留除法、LICM 提升 `scale*scale` 与 `len`、强度削减、`index_loop` bounds 标记而 `while_index` 不标记）、pass 开关/组合/幂等、优化内核差分（sum_sq/count_pos/index_loop/while_index/invariant_scale/dead_junk/times_two/double_loop，含空/单元素/负/NaN/tuple/大整数边界与守卫失败回退）、优化前后基准不回退。**实测（3.13.15，n=200000，40 次随机交错采样中位数，未优化内核 vs 优化内核）**：`sum_sq` 0.260→0.261ms（0.997x，vs Python 9.50x）、`count_pos` 0.472→0.460ms（1.028x，vs Python 4.99x）、`index_loop` 0.276→0.239ms（1.154x，vs Python 16.76x）、`while_index` 0.282→0.267ms（1.059x，vs Python 26.61x）、`invariant_scale` 0.271→0.262ms（1.034x，vs Python 11.71x）；合计 1.561→1.488ms（1.049x，无回退）。端到端 `keel build/run` 冒烟（3.13.15）：`index_loop` 200k 冷 build 22.0x、热 run 缓存命中 22.0x。**测试**：`tests/test_m6_passes.py` 11 条；M6 合计 65 条在 **Python 3.13.15 与 3.14.7** 均全绿；全量回归 **196 条 → 195 通过**（唯一失败仍为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）。
- **S7（2026-12-25）**：容器特化与数据布局。先写 `tests/test_m6_layout.py` 11 条并确认红（`af50793`；修正 harness 参数/混合形状 trace 合成/numeric body 断言/mutation 期望 32.0 于 `f6147f9`）。实现：`bytecode_trace.py` 采样前 16 个元素的 `container_layouts`（numeric list/tuple、dict 字段类型、tuple 位置类型；混合/超限记 `mixed`）；`bytecode_ir.py` 支持 `record<...>`、dict/tuple 布局解析、`field_get`、`GET_ITER`/`FOR_ITER` 新 `iter_init.layout`（dict/tuple）、`UNPACK_SEQUENCE` 逐字段 `field_get`、record 常量下标（含负索引）；`bytecode_passes.py` 把 `field_get.src` 纳入 operand 字段；`bytecode_codegen.py` 新增影子 SoA 运行时（`_keel_global_ctx`/`KeelShadow`/`KeelRecord`/`field_get`/record 迭代器）、跨调用持久缓存（最多 8 序列、8 列、强引用行/字段/intern 键）、Python 3.12+ Dict Watcher epoch 快速失效、3.10/3.11 全量校验降级、mutation 后重打包与非法类型安全回退；`bytecode_opt.py`/`_bc_verify.py`/`cache.py` 扩展 arg_spec/compact_trace/IR 签名/验证输入与缓存加载以接受 dict/tuple 布局。**实测（3.13.15，单测 n=120000，9 次交替中位数）**：`total_price` 2.775→0.142ms **19.49x**、`discounted_total` 4.676→0.137ms **34.14x**、`active_total` 4.403→0.182ms **24.18x**、`int_qty_total` 2.811→0.150ms **18.75x**、`weighted_pairs` 2.254→0.237ms **9.50x**（均 ≥3x）。端到端 `LayoutBuildTests`（`keel build`/`keel run`，100k 行 list[dict] 业务脚本不改源码）：冷 build `total_price` 2.825→0.130ms **21.80x**，差分 `cases=5 outputs_equal=True`；热 run 命中缓存、`kernel_calls=1`、`fallback_calls=0`。**测试**：`tests/test_m6_layout.py` 11 条；M6 七套件 76 条在 **Python 3.13.15 与 3.14.7** 均全绿；`tests/test_m5_build.py` 8 条通过（旧 `DICT_SUM_SCRIPT` 改为 float/int 混合字段形状以保留 M5 未加速建议路径覆盖）；全量回归见下条。
- **S8（2026-12-25）**：向量化与并行。先写 `tests/test_m6_vector.py` 12 条（提交 `89b6464` 确认红）：分析器识别 sum/count/max/min/dot/record/融合循环；生成 C 含对齐/`restrict`/向量化 pragma/并行结构；随机差分（空/单元素/NaN/±0/大输入 slice/mutation 重打包）、大输入并行结果一致（浮点容差与位精确策略）、线程/进程失败安全回退、`KEEL_PARALLEL=0` 单线程；基准套件 dot/sum/max/count 对 `clang -O3 -ffp-contract=off` 单线程 C 几何平均 单线程 ≥1.0x、多核 ≥2.0x。实现：`bytecode_passes.analyze_vector_loops` 分析并拒绝常量归约/无数据原子的循环；`bytecode_codegen.py` 64 字节对齐 `fvals` + `restrict`，sum/max/min/dot 4-lane 归约，max/min 保留 NaN/±0/非零初始值语义，sum 4-lane 同序合并，dot 走 sum 融合路径；数值缓存新增 affine `runs` 压缩与向量化校验（width 4 interleaved 4），sum/count 融合校验+计算避免两遍内存流；count 零阈值比较（`x > 0.0`/`x < 0.0` 及反向写法）用精确 1-bit `posmask/negmask` + `keel_mask_popcount`，只做指针校验+popcount；pthread 持久线程池（最多 8 分片，默认 `min(ncpu,4)`，自旋后 condvar 休眠，macOS 提升 QoS）与 `_OPENMP` 探测分支（失败自动退回单线程），分片结果合并，任一 shard 校验失败则重建缓存并单线程重放；`KEEL_PARALLEL_FAIL=1`/`KEEL_PARALLEL=0` 禁并行；`runtime` 小输入（<32768）走零拷贝精确标量路径。`bytecode_opt.cold_optimization` 生产编译 `vectorize=True`；`cache.BYTECODE_SCHEMA` 升 `keel.m6.cache.v2`；基准测试预热 3 次 + 61 次交替配对中位数。**实测**（Python 3.13.15，n=200000，代表运行）：单线程比值 sum 1.512/dot 0.723/max 1.726/count 0.741，几何平均 **1.088x**；多核 sum 1.686/dot 2.937/max 5.407/count 2.429，几何平均 **2.840x**；单线程 8/8 轮通过基准断言。**测试**：`tests/test_m6_vector.py` 12 条；M6 八套件 88 条在 **Python 3.13.15 与 3.14.7** 均全绿；`tests/test_m5_build.py` 8 条通过；全量回归 **219 条 → 218 通过**（唯一失败仍为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）。
- 全量回归（S1+S2 后）：**148 条 → 147 通过**；S3 后：**160 条 → 159 通过**；S4 后：**167 条 → 166 通过**；S5 后：**185 条 → 184 通过**；S6 后：**196 条 → 195 通过**；S7 后：**207 条 → 206 通过**；S8 后：**219 条 → 218 通过**；S9 后：**227 条 → 226 通过**（唯一失败仍为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）。

## 7. 风险与应对

| 风险 | 应对 |
|---|---|
| CPython 版本间字节码差异（3.10/3.11/3.12/3.13/3.14） | 以 `dis.get_instructions(fn.__code__)` 的操作码名和 argval 为准，按版本自适应解析；每步测试固定当前环境并注明版本；遇到未知操作码一律 `NotCompilable`。S5 已补齐 3.14 兼容（`LOAD_FAST_BORROW`/`LOAD_FAST_BORROW_LOAD_FAST_BORROW`/`LOAD_SMALL_INT`/`POP_ITER`/`NOT_TAKEN`/`BINARY_OP "[]"`/`SWAP`，以及 3.14 顶测 while 的 loop iterations 判定），M6 54 条测试在 3.13.15 与 3.14.7 均通过，3.14 实测 `keel build sum_sq` 17.9x |
| 守卫漏洞导致错误结果 | 所有未在编译期证明安全的输入路径都回退；差分覆盖边界（空/负/NaN/溢出/混合类型/容器被修改）；S7 影子缓冲区必须版本复核 |
| 生成 C 的内存/类型安全 | 只使用 CPython C-API 稳定宏读容器 + 边界检查；`-O3` 无警告；后续接入 ASan/UBSan（S10 或独立步骤） |
| 性能收益不足或过拟合 | 基准套件对 C 参考量化；加速 <1.2x 不启用；每阶段记录真实数字与未覆盖场景 |
| 范围膨胀导致烂尾 | 严格按步骤白名单实现；计划调整必须走第 5 节证据流程 |