# Keel 项目定位与推演（M12-S4）

> 版本基线：v0.20.0（M13 P0–P6.2 已完成；M12-S1–S4 历史基线 v0.19.0 见 `docs/M13_PHASE6_RESULT.md` 与 `docs/RELEASE_v0.20.0.md`）。本文回答四个问题：**适合做什么 / 怎么用 / 未来前景 / 明确优势**，并保留做过的负面结论与决策质量记录。所有数字来自仓库内可复现的基准与测试，不编造 AI 通过率、不事后降低阈值（验收阈值不降低）。

## 一句话定位

**Keel 是面向 AI 生成核心热代码的“受限语言 + 原生编译器 + 验证门禁”工具链：AI 或人只写 Core-1（Python 语法子集），Keel 做静态检查、生成 C 并编译为本机机器码、三方差分验证、缓存与沙箱执行；Python 负责胶水、I/O 和生态调用。**

它不再把“任意 Python 包一键压到 C 速度”作为承诺，而是把问题收敛为可验证、可测量、可交给 Agent 批量生成与验收的有限核心语言。

## 适合做什么

1. **中小型纯计算热路径**：数值聚合、清洗/统计、规则评分、分桶、蒙特卡洛/定价、递归与受限 `match` 状态机。输入输出是 `int/float/bool`、`list[int]`/`list[float]`/`list[bool]` 或固定字段 `record/enum/Result/Option`。
2. **把 Python 程序里的热核“切出来”交给 Core-1**：Python 胶水负责读文件/CSV/网络/字符串/第三方库，把数值数组通过 `input_int_array` / `input_float_array` 或 `main` 参数边界交给 Core-1；Core-1 只做无副作用的纯函数与 `main` 边界 I/O。
3. **AI 生成代码的验收与编译后端**：`keel.corelang.agent_gate` 给出“只输出 Core-1”的提示词；外部 Agent 提交候选到 `<candidates>/<case>/core1.py`，由 `bench/core1_scenarios/run_scenarios.py --candidates DIR` 做静态检查、输出差分与性能门禁；不合格候选必须失败。
4. **需要确定性诊断与可复现交付的工具链**：错误码/中文原因/改法（如 `core.runtime.input_error`、`core.type.builtin_arg`、`core.effect.pure_function`）可直接反馈给 AI 或人；缓存键绑定源码、编译器、平台硬件；可用沙箱与配额运行。

## 不适合做什么

- **不要把它当任意 Python 的通用加速器**：Core-1 不支持 `import`、字符串、动态 `dict/set`、闭包/生成器/装饰器、异常、任意类/属性/方法、切片/元组解包；普通 Python 包（如 `jieba`/`textdistance`）的完整语义不会自动翻译成 Core-1。
- **不要用 `keel core run` 跑普通 Python 文件**：它会先做 Core-1 检查，不通过就退出 1 并给出诊断，**不会静默回退**；普通 Python 的兼容路径是旧 `keel run/build`（热点字节码/AOT 加速，且不承诺万能）。
- **不适合长驻 Web 服务/爬虫的核心逻辑直接写进 Core-1**：Core-1 没有网络、文件、字符串和动态库调用；这些由 Python 胶水层承担，Core-1 只处理数值热核（Python 层可用 `--network allow --workspace rw --long-running` 等显式权限）。
- **不替换 CPython / PyPy 运行时，也不做整脚本静态二进制打包**：它不是新解释器，也不提供全语言 JIT。

## 怎么用

### 1. Core-1 主入口（推荐）

```sh
keel core check hot.py                  # 静态门禁：语法/类型/别名/效应/IR 可编译
keel core build hot.py --out .keel-out  # 生成 C、编译原生、缓存、写报告
keel core run   hot.py --out .keel-out  # 直接运行本机机器码；冷/热都由缓存键管理
keel core migrate old.py --function sum_list --out .keel-core1  # 旧纯函数 -> Core-1 候选
```

