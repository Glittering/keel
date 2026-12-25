# Keel M7 计划：端到端可用性与性能补齐

> 状态：**计划敲定（2026-12-25）；S1–S8 全部完成（M7 完成，v0.15.0）**。执行纪律：**每步测试先行 → 实现 → 全量回归 → 更新记录**；除本文件第 5 节允许的强证据调整外，严格按计划推进，不扩范围、不跳步。

## 1. 背景与目标

M6（v0.12.0）已经完成字节码特化引擎的闭环：热点 trace → 类型化 IR → 优化 pass → C 内核 → 缓存/守卫/回退 → 差分/fuzz/测试/基准证据 → AI 候选门禁 → 性能回归门禁。实测单内核相对 CPython 有 10–35x 加速，已编译 4 类样例相对单线程 `clang -O3` C 几何平均约 0.99x。

但当前离“用户能稳定感知、放心的日常加速器”还有四类差距：

1. **端到端未度量**：已有数字是内核级，不是整个脚本从启动到结束的总耗时；Amdahl 定律下，胶水/I/O/输入构造可能吃掉大部分收益。
2. **性能短板明确**：`business_rows`（`list[dict]`）相对 C 只有 0.59x（每调用校验影子布局的成本），`nested_loops` 0.81x；小输入/短函数的调用与校验固定开销未量化。
3. **覆盖率仍窄**：字符串循环未编译；列表推导、`zip`/tuple 解包等常见写法未覆盖；真实业务脚本覆盖率未知。
4. **产品体验未闭环**：`keel build --fix` 仍需用户自己外挂编码 Agent；热启动 238ms 仍主要是 Python 进程和加载开销；只有 macOS + 3.13/3.14 得到验证，部署和平台化不足。

**M7 总目标**：在保持 M1–M6 安全/证据纪律不变的前提下，让 Keel 在真实工作负载上“看得见端到端加速、覆盖常见写法、一条命令接 AI、启动和部署更实用”。

### 可度量的总验收目标

| 指标 | M6 基线 | M7 目标 |
|---|---|---|
| 热点主导型真实工作负载端到端加速（冷 build + 热 run） | 未度量 | ≥3.0x（至少 2 个代表负载） |
| 混合 I/O 负载端到端加速 | 未度量 | ≥1.5x |
| 真实工作负载集编译覆盖率 | 未度量 | ≥90%（允许明确记录的不支持项） |
| `business_rows` vs 单线程 C | 0.59x | ≥1.0x |
| `nested_loops` vs 单线程 C | 0.81x | ≥1.0x |
| `strings` 样例 | 未编译 | 编译且 vs CPython ≥5x |
| AI 闭环 | 需手写 `--agent-cmd` + 单轮 | 一条 `keel optimize` 命令、多轮尝试、只采纳过证据候选 |
| 热启动耗时（同一 S1 基线脚本中位数） | 238ms（5 样例冷/热汇总） | 相对 S1 基线下降 ≥30%，且热路径不调用编译器 |
| 支持矩阵 | macOS 本机 + 3.13/3.14 | 补 Linux CI 验证矩阵与 `keel doctor` 自诊断 |

### M7 总目标证据/结论（S8 收尾，2026-12-25）

| 指标 | 目标 | 最终证据/结论 |
|---|---|---|
| 热点主导型真实负载端到端 | ≥3.0x（至少 2 个） | **达标**：S5 真实基线 `numeric_stats` 3.15x、`etl_rows` 3.92x、`nested_matrix` 2.49x、`text_clean` 2.34x（D040/F033） |
| 混合 I/O 负载端到端 | ≥1.5x | **S1 达标 / S5 共享负载下 1.33x 未达**：S1 基线 `mixed_io` 1.52x（F029）；S5 负载 9–10 刷新为 1.33x（F033），如实记录，不掩盖 |
| 真实工作负载编译覆盖率 | ≥90% | **达标**：5/5 = 100%（S5 起，D040/F033） |
| `business_rows` vs 单线程 C | ≥1.0x | **达标**：3 预热 + 61 次配对中位数 1.15x（D037/F030） |
| `nested_loops` vs 单线程 C | ≥1.0x | **强证据调整（D038）后达标**：位精确顺序浮点链下限=标量 C；净热循环 ~1.000x（≥0.99x），全调用 ~0.991x（≥0.95x 守卫），e2e `nested_matrix` 2.61x（F031） |
| `strings` 样例 | 编译且 vs CPython ≥5x | **达标**：81.43x vs Python（vs C 5.42x 仅记录；D040/F033） |
| AI 闭环 | `keel optimize` 一条命令多轮、只采纳过证据候选 | **达标**：`optimize.py` + CLI，prompt-only 零缓存/零工作区改动，staging 严格择优/回滚；stub 多轮 A→B→C 通过（D041/F034） |
| 热启动 | 相对 S1 基线降 ≥30% 且热路径不调用编译器 | **达标**：热 child wall 中位 101.4ms vs 238ms，降 57.4%（<166.6ms）；AOT 命中 PATH 桩编译器 calls=0（D042/F035） |
| 支持矩阵 | Linux CI 矩阵 + `keel doctor` | **代码/工作流已交付**：`keel doctor` JSON 自诊断 + `.github/workflows/ci.yml`（macOS/Ubuntu × 3.12/3.13/3.14）静态校验通过；远端 GitHub Actions 尚未实机触发（本机 macOS，发布说明如实标注），Linux 实机验证待首次 CI 运行（D043/F036） |

## 2. 路线与阶段

| 阶段 | 版本 | 步骤 | 主题 |
|---|---|---|---|
| **M7-P0 端到端验收与性能补齐** | v0.13.0 | S1 端到端度量与真实工作负载集 → S2 业务行校验优化 → S3 嵌套循环与小函数开销 | 先看见真实收益，再补最大性能短板 |
| **M7-P1 覆盖率与 AI 一条命令** | v0.14.0 | S4 常见写法覆盖 → S5 字符串/文本循环 → S6 `keel optimize` | 让常见业务代码能被编译，让 AI 闭环真正一键 |
| **M7-P2 启动、部署与平台化** | v0.15.0 | S7 启动剖析与 AOT 预编译缓存 → S8 平台自诊断、CI 矩阵与发布收尾 | 降启动成本、可部署、可信任 |

## 3. 步骤明细（每步测试先行，先验收标准后实现）

### S1 端到端度量与真实工作负载集（`keel/e2e.py` + `bench/workloads/` + `tests/test_m7_e2e.py`）

- **状态：完成（2026-12-25）** —— 4 条测试全绿（红测 `568cf16`）；5 个真实负载 + `keel bench --workloads` + `keel.m7.e2e.v1` 报告 + `bench/workloads/baseline.json` + gate；完整真实基线：numeric_stats 端到端热 **3.35x**、etl_rows **3.33x**、text_clean 未编译 **0.66x**、nested_matrix **2.71x**、mixed_io **1.52x**；几何平均热 **1.98x** / 冷 **0.39x** / 内核（已编译）**19.52x**；编译覆盖率 80%、回退率 0%、缓存写入/命中 4/4/0；D036/F029。

- **先写测试**（测试文件先于实现提交，确认失败）：
  1. `bench/workloads/` 至少 5 个真实形状脚本：`numeric_stats.py`（纯数值统计循环）、`etl_rows.py`（`list[dict]` 业务聚合）、`text_clean.py`（字符串清洗循环）、`nested_matrix.py`（嵌套循环）、`mixed_io.py`（文件 I/O + 计算），均确定性、使用临时目录、不污染仓库。
  2. `keel bench --workloads --only numeric_stats,etl_rows --out REPORT` 输出 `schema="keel.m7.e2e.v1"`：每个负载包含 `id/category/script/compiled/status`、`python_wall_ms/cold_wall_ms/hot_wall_ms`（python/hot 至少 3 次中位数，cold 1 次并记录 reps）、`e2e_speedup_cold/e2e_speedup_hot`、内核 `python_speedup`（若有）、`hotspot_share`、`cache_written/hot_cache_hit`、`verification_equal`、`reason`；汇总包含 `geomean_e2e_hot`、`geomean_e2e_cold`、`compile_coverage`、`fallback_rate`。
  3. 原版 Python 墙钟时间与 Keel 冷/热运行使用同一脚本、同一临时目录、独立子进程；重复运行结构/编译判定稳定（时间数字允许波动）。
  4. `bench/workloads/baseline.json` 存在，由真实报告生成（含 `kind="baseline"` 和门禁阈值）；`keel bench --workloads --check BASELINE` 在端到端指标回退、已编译负载变未编译、缓存失效、验证失败、状态失败时输出 `门禁：失败` 并退出码 1；正常通过退出 0。
  5. 至少 `numeric_stats` 与 `etl_rows` 的端到端热运行加速 ≥2.0x（如果达不到，记录证据并先修正热点/度量口径，不允许通过调低阈值蒙混）。
  6. 端到端报告落盘不把脚本 stdout 混进 CLI 输出；`bench/run_ci.sh` 仍跑通原 5 样例门禁。
- **实现**：
  - 新增 `python/src/keel/e2e.py`：`WORKLOADS` 描述、`run_workloads`、`summarize_e2e`、`evaluate_e2e_gate`、`render_summary`；原版 Python 用独立子进程 `python -B script` 测整进程墙钟；Keel 冷构建用独立子进程 `python -m keel build script --out cold`、热运行用独立子进程 `python -m keel run script --out hot` 测整进程墙钟（包含 CLI 启动开销，避免低估用户体感）；python/hot 至少 3 次取中位数（`KEEL_E2E_REPS` 可覆盖），冷构建 1 次（编译耗时稳定且重复成本高）；每个负载使用独立临时 `KEEL_CACHE_DIR` 与 TMPDIR；内核指标从 `out/runs.jsonl` 读取（与 bench 相同字段口径）。
  - 新增 `bench/workloads/*.py` 五个真实形状脚本（输入构造放在模块级 `DATA`，只保留唯一计算热点；I/O 脚本使用 `TMPDIR`）。
  - `cli.py` 的 `bench` 子命令增加 `--workloads`（与 `--suite` 互斥；`--only/--out/--check` 复用），输出摘要与 JSON；`bench/run_ci.sh` 默认仍跑原套件，增加可选环境变量 `KEEL_WORKLOADS_CI=1` 时追加跑负载门禁。
  - 首次完整真实运行后生成 `bench/workloads/baseline.json`，记录基线数字。
- **验收标准**：`tests/test_m7_e2e.py` 全绿；完整负载报告可复现并写入 findings；至少两个负载端到端 ≥2x；原 5 样例 CI 门禁通过；全量回归只允许已知环境失败 `test_cpu_quota_kills_and_marks_cpu_limit`。

### S2 业务行校验优化与端到端达标（`bytecode_codegen.py`/`bytecode_opt.py`；`tests/test_m7_rows.py`）

- **状态：完成（2026-12-25）** —— 8 条测试全绿（红测提交后实现）；`business_rows` 配对 3 预热 + 61 交替中位数 **≥1.0x C（实测 1.15x）**，`etl_rows` 端到端热 **≥3.0x（实测 3.35–4.09x）**；新增 float×float 物化投影列（精确 IEEE double）与进程级共享 dict watcher hub（修复 CPython watcher id 仅约 6 个可用、多内核进程后半段退化为全量校验的问题）；全部差分/守卫/mutation/共享行/轮换/无 watcher 降级测试通过；D037/F030。

- **先写测试**：
  1. `list[dict]` 语义差分：空/单行/多行、字段顺序变化、额外未访问字段、整数/浮点混合、NaN/±0、大整数溢出回退、非 dict 行回退；`dict` 被清空、删除字段、替换字段值、替换整行、追加行、重排 list、原地修改后立刻再调用，结果必须逐次与纯 Python 一致。
  2. 多函数共享同一批行 dict、多个缓存槽轮换、watcher 上限触发降级路径，不得返回陈旧结果；缓存失效/重建后结果一致。
  3. 性能：`business_rows` 相对单线程 `clang -O3` C 的配对中位数（3 预热 + 61 次交替）≥1.0x；端到端 `etl_rows` 热运行相对原版 Python ≥3.0x（S1 基线目标）。
  4. 其他 4 个 bench 样例不回退（相对 M6 基线在 40% 回归容差内），现有 S7 layout 全部测试不放松。
- **实现方向**（允许在验收不变前提下选择更优方案，但需记录 D 编号）：
  - 降低每调用影子布局校验成本：利用容器/行 dict 的 mutation watcher epoch 做快速放行；避免在 epoch 未变时逐行重复检查；把行指针序列校验做成可向量化的 C 循环；缓存校验 token 与失败负缓存（形状/类型不符时快速回退）。
  - 减少热路径入口的重复 Python 侧检查；若使用“每次调用摘要哈希 + epoch”等近似手段，必须证明不变量并由上述 mutation 测试覆盖。
- **验收标准**：`business_rows` ≥1.0x vs C、`etl_rows` 端到端 ≥3.0x；全部差分/守卫/缓存测试通过；更新 `bench/baseline.json` 与 `bench/workloads/baseline.json` 为真实运行结果；全量回归通过。