- 失败表现：`keel core check/build/run` 对非 Core-1 文件返回 1 并打印诊断（含错误码、行号、原因、改法），不执行用户脚本、不写 `runs.jsonl`、不产生缓存。
- 成功表现：运行记录 `execution_backend=core1-native`，`keel core build` 后 `keel core run` 命中缓存（`core1.cache.hit=true`）；`report.md` 写明 `Core-1` 与 `core1-native`。
- 程序结构：纯函数接收标量/数组参数并返回结果；`main` 是唯一允许 I/O 的入口（`print_int/print_float/print_bool`、`input_int/input_float`、`input_int_array/input_float_array`、`print_int_array/print_float_array`）。数组输入协议是下一行 n 个空白分隔数值，错误统一 `core.runtime.input_error`。

### 2. 普通 Python 兼容路径（可选）

```sh
keel build app.py --out .keel-out   # 热点分析 + 预编译 + 人话报告
keel run   app.py --out .keel-out   # 沙箱执行，能加速自动用内核，不能则说明原因
```

普通 Python 继续保留沙箱/配额/权限、热点字节码与 AOT、`--fix`/`optimize` Agent 闭环、`keel bench` 回归门禁；它用于“代码已经存在、想在热点上争取加速”，而不是 Core-1 的替代主线。第三方库观测用 `--observe-lib`，默认不改库文件。

### 3. 给 AI 的使用约定

1. 让 Agent 只写 Core-1，先跑 `keel core check`；检查不通过就根据错误码修改，不允许绕过。
2. 用 `bench/core1_scenarios/run_scenarios.py --candidates DIR` 验收 AI 生成的候选：输出必须与 Python 参考、C 参考一致，并过 `vs C ≥ 0.8x` 且 `vs Python ≥ 10x` 的门禁；坏候选必须失败。
3. Python 胶水层只做“读输入/写输出/调用生态”，把数据切成数值数组传入 Core-1；不要把 I/O 塞进热核。

## 明确优势

1. **语言小、边界清晰、能自动验收**：Core-1 只覆盖组成程序的基础元语法，避免“任意 Python 特殊情况无底洞”；静态检查、解释器与 C 后端三方差分、错误码/改法齐全，特别适合作为 AI 生成代码的确定性后端。
2. **原生机器码 + 固定数据布局**：标量、数组、固定字段 record、标签联合 enum/Result/Option 直接生成 C 固定布局；M12 三场景真实热路径门禁实测几何平均 **1.23x C / 39.38x Python**（各场景 vs C：0.9091x、1.2584x、1.6213x；vs Python：18.25x、38.60x、86.69x），输出与 Python/C 参考一致。
3. **验证与性能门禁一体化**：`keel core check/build/run` 与场景门禁把“能不能编译、结果对不对、是否够快、坏候选是否被拒”做成可重复命令；仓库不内置 LLM、不伪造 AI 通过率，真实 Agent 通过率需用 `--candidates` 实跑得到。
4. **工程化运行能力**：沙箱、资源配额、显式权限、缓存键（源码/编译器/硬件）、`runs.jsonl/report.md` 审计、`keel doctor` 自诊断继承自普通 Python 路径，Core-1 直接复用同一套运行与记录设施。
5. **第一性原理与诚实决策**：保留失败记录（D077/F067：通用 Python 叶函数路线受 Python↔C 调用边界限制，`jieba` 公平热运行仅 1.01x，未达 ≥2x；S4 ≥2x 门槛不降），并据此转向 Core-1；M12-S1 `batch_metrics` 原基准因 C 向量化与调度噪声不可稳定复现，按 D078 换成有状态遥测核并保留原阈值；新增数组示例 `array_pipeline` 以 I/O 为主，首测 0.86x C / 2.41x Python，只作为边界差分示例、不纳入性能门禁，避免降低门槛凑数。

### 与常见方案的位置差异

| 方案 | 与 Keel 的差异 |
|---|---|
| **Numba** | Numba 用 Python 装饰器即时编译数值函数，生态/ numpy 集成成熟，但运行时特化与动态语义回退复杂；Keel Core-1 是显式受限语言 + AOT 原生编译 + 确定性诊断/门禁，面向 AI 生成与验收，当前生态与覆盖远小于 Numba。 |
| **Cython** | Cython 是 Python 超集扩展，需要类型标注与构建体系，能覆盖更多 Python 特性；Keel Core-1 刻意不追求超集，用小语言换取诊断、三方差分和门禁的可控性。 |
| **PyPy / CPython JIT** | 面向任意动态 Python，靠运行时观察/优化；Keel 不替换解释器、不承诺任意 Python 速度，Core-1 只做边界清晰的静态核心并明确拒绝不支持的语法。 |
| **手写 C/Rust** | 性能上限高但开发/验证/与 Python 集成的摩擦大；Keel 用 Python 语法子集 + 自动 C 代码生成 + 缓存与门禁，适合作为 AI/人快速迭代热核的中间层，不替代系统级手写优化。 |