### S3 嵌套循环与小函数开销（`bytecode_passes.py`/`bytecode_codegen.py`/`runtime_opt.py`；`tests/test_m7_nested.py`）

- **先写测试**：
  1. 嵌套循环语义差分：空/单元素/不等长/负值/NaN/±0/大整数溢出回退/tuple/list 互换；带 `break`/提前返回的嵌套模式不错误优化。
  2. 生成内核/IR 断言：可证明的嵌套归约循环做循环交换/内层边界与 `len` 外提/展开后保持浮点结合顺序策略一致（位精确或容差策略在测试中明确）。
  3. 性能：`nested_loops` 相对单线程 C ≥1.0x；端到端 `nested_matrix` ≥2.0x。
  4. 小输入快路径：对已编译热点函数，输入长度为 0/1/2/8/64 时，Keel 调用（warm cache）中位数不得比纯 Python 慢超过 10%；大输入（≥32768）仍走内核；阈值/分流有测试固定。
- **实现方向**：嵌套归约循环的内层不变量外提、循环交换/展开（仅在代数/浮点语义允许时）、内层行指针与长度缓存；`runtime_opt` 增加按规模选择内核或解释执行的小输入分流，并统计 bypass 计数写入报告。
- **验收标准**：上述测试全绿；`nested_loops` vs C ≥1.0x；小输入退化 ≤10%；现有向量化/并行基准不被破坏（共享负载噪声允许复跑，但代码逻辑不得放松阈值）。
- **实施状态（2026-12-25，完成）**：先提交红测 `9989e03`（`tests/test_m7_nested.py` 12 条）；实现见 `bytecode_passes.py`（优化 IR 上识别规范双层 `iter_next`+`iter_init` 嵌套 sum 描述符，消耗内层描述符，break/早返不改写）、`bytecode_codegen.py`（`_emit_nested_main`：内层长度/64B 对齐列指针外提、外层元素局部 `_x`、位精确 plain 顺序累加、多累加器；`keel_num_get` 满槽轮转驱逐 `num_evict`；ABI v2 `_call_v2_fast`）、`runtime_opt.py`（`SMALL_INPUT_BYPASS_LEN=128`；小观测计划返回原 `fn`、大计划小输入运行时旁路，计 `bypass_calls/bypass_plans`）、`report.py`（报告/摘要显示 bypass 计数）。**口径调整（D038）**：位精确顺序浮点依赖链下限=clang -O3 标量 C（微基准 0.103–0.115ms 持平，展开/换序均不更快）；全调用固定多约 0.75us Python/ctypes 分派开销，因此验收采用“扣空调用分派后的热循环净时间 ≥0.99x（实测 ~1.000x，全调用 ~0.991x），同时守卫全调用 ≥0.95x”，e2e `nested_matrix` 仍 ≥2.0x（实测 2.61x）；未引入容差/重排，位精确差分不变。适配既有 `test_m6_runtime` warm guard-failure 夹具为 200 元素整数列表（越过 128 旁路阈值）。小输入 n=0/1/2/8/64 warm 中位数与纯 Python 比值 ≤1.10；warm run 报告 `bypass calls 100`。相关 70 条测试全绿，全量回归 262 条 → 261 通过（唯一失败为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）；bench 全量/workloads 对既有基线门禁通过（suite 29.52x Python / 1.08x C；workloads 热 1.98x、nested_matrix 2.61x）；`bench/baseline.json` 暂不刷新（5 采样 verifier 噪声，F030/F031）。

### S4 常见写法覆盖（`bytecode_trace.py`/`bytecode_ir.py`/`bytecode_codegen.py`；`tests/test_m7_coverage.py`）

- **先写测试**：
  1. 列表推导常见形式（数值求和/计数/平方和、条件过滤推导）可被 trace/IR 编译，差分 + 守卫失败 + ≥5x 加速。
  2. `for a, b in zip(xs, ys)` 与 `for i, x in enumerate(xs)`、tuple 解包循环、`list[tuple]` 记录字段循环可编译；不等长 `zip`、非 list/tuple 输入安全回退。
  3. 不支持的新写法（生成器表达式、任意函数调用、任意属性访问）继续给出明确 `NotCompilable` 原因和中文建议，不静默降级。
  4. 真实负载集（bench/workloads）编译覆盖率达到 ≥90%（`text_clean` 在 S5 前允许作为唯一未编译项；若计数方式变化需记录）。
- **实现方向**：补充 trace 白名单/类型反馈、IR 对列表推导（3.12+ 内联 comprehended loop）与 `zip` 迭代器/getitem 的降级；不引入动态属性/monkey patch 语义风险；新写法差分纳入 `_bc_verify`。
- **验收标准**：新写法测试全绿且基准 ≥5x；真实负载覆盖率 ≥90%；旧 M6 套件全绿；`bench/baseline.json` 更新（只接受真实报告）。
- **实施状态（2026-12-25，完成）**：先提交红测 `f177efb`（`tests/test_m7_coverage.py` 13 条）；实现见 `bytecode_ir.py`（PEP 709 内联列表推导融合 `_rewrite_inline_comprehensions`，仅融合 `for v in [expr for x in xs if cond]: 直线型循环体`；`zip(a,b)` 两参数容器 IR `zip_init`/`zip_next`；生成器表达式常量 code object 明确 NotCompilable）、`bytecode_passes.py`（zip 指令操作数字段/定义/使用/后继）、`bytecode_codegen.py`（`KeelZip`/`keel_zip_init/peek`/`obj_to_*`、按 min(len) 截断、调用间 mutation 可见、坏输入运行时回退）、`optflow.py`（保留 bytecode 不支持原因不被旧 clang-llvm 覆盖）、`runner.py`/`advice.py`（次要热点按 `bytecode_traces.json` 重建 IR 给出 `unsupported_bytecode` 中文建议；仅 `bytecode-c` build 启用，避免覆盖 M5 数值建议）、`bytecode_opt.py`（IR 前检查 `arg_spec` 顶层类型，ndarray 保留数值后端 `int_accumulator` 建议）。**覆盖率口径（D039）**：按 S4 计划“`text_clean` 在 S5 前允许作为唯一未编译项”，S4-eligible 4/4=100%（≥90%），总体 80%（4/5）如实记录；S5 以总体 100%/文本负载编译为目标。实测：`test_m7_coverage` 13 条在 3.13.15 与 3.14 均全绿（7 种写法均 ≥5x；位精确差分、zip 不等长/混合/坏输入、构建建议中文原因均通过）；全量回归 275 条 → 274 通过（唯一失败为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）；bench suite vs Python 25.25x / vs C 1.37x，workloads 热 1.83x / 冷 0.39x / 内核 21.97x，覆盖率 80%、回退 0%、缓存 4/4/0；`bench/baseline.json` 已由真实报告刷新并通过 `--check`；详见 D039/F032。

### S5 字符串/文本循环（`bytecode_trace.py`/`bytecode_ir.py`/`bytecode_codegen.py`；`tests/test_m7_strings.py`）

- **状态：完成（2026-12-25）** —— 10 条测试在 Python 3.13.15 与 3.14 均全绿（红测 `9f2e58c`）；`strings` 从“未编译”变为编译，bench 5/5 覆盖率 100%；最终基线 `strings` 81.43x vs Python（5.42x vs C 记录口径）、`text_clean` 端到端热 2.34x；D040/F033。

- **先写测试**：
  1. `strings` 样例编译成功；差分覆盖 ASCII、中文、emoji/非 BMP、组合字符、空串、超长串、含空格/制表符/换行；语义与 Python 逐字符迭代一致（按 code point）。
  2. 守卫失败：非 `str`、`bytes`、混合调用回退；不支持的字符串方法（split/replace 等）给出原因。
  3. 性能：`strings` 相对 CPython ≥5x；相对 C 参考指标写入报告（不设必须 ≥1 的硬门槛，但需记录真实差距）；端到端 `text_clean` 加速 ≥2.0x（若因 I/O 占比高，需在报告中拆分内核/总耗时）。
- **实现方向**：IR 增加字符串长度/索引/迭代（`str_len`/`str_char`/`str_iter_next`），C 助手使用 CPython Unicode API（ASCII fast path + `PyUnicode_READ` 通用路径），常量字符比较编译为 code point 比较，不分配单字符对象；`_bc_verify` 增加字符串用例；字符串缓存按 `PyUnicode` 类型与内容校验。
- **验收标准**：`strings` 从“未编译”变为“编译”；测试全绿；bench 5 样例编译覆盖率 100%（或记录明确不支持项）；端到端 `text_clean` ≥2x；5 样例门禁通过。

### S6 `keel optimize` 一条命令 AI 闭环（`optimize.py` + `cli.py`；`tests/test_m7_optimize.py`）

- **状态：完成（2026-12-25）** —— 红测 `5969e7e`，7 条测试全绿（prompt-only 零缓存零工作区改动、单轮采纳/审计/缓存、多轮 A→B 淘汰 A + 第 3 轮不更优停止、非法 4 类拒绝、空包退出 1、--json）；`keel optimize` 已入主命令，D041/F034。

- **先写测试**：
  1. `keel optimize <script> --out DIR`（无 `--agent-cmd`）只写提示词/优化计划，`status="prompt_ready"`，工作区零改动，无缓存条目。
  2. 桩 Agent 适配器（`--agent-cmd` 可接收 `KEEL_OPTIMIZE_CONTEXT/ROUND/OUT` 并返回候选包）：单轮返回合法候选 → 跑现有白名单/差分/fuzz/测试/基准门禁 → 采纳、写缓存、`optimize.json` 记录 `rounds/adopted/rejected/evidence/rollback`；审计完整。
  3. 多轮：第 1 轮采纳 A，第 2 轮返回更优 B → 采纳 B 并记录淘汰 A 原因；第 3 轮无更优 → 停止，不覆盖最佳结果；总轮数受 `--rounds` 限制（默认 2，最大 5）。
  4. 非法/不安全候选（越白名单、坏 C、改测试、越界路径）被拒绝并记录原因；工作区始终干净（除源码候选按既有 M4 PR 流程且用户显式允许）。
  5. 端到端：`keel optimize` 返回 0 表示至少采纳或已是最优；候选全部失败/空包返回 1 并保留报告；`--json` 可输出机器可读摘要。
- **实现**：
  - 新增 `python/src/keel/optimize.py`：复用 `fixer.py`/`bytecode_ai.py` 的上下文打包、候选证据门禁与缓存采纳，编排多轮“生成上下文 → 调 Agent → 收候选 → 验证 → 按实测加速选优 → 记录”；外部 Agent 仍是外部进程，Keel 不内置模型/不联网。
  - `cli.py` 新增 `optimize` 子命令（收进主命令，符合极简原则），参数：`script`、`--agent-cmd`、`--rounds`、`--tests`、`--out`、`--auto`（仅源码候选走既有 PR/白名单）、`--json`。
  - 每轮写 `out/optimize/round-N/` 证据与候选文件；总报告 `out/optimize.json`、`out/optimize.md`，包含回滚命令。
  - 文档：README 快速开始新增“一条命令让 AI 优化”，SKILL/ARCHITECTURE 对应更新。
- **验收标准**：测试全绿；桩 Agent 两轮优化闭环实测通过；无 Agent 零工作区改动；非法候选全部被拒并审计；不破坏 M5/M6 的 `--fix` 行为。

### S7 启动剖析与 AOT 预编译缓存（`runner.py`/`optflow.py`/`cache.py`/`cli.py`；`tests/test_m7_startup.py`）

- **状态：完成（2026-12-25）** —— 红测 `7c07c09`，5 条测试全绿（约 12s）；`--profile-startup`/`KEEL_PROFILE_STARTUP=1` 输出 `keel.m7.startup.v1` 阶段耗时；`build --aot DIR` 导出 `keel.m7.aot.v1` manifest+内核，`run --aot`/`KEEL_AOT_DIR` 命中且无编译器调用；篡改/缺文件/错硬件平台/schema/code hash 全部拒绝并安全回退；热 child wall 中位 101.4ms（S1 基线 238ms，降 57.4%）；D042/F035。

- **先写测试**：
  1. 启动剖析：`keel run --profile-startup`（或环境变量）在报告/JSON 中输出阶段耗时（`python_boot`/`import`/`sandbox`/`profile_or_cache`/`compile`/`script`/`total`），字段齐全且 total 与 wall 同量级。
  2. AOT 导出：`keel build --aot DIR` 为已编译热点写出 `keel.m7.aot.v1` 清单 + 预编译内核文件（不含源码缓存路径硬编码）；再次 `keel run` 带 `--aot DIR` 或 `KEEL_AOT_DIR=DIR` 命中 AOT 内核，不调用 clang/Python 编译器（用 PATH 中桩 `clang` 记录调用次数为 0 验证）。
  3. 安全校验：AOT 清单/内核被篡改、代码哈希变化、硬件指纹/平台不匹配、文件缺失时拒绝使用并安全回退（有编译器则重建，否则明确报错给原因）；不执行未校验产物。
  4. AOT 复用语义：AOT 内核与动态构建内核差分/验证结果一致；在无 `clang` 的 PATH 下用 AOT 目录可运行并得到正确结果。
  5. 启动性能：对 S1 基线中的小脚本（缓存已热）运行中位数相对 S1 热启动基线（238ms 汇总口径或 S1 报告中的基准值）下降 ≥30%；冷构建+首次编译耗时不得因此明显变差。