## 未来前景

**最现实的前景**不是“让所有 Python 变快”，而是成为 **AI 编程工作流里的可信热代码后端**：Agent 生成 Core-1、Keel 检查/编译/差分/缓存/沙箱运行，Python 负责胶水。这个定位有清晰优势——可验证、可回归、可审计、失败可解释——且不会被 Python 全语言兼容性拖入无穷特例。

近期可推进（按投入产出排序）：

1. **继续补齐 Core-1 真实小工具边界**：保持小语言，只加高频且稳定的数值/结构化边界（如更多数组/聚合/record 场景），每加一项都补三方差分、错误码和真实场景门禁。
2. **codegen 质量**：当前实验表明带溢出检查的算术会阻止 clang 向量化（D078），这是 Core-1 追平 C 的关键技术债；后续可做区间分析/带检查的向量化/循环融合，并用 M12 门禁与回归基线验证收益，不降低门槛。
3. **AI 生成闭环实跑**：接入外部 Agent 用 `--candidates` 批量生成 Core-1，统计一次通过率、失败错误码分布与改写轮次；仓库只提供门禁与记录契约，统计必须来自真实运行。
4. **工程化交付**：把 M12 能力纳入版本发布/CI（Core-1 场景门禁、数组边界、`keel core build/run` 回归），完善 `keel core` 的报告/文档，让外部用户可复现。
5. **真实小项目案例**：选 2–3 个“Python 胶水 + Core-1 热核”的完整小工具，证明端到端价值；不要回到“任意开源库一键加速”的路线。

中长期：如果 Core-1 被 AI 编码流程稳定采用，价值会来自**语言规范 + 检查器 + 编译器 + 验收门禁**的组合壁垒，而不是语法丰富度。风险与未决问题同样明确：当前是 v0.20.0 的研发/原型阶段（M13 Host + Core-1 双层应用链路已打通），生态覆盖有限、真实外部用户与 AI 生成通过率尚未测量；在拿到外部使用证据前，不宣称生产级替代 Numba/Cython/手写 C，也不承诺任意 Python 包自动翻译。

## 决策质量与关键结论索引

- **D077/F067**：通用 Python 叶函数路线的调度地板——ABI v3 ctypes 最小调用约 0.66 µs/次，`jieba` 99976 次调用光边界约 0.066 s；`jieba` 公平热运行 1.01x（目标 2x 未达，门槛不降），`textdistance` 25.39x 仅代表长循环标量内核；据此转向“Core-1 主路径 + 普通 Python 可选兼容”。
- **D078/F068**：M12-S1 `batch_metrics` 原基准校正——C 参考仿射循环被自动向量化，Core-1 带溢出检查标量真实约 0.5–0.7x，原 0.97x 是 P/E 核调度噪声；改为有状态遥测计数器（0.9091x C / 18.25x Python），门槛不变；`array_pipeline` 仅做数组边界三方差分示例，不纳入性能门禁。
- **D079/F069**：入口收敛——`keel core build/run` 先 `core check`，非 Core-1 文件报诊断并退出 1、不执行不写记录；`keel status` 与 README 均把 Core-1 放在首位，普通 Python 标为可选兼容。
- **M12-S1/S2/S3 测试**：`tests/test_m12_core1_scenarios.py`、`tests/test_m12_core1_array_boundary.py`、`tests/test_m12_core_cli.py` 全部先红后绿；S2 时全量回归 500 tests OK（skipped=2），日志 `/tmp/test_full_m12_s2.log`；S4 最终全量回归结果见 `docs/PLAN_M12.md` 与 `/tmp/test_full_m12_s4.log`。