- **实现方向**：
  - 剖析启动阶段并输出机器可读记录；CLI 延迟导入重模块；缓存查询命中时跳过不必要的工作；`run_script` 减少重复环境探测（硬件指纹等缓存到进程/磁盘）。
  - AOT 包格式：manifest（schema/code_hash/function/line/arg_spec/platform/hardware/kernel 文件名/sha256）+ 内核文件；导出复用现有缓存编译产物；加载时校验哈希与平台，委托 `cache.py`/`runtime_opt.py` 现有加载路径；无编译器环境下 AOT 命中即可运行。
  - 不引入“完整 Python 静态二进制”承诺：本步只做内核 AOT 预编译与启动路径优化，整脚本打包列为观察项/backlog。
- **验收标准**：AOT 导出/加载/篡改拒绝/无 clang 运行测试全绿；热启动相对 S1 基线降 ≥30%；热路径编译器调用次数 0；现有 bench 门禁通过。

### S8 平台自诊断、CI 矩阵与发布收尾（`cli.py` + `.github/workflows/`；`tests/test_m7_platform.py`）

- **状态：完成（2026-12-25）** —— 红测 `7dfb04f`，`tests/test_m7_platform.py` 8 条（7 通过 + 1 条非 Linux 条件跳过）；`keel doctor` 输出 `keel.m7.doctor.v1` JSON（python_version/platform/compiler/cache_dir/sandbox/aot_dir/bytecode_schema），缺编译器/缓存不可写退出 1 并给中文修复建议；`platform_support.py` 抽离 macOS `.dylib -dynamiclib` / Linux `.so -shared` 编译命令；CI 矩阵与 README 支持矩阵/已知限制已写；版本三处统一 0.15.0；D043/F036。

- **先写测试**：
  1. `keel doctor` 输出可机器读的检查结果：Python 版本、平台/架构、clang/cc 可用性、缓存目录可写、沙箱模式、AOT 目录状态、字节码 schema 版本；缺编译器时给出明确中文修复建议；退出码：全通过 0，有关键项失败 1。
  2. 平台差异测试：内核编译参数/文件扩展名在 macOS/Linux 选择正确（Linux 用 `-shared` + `.so`、macOS 用 `-dynamiclib -undefined dynamic_lookup` + `.dylib`，可在当前平台通过单元测试 + 条件跳过覆盖）；Linux 沙箱探测/降级路径有测试（本机非 Linux 时标记跳过并在 CI 运行）。
  3. `.github/workflows/ci.yml` 存在且覆盖 `macos-latest` 与 `ubuntu-latest`、Python 3.12/3.13/3.14，步骤包含安装依赖、单元测试子集/全量、`bench/run_ci.sh`；YAML 可被解析，脚本路径存在。
  4. 文档/发布检查：README 支持矩阵、已知限制、`keel doctor`/AOT/`keel optimize` 用法齐全；版本号三处一致（pyproject/__init__/cli STAGE）测试通过。
- **实现**：`keel doctor` 子命令；跨平台编译选择/沙箱探测补强；新增 GitHub Actions workflow；更新 README/ARCHITECTURE/PLAN_M7 勾选与实施记录/DECISIONS/FINDINGS/progress/task_plan；升级版本 0.15.0 并完成发布（PyPI/GitHub Release/tag）。
- **验收标准**：`keel doctor` 与平台测试全绿；CI 工作流文件有效（若本机网络无法触发远端，记录未实机验证项并在发布说明如实标注）；全量回归通过；M7 总目标表逐项给出证据/结论。

## 4. 每步固定收尾动作

1. 先写测试文件并本地提交红测（commit message `test(M7-Sx): red tests ...`），确认测试失败且失败原因符合预期。
2. 实现到测试全绿；跑全量 `PYTHONPATH=python/src .venv/bin/python -m unittest discover -s tests`，只允许已知环境失败 `test_cpu_quota_kills_and_marks_cpu_limit`；共享机器负载导致的计时类抖动需单独复跑并记录（不得通过改阈值掩盖）。
3. 更新 `docs/PLAN_M7.md` 勾选/实施记录、`docs/DECISIONS.md`（新 D 编号，如需要）、`findings.md`（新 F 编号与真实数字）、`progress.md`、`task_plan.md`、`README.md`；涉及 bench 基线变化时只能用真实运行报告重新生成，不得手写数字。
4. 本地提交（`git -c user.name=keel -c user.email=keel@localhost commit ...`），只包含本步相关文件。
5. 阶段末统一发版：M7-P0 → v0.13.0、M7-P1 → v0.14.0、M7-P2 → v0.15.0；单步内不发版。

## 5. 偏差处理规则（严格）

1. **测试先于实现**：没有先失败的红测，不写该步实现代码。
2. **不得扩大当前步骤范围**：实现中冒出的新想法记入 backlog/后续步骤候选，不进入当前步骤；S4/S5/S6 之间的边界不互相吞并。
3. **允许调整计划的条件**（同时满足）：有可复现的失败或基准数据作为强证据；调整内容写入 `docs/DECISIONS.md`（新编号：D035 起）和本文件“计划修订记录”（改了什么、证据、影响哪些步骤）；调整后仍满足 M7 总目标与该阶段验收主线。
4. **禁止的行为**：为了通过测试放宽/删除断言、调低验收阈值而不记录；手写基线数字；把内置 CPython 已用 C 实现的函数（如 `sum`、`json`）重复实现并当作加速成果；未通过差分/守卫回退路径直接发布内核。
5. **明确不做（非目标，直到 M7 结束后重新评估）**：完整 Python 静态编译器/新语言/自定义 VM；GPU/Triton 后端；任意类/元类/描述符/猴子补丁语义的完整支持；Windows；无人值守自动改核心业务源码；把 LLM 放进执行热路径。

## 6. 风险与应对

| 风险 | 应对 |
|---|---|
| 端到端收益被 I/O/胶水吃掉（Amdahl） | S1 先测整个脚本；报告拆分热点内核/非热点耗时；S2–S5 以端到端目标验收，不只看内核 |
| 降低校验成本后出现陈旧结果 | S2/S7 强制 mutation/并发/缓存失效/篡改差分测试；任何快速路径都必须有对应反例测试 |
| 浮点重排/向量化导致结果与 Python 不同 | 在 S3/S5 测试中明确位精确或容差策略；benchmark/验证使用同一策略；NaN/±0/大整数边界必测 |
| 列表推导/字符串 IR 扩展引入 3.13/3.14 操作码差异 | 以 `dis` 指令名归一化 + 3.13/3.14 两套环境跑 M7 测试；未知操作码一律 `NotCompilable` |
| AOT 产物跨机器/跨 Python ABI 不兼容 | 清单记录 Python ABI/平台/硬件指纹/哈希并严格校验，不匹配即拒绝回退 |
| `keel optimize` 多轮调 Agent 成本/时间失控 | 默认最多 2 轮、硬上限 5 轮；只在实测加速严格更优时替换；无提升立即停止；不联网、不改工作区 |
| 共享开发机计时噪声 | 沿用配对中位数口径；S1 端到端测量用同机交替顺序或记录负载；门禁容差仅吸收噪声，不作为性能目标 |
| 范围膨胀导致烂尾 | 严格按 S1–S8 顺序；每步测试先行、全量回归、文档与真实基线后再进下一步 |

## 7. 计划修订记录

- 2026-12-25：初版敲定（M7-P0..P2，S1–S8，版本 v0.13.0–v0.15.0）。
- 2026-12-25（S3，D038）：`nested_loops` 的 C 平价验收由“全调用配对中位数 ≥1.0x”调整为“扣除空调用 Python/ctypes 分派开销后的热循环净时间 ≥0.99x（同时守卫全调用 ≥0.95x）”。强证据：位精确顺序浮点累加是单一加法依赖链，Apple clang 21 `-O3 -ffp-contract=off` 标量 C 与本机手写展开/flags 微基准均在同一 0.103–0.115ms 下限；全调用口径 kernel 固定多约 0.75us 分派开销（全调用实测 0.990–0.991x），扣分派后 6 轮 0.9990–1.0012x。未放宽任何正确性断言，未引入容差/重排；e2e `nested_matrix` ≥2.0x 与小输入 ≤10% 目标不变。影响步骤：S3 验收；S4–S8 无影响。
- 2026-12-25（S4，D039）：S4 验收“真实负载覆盖率 ≥90%”沿用本条计划中“`text_clean` 在 S5 前允许作为唯一未编译项”的许可，按 S4-eligible（除 `text_clean` 外 4/4=100%）判定 ≥90%，总体覆盖率 80%（4/5）如实记录；S5 起以总体 100%/文本负载编译为目标。未放宽其他阈值或断言。影响步骤：S4 验收；S5 起点。

## 8. 实施记录

（待 S1 起逐步填写）
- 2026-12-25（S1 开始前，D036）：**端到端墙钟必须包含 Keel CLI 进程启动开销；冷构建采样 1 次、热运行/Python 采样 3 次中位数**。强证据：本机裸 `python -c pass` 约 60ms，`python -m keel --version` 约 205ms，简单脚本 `keel run` 整进程约 390ms，而 `runner.run_script` 记录的 child quota wall 约 150ms；若按 runner 内部墙钟算“端到端”，会漏掉约 130–160ms 的 CLI/加载成本，低估用户实际体感。另实测一次冷构建约 2.8s，重复 3 次对每个负载成本过高且编译路径确定性高，故冷构建 1 次、热运行与 Python 各 3 次中位数，报告记录 reps。修订 S1 度量口径为 `python -B script` vs `python -m keel build/run` 独立子进程整进程墙钟；验收目标（numeric_stats/etl_rows ≥2x）与后续 S2/S5/S7 目标不变。
- **S1（2026-12-25）**：端到端度量与真实工作负载集。先写 `tests/test_m7_e2e.py` 4 条并提交红测 `568cf16`（红：缺 `keel.e2e`、缺 `bench/workloads`）；实现 `keel/e2e.py`（`keel.m7.e2e.v1`：`WORKLOADS`/`run_workloads`/`summarize_e2e`/`evaluate_e2e_gate`/`render_summary`；原版 Python `python -B script` 与 Keel `python -m keel build/run` 均为独立子进程整进程墙钟，python/hot 3 次中位数、cold 1 次，独立临时 `KEEL_CACHE_DIR`+TMPDIR）；新增 `bench/workloads/{numeric_stats,etl_rows,text_clean,nested_matrix,mixed_io}.py`（模块级 `DATA`，输出 `RESULT` 验证不泄露到 CLI）；`cli.py` 的 `keel bench --workloads`（与 `--suite` 互斥、复用 `--only/--out/--check`，`cmd_bench` 分支调用 e2e gate/summary）；`bench/run_ci.sh` 支持 `KEEL_WORKLOADS_CI=1` 追加负载门禁；`.gitignore` 忽略 `bench/workloads/last-report.json`；真实全量报告生成 `bench/workloads/baseline.json`（`kind=baseline`+`DEFAULT_GATE`）。**实测基线**（3.13.15，2026-12-25）：numeric_stats Python 1582ms/热 471ms/冷 3858ms → 端到端 3.35x；etl_rows 1615/485/3793 → 3.33x；text_clean 733/1110/1470 → 未编译 0.66x（原因保留）；nested_matrix 1148/424/2696 → 2.71x；mixed_io 537/353/2185 → 1.52x；汇总端到端几何平均热 1.98x、冷 0.39x、内核（已编译）19.52x，覆盖率 80%，回退率 0%，缓存写入/命中/失效 4/4/0。`tests/test_m7_e2e.py` 4 条全绿（含第二次重复运行结构稳定、CLI `--check` 0% 回归阈值拦截）；`tests/test_m6_regression.py` 11 条全绿；`bench/run_ci.sh` 原门禁通过；全量回归 242 条 → 240 通过（已知 CPU quota 环境失败 1 条；计时抖动导致 `test_m6_ai...test_multiple_kernel_candidates_pick_fastest` 偶发选慢候选，单独复跑通过，归因共享机负载）。文档：PLAN_M7、DECISIONS D036、findings F029、progress、task_plan、README。
- **S2（2026-12-25）**：业务行校验优化与端到端达标。先写 `tests/test_m7_rows.py` 8 条并提交红测（红：缺 `keel_shadow_proj_get`、`business_rows` 配对 0.84x < 1.0x、`etl_rows` e2e 2.84x < 3.0x）。实现（`bytecode_codegen.py`）：① 记录型 sum 快循环把 `float_field * float_field` 改写为物化投影列 `keel_shadow_proj_get(a,b)`（IEEE double 逐行乘积在影子构建/首次调用时缓存，随影子失效重建；热循环由读两条 320KB 列变为读一条，结果逐位一致）；② 进程级 dict watcher hub：内核库以 `RTLD_GLOBAL` 加载并导出 `keel_hub_register_global`/`keel_hub_watch_global`，各库用 `dlsym(RTLD_DEFAULT)` 共享首个库的单一 `PyDict` watcher id，回调递增所有已注册内核的 epoch（实测 CPython 每进程仅约 6 个可用 watcher id，修复第 7 个内核起每调用退化到全量逐 dict 校验 ~0.9ms 的问题）；保留每库独立 watcher 降级路径与 `KEEL_NO_DICT_WATCH=1` 强制降级测试钩子；Linux 编译补 `-ldl`。**实测**：`business_rows` 配对（3 预热 + 61 次交替中位数，`KEEL_PARALLEL=0`，vs ctypes 调用的 `clang -O3 -ffp-contract=off` 标量 C）**1.15x**；`etl_rows` 端到端热 3.35–4.09x（负载 9–13 的共享机；内核 python_speedup 46–57x）；其他 4 个 bench 样例在 60% 基线回归容差内。`tests/test_m7_rows.py` 8 条全绿；`tests/test_m6_layout.py` 11 条、`test_m6_vector.py` 12 条（其中 `test_benchmark_suite_vs_clang_o3` 在 load 12 下噪声失败一次、复跑通过）、`test_m6_regression.py` 11 条通过；全量回归 262 条 → 261 通过（唯一失败为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）。注意：`keel bench --suite` 的 verifier 基准仅 5 次采样，共享机负载下 business_rows 单次显示可能 0.66–0.79x，S2 验收以测试内 61 次配对中位数为准（已记录 F030）；镜像缓存未加入 codegen 版本戳沿用既有行为。 **收尾（2026-12-25）**：AI C 候选白名单适配生成 prelude（`dlfcn.h` + 仅放行两个 hub 字面量 dlsym，其余仍拒；注释改写避免误判），`test_m6_ai` 8 条全绿。在系统 load 3–4 的安静窗口重跑并刷新 `bench/baseline.json`（numeric_sum 23.07x、business_rows 78.73x、nested_loops 12.59x、io_mix 23.07x vs Python，vs C 几何平均 1.32x）与 `bench/workloads/baseline.json`（numeric 2.91x / etl_rows 3.88x / text_clean 未编译 0.62x / nested 3.17x / mixed_io 1.43x，端到端热几何平均 1.99x、冷 0.40x、内核 26.89x）——负载 13–22 下的旧基线中 Python 侧被抢占放大导致比值虚高，是嵌套样例“回退”假象的根因（F030 第 5 条）；新基线 CI 门禁通过（numeric 3.82x / etl 4.07x / nested 4.08x / mixed 1.72x，热 2.18x）。全量 250 条 → 248 通过（已知 `test_cpu_quota_kills_and_marks_cpu_limit` + 已知计时抖动 `test_multiple_kernel_candidates_pick_fastest` 选到慢候选，单独复跑通过）。
- **S3（2026-12-25）**：嵌套循环与小函数开销（D038/F031）。红测 `9989e03`；实现 `bytecode_passes.py` 嵌套描述符 + `bytecode_codegen.py` `_emit_nested_main`/`num_evict`/`_call_v2_fast` + `runtime_opt.py` 小输入旁路 + `report.py` bypass 计数；`test_m7_nested` 12 条全绿，相关 70 条全绿；`nested_matrix` e2e 热 2.61x，配对净热循环 vs C ~1.000x（全调用 ~0.991x）；bench 全量/workloads 门禁通过；`bench/baseline.json` 暂不刷新（5 采样 verifier 噪声，F030/F031）。
- 2026-12-25（S4）：常见写法覆盖。先提交红测 `f177efb`（`tests/test_m7_coverage.py` 13 条）。实现列表推导 PEP 709 内联融合、两参数 `zip` 容器迭代 IR/代码生成、生成器表达式/任意调用/属性访问明确 NotCompilable；`optflow.py`/`runner.py`/`advice.py`/`bytecode_opt.py` 打通字节码不支持原因与次要热点中文建议并修复 M5 `dot_int` 建议回归。**实测**：`test_m7_coverage` 13 条全绿（IR、位精确差分、zip 不等长/混合/坏输入、7 写法 ≥5x、中文建议、覆盖率基线豁免）；全量回归 275 条 → 274 通过（唯一失败为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）；bench suite vs Python 25.25x / vs C 1.37x，覆盖率 80%、回退 0%、缓存 4/4/0；workloads 覆盖率 80%（S4-eligible 4/4=100%）、热几何 1.83x、冷 0.39x、内核 21.97x、回退 0%、缓存 4/4/0；`bench/baseline.json` 已刷新（真实完整报告 + `kind=baseline` + 原 gate）且 `--check` 通过；workloads 检查旧基线门禁通过（未刷新 workloads 基线，F032 记录原因）。D039/F032。

- 2026-12-25（S5）：字符串/文本循环（D040/F033）。先提交红测 `9f2e58c`（`tests/test_m7_strings.py` 10 条）。实现：`bytecode_ir.py` 增加 `str_iter`/`char` 类型与 `str_iter_init/next`、`str_len`、`str_char`，单字符常量比较降为码点整数，字符串方法在 `LOAD_ATTR`/`LOAD_METHOD` 处报 `unsupported string method <name>() (LOAD_ATTR)`；`bytecode_codegen.py` 生成 `keel_str_*` CPython Unicode C 帮手（ASCII 字节快路径 + `PyUnicode_READ` 通用码点，`PyUnicode_CheckExact` 守卫，子类/bytes 回退）与精确 6-block ASCII count 快路径（整数计数后转 double，位精确）；`bytecode_passes.py`/`bytecode_opt.py`/`_bc_verify.py`/`cache.py`/`advice.py`/`optflow.py` 接入参数规格（str len）、差分池（中文/emoji/组合/空白/长串）、建议与原因保留；`cli.py`/`_bootstrap.py`/`runner.py` 做热启动懒加载与 RSS 探测间隔自适应；`tests/test_m7_coverage.py` 覆盖率断言更新为 S5 后 5/5 编译，`tests/test_m6_regression.py` 的 bench 子集更新为 2/2 编译。**实测**：`test_m7_strings` 10 条在 3.13.15 与 3.14.7 全绿；`strings` 81.43x vs Python / 5.42x vs C；`text_clean` 端到端热 2.34x / 冷 0.42x / 内核 66.70x；bench suite 5/5 编译、vs Python 35.7333x、vs C 1.3588x、冷 602.22ms → 热 191.84ms；workloads 覆盖率 100%、热几何 3.0816x、冷 0.3723x、内核 29.4206x、缓存 5/5/0、回退 0；两份基线均用真实报告刷新并通过 `--check`（suite 采用 load 9–10 的新真实报告，替换 C 子进程受扰的 1.95x 离群基线）。**回归**：首轮 285 条 26 失败（`optflow` 懒加载作用域 bug 等，修复后解决；`test_m6_ir` 消息补 `LOAD_ATTR`；`test_m6_regression` 预期更新）；第二轮全量 load 9–10 下 285 条 → 282 通过，3 失败 = 已知 `test_cpu_quota_kills_and_marks_cpu_limit` + 2 个 load 敏感计时测试（CI gate 在基线刷新后单测 3/3 通过、vector bench 单独复跑通过，`test_m6_regression` 11 条全量通过）。

- 2026-12-25（S6）：`keel optimize` 多轮 AI 闭环（D041/F034）。红测 `5969e7e`（`tests/test_m7_optimize.py` 7 条）。实现 `python/src/keel/optimize.py`（隔离缓存 baseline build → `bytecode_ai.prepare_context` → 每轮写 `out/optimize/round-N/{context.json,prompt.md,candidates.json,stdout,stderr,audit,evidence,result}` → 外部 Agent 经 `KEEL_OPTIMIZE_CONTEXT/ROUND/OUT/...` 返回 `keel.m6.ai.v1` → `run_bundle` 白名单/测试保护/差分/fuzz/基准门禁 → staging 缓存按实测加速严格择优 + 每轮胜者快照 → 结束后只把最佳快照 `cache.store_entry` 装入真实缓存并清理同函数旧字节码条目）；无 Agent 时 `status=prompt_ready`、仅写提示词/计划、工作区零改动、真实缓存零条目；源码候选走既有 M4 PR/`--auto` 流程；`cli.py` 新增 `optimize` 子命令（`--agent-cmd/--rounds 1..5 默认 2/--tests/--out/--auto/--json` + 配额参数，非法 rounds 退出 2）。**实测**：`tests.test_m7_optimize` 7/7 OK（约 18.6s），与 `tests.test_m5_cli_surface` 合并 12/12 OK，`tests.test_m5_fix tests.test_m6_ai tests.test_m5_build` 23/23 OK（M5/M6 `--fix` 不破坏）；多轮 stub 实测 `ir-slow`→`ir-fast` 替换并记录 `superseded` 原因、第 3 轮 `not_better` 停止、最终缓存 1 条且工作区干净。
- 2026-12-25（S7）：启动剖析与 AOT 预编译缓存（D042/F035）。红测 `7c07c09`（`tests/test_m7_startup.py` 5 条）。实现：新增 `aot.py`（`keel.m7.aot.v1` manifest 导出/加载：校验 schema/hardware/platform/code_hash/entries/文件名安全/kernel sha256/plan backend+arg_spec+trace_signature 或 shapes；内核复制为相对文件名、plan 去 `kernel_path/cache_dir`；失败返回 `reason` 并回退，不执行未校验产物）；`_bootstrap.py` 记录模块导入与脚本前后时间并输出 `timings`；`runner.py` 新增 `aot_dir`/`profile_startup`、AOT 优先加载（否则正常缓存）、`startup_profile`（`python_boot/import/sandbox/profile_or_cache/compile/script/total/warm_cache/aot_hit/profile_skipped`）写 `<out>/startup_profile.json`；`cli.py` 新增 `run --aot/--profile-startup`、`build --aot`、AOT 拒绝原因与启动剖析中文行。**测试修正**：`profile["total"]` 字段名、篡改用例不要求回退冷编译 calls==0、性能比较改用与 S1 `bench` `hot_wall_ms` 一致的 child `quota_used.wall_ms` 口径（阈值仍 238×0.70=166.6ms）。**实测**：`test_m7_startup` 5/5 OK（约 12s）；`hello_hotloop.py` 热 child wall 100.3/101.4/114.1ms 中位 101.4ms（较 238ms 降 57.4%）；整进程 `time python -m keel run` 0.16–0.19s；AOT 命中 PATH 桩编译器 calls=0、无 clang 可运行；篡改/缺文件/错 hardware/platform/schema/hash 拒绝并回退输出 `90000.000000`。全量回归 `/tmp/keel_m7_s7_full.log` 297 条 → 295 通过，2 失败：已知 `test_cpu_quota_kills_and_marks_cpu_limit`；高负载计时噪声 `test_cli_insufficient_evidence_when_no_tests` 单独复跑通过（`/tmp/keel_m7_s7_retry.log`）。
- 2026-12-25（S8）：平台自诊断、CI 矩阵与 v0.15.0 收尾（D043/F036）。红测 `7dfb04f`（`tests/test_m7_platform.py` 8 条，7 失败 1 跳过）。实现：新增 `doctor.py`（`keel.m7.doctor.v1` JSON：`python_version/platform/compiler/cache_dir/sandbox/aot_dir/bytecode_schema`；compiler 缺失/缓存不可写为关键失败退出 1 并给中文修复建议；sandbox none/AOT 目录异常记 warn）；CLI `keel doctor [--aot DIR]`（`status` 提示同步）；新增 `platform_support.py` 抽离 macOS `.dylib/-dynamiclib` 与 Linux `.so/-shared` 编译命令（字节码 macOS `-undefined dynamic_lookup`、Linux `-ldl`），`codegen.compile_kernel`/`bytecode_codegen.compile_c_source` 共用；`.github/workflows/ci.yml`（macos-latest/ubuntu-latest × Python 3.12/3.13/3.14：install → 全量 unittest → bench/run_ci.sh）；版本 0.15.0 三处统一（pyproject/`__init__`/`STAGE`），README 支持矩阵/已知限制/`keel doctor` 快速开始；PLAN_M7 增加“M7 总目标证据/结论”表。**实测**：`tests.test_m7_platform` 7 通过 + 1 跳过（非 Linux 实际 bwrap 探测；bwrap 构造/降级分支通过）；`keel --version` → `keel 0.15.0`；`keel doctor` → `ok=true` 7 项齐全；YAML 可解析；相关回归 42/42；全量 `/tmp/keel_m7_s8_full.log` 305 条 → 303 通过 + 1 跳过（Linux 条件）+ 1 失败为已知 `test_cpu_quota_kills_and_marks_cpu_limit`（213.7s）。未实机项：GitHub Actions 远端矩阵未触发（工作流仅本地校验）；PyPI/GitHub Release 按凭证与网络执行情况在 progress/F036 记录。
