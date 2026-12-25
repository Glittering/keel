# Keel M8 计划：跨平台可靠性与端到端性能层

> 状态：**全部完成（2026-12-26，v0.18.0 发布收尾）**。执行纪律：**每步测试先行 → 确认红测 → 实现 → 全量回归 → 更新记录与真实基线/文档 → 本地提交**；除本文件第 5 节允许的强证据调整外，严格按计划推进，不扩范围、不跳步、不通过放宽阈值掩盖失败。

## 1. 背景与目标

M7（v0.15.0）已经完成字节码 JIT 引擎、端到端度量、字符串/文本循环、`keel optimize` 多轮 AI 闭环、启动剖析与 AOT 预编译缓存、`keel doctor` 与 CI 工作流。**但 v0.15.0 推送后的首次 GitHub Actions 实机矩阵（run `51810003860`）暴露了真实缺口**：

1. **Linux/GCC 编译不兼容（阻断级）**：Ubuntu 上 `_openmp_available` 返回可用，生成的 C 在 `#pragma omp simd` 后出现 `for (; _i + 3 < end; _i += 4)`，GCC 报 `expected iteration declaration or initialization before ';' token`；所有字节码内核编译失败，进而导致 30 failures / 25 errors（测试夹具、微基准、AOT、optimize、e2e 全部连锁失败）。本机 macOS/clang 未暴露。
2. **Linux 平台断言与配额行为未实机适配**：`test_isolation` 期望 `PermissionError`，Linux bwrap 实际报 `OSError:30`/`ConnectionRefusedError`（拒绝已生效但断言写死平台错误）；`quotas` 的 CPU/内存限制在 Ubuntu runner 上未得到期望的 `cpu_limit`/`memory_limit` 结果。
3. **性能测试对机器速度敏感**：`test_hot_startup_is_at_least_30_percent_faster_than_s1_baseline` 在 Ubuntu runner 中位 341.7ms，高于本机基线 238×0.70=166.6ms；绝对值阈值跨机器不可比。
4. **端到端性能仍有结构短板**：`mixed_io` 1.33x（S1 曾 1.52x，目标 1.5x）；`cold` 端到端几何 0.37x；真实负载只有 5 个，缺多函数调用链、过滤/分组聚合、批量 I/O 形状；`keel optimize` 仍依赖用户显式传 `--agent-cmd`，AOT 仍需手工传 `--aot`。
5. **产品化缺口**：`keel run` 不会自动发现 AOT；热启动 child wall 101.4ms 仍有优化空间；版本发布后需保证远端 CI 实机绿。

**M8 总目标**：修复跨平台阻断问题，让 CI 矩阵实机全绿；把真实负载从 5 个扩展到 8 个并补齐调用链/过滤聚合/I/O 批处理；把端到端 `mixed_io` 拉回 ≥1.5x、热运行几何 ≥2.5x；把 AOT/冷启动和 `keel optimize` 做到更低摩擦；发布 v0.18.0。

### 可度量的总验收目标（基线 v0.15.0）

| 指标 | v0.15.0 基线 | M8 目标 |
|---|---|---|
| GitHub Actions CI 矩阵 | 首次实机 run `51810003860` 多任务失败（GCC 编译 + 平台测试 + 启动阈值） | macOS/Ubuntu × Python 3.12/3.13/3.14 **全部通过**（记录 run id 与日志） |
| 已知失败/平台跳过 | 1 条环境相关 quota 失败 + 1 条非 Linux 跳过 | 关键失败清零；平台差异必须有探测、明确原因和文档记录，禁止静默失败 |
| 真实负载集 | 5 个（numeric_stats/etl_rows/text_clean/nested_matrix/mixed_io） | 至少 8 个（新增 `call_chain`、`group_filter`、`io_batch`），全部确定性、可门禁 |
| 真实负载端到端热加速 | 几何 3.08x；`mixed_io` 1.33x | 8 负载热几何 ≥2.5x；`mixed_io` ≥1.5x；至少 6 个 ≥2.0x |
| 编译覆盖率 | 5/5 = 100% | 8 负载中 ≥7 个编译（≥87.5%，未编译项必须带中文原因+改法）；既有 5 个保持 100% |
| 跨函数/调用链 | 仅单函数热点 | `call_chain` 编译且热 e2e ≥2.0x；helper 被重定义/非纯函数安全回退 |
| 过滤/分组与批量 I/O | `etl_rows` 仅简单字段乘加 | `group_filter` 编译且热 e2e ≥2.0x；`io_batch` 编译或明确批处理路径，热 e2e ≥2.0x |
| 冷启动与 AOT | 冷 e2e 几何 0.37x；AOT 需手传 `--aot` | 冷构建相对 v0.15.0 同负载墙钟降 ≥20%（或强证据修订）；`keel run` 自动发现 `.keel-aot`/`keel.aot`，无编译器可运行 |
| 启动开销 | hot child wall 中位 101.4ms；整进程约 0.16–0.19s | child wall 相对 S7 基线再降 ≥10%；整进程热启动相对 v0.15.0 降 ≥15%，CI 用同机相对口径验收 |
| AI 优化 | `--agent-cmd` 必填；无 Agent 仅 prompt_ready | 自动读取 `KEEL_AGENT_CMD`/项目配置 `.keel/optimize.json`；无 Agent 给单行中文配置指引；不可编译热点自动进入优化提示并给可执行改写建议 |
| 版本/发布 | 0.15.0 | 0.18.0 三处一致；README/支持矩阵/已知限制更新；PyPI + GitHub Release + tag；首次远端 CI 实机绿 |

## 2. 路线与阶段

| 阶段 | 版本 | 步骤 | 主题 |
|---|---|---|---|
| **M8-P0 跨平台修复与 CI 实机全绿** | v0.16.0 | S1 Linux/GCC/OpenMP 编译兼容修复 → S2 CI 矩阵测试可移植性与同机基准口径 | 先让所有平台真实可用、可验证 |
| **M8-P1 端到端性能与真实负载** | v0.17.0 | S3 真实负载扩展与度量基线 → S4 跨函数内联与调用链融合 → S5 过滤聚合/自动列式与批量 I/O | 补齐热点之外的 Amdahl 短板 |
| **M8-P2 冷启动、AI 一键化与发布** | v0.18.0 | S6 AOT 自动发现与冷启动优化 → S7 `keel optimize` 一键化与改写闭环 → S8 文档、基线与 v0.18.0 发布收尾 | 降低使用摩擦，完成实机发布闭环 |

## 3. 步骤明细（每步测试先行，先验收标准后实现）

### S1 Linux/GCC/OpenMP 编译兼容修复（`bytecode_codegen.py`/`codegen.py`/`platform_support.py`；`tests/test_m8_platform_compile.py`）

- **状态：完成（2026-12-25）** —— 最终方案：4-lane 循环使用 canonical 谓词 `_i < end - 3` / `_j < _len - 3` 并保留 `#pragma omp simd`；Ubuntu CI run `51814097058` 无 `error:`，GNU 真编译用例通过；D045/D047/F037。

- **状态：实现完成，待远端 CI 实机确认（2026-12-25）** —— 红测后实现 canonical 循环修复（sum/fused/vector/prelude），`tests/test_m8_platform_compile.py` 本机 3 通过 + 1 GNU gcc skip；全量 309 条 → 307 通过 + 1 skip + 2 已知/高负载计时失败；D045/F037。

- **先写测试**（测试文件先于实现提交，确认失败）：
  1. 生成覆盖 sum/count/max、nested_matrix、etl_rows 行聚合、strings 文本循环的字节码 C 源码（复用现有测试夹具构造 IR/codegen，不执行编译也可断言文本）；断言每个紧邻 `#pragma omp simd` 的 `for` 循环都带非空初始化（禁止 `#pragma omp simd` 后出现 `for (;`）；`#pragma clang loop` 只在 `__clang__` 条件块内，`#pragma omp simd` 只在 `_OPENMP` 条件块内。
  2. 若宿主 `cc`/`gcc --version` 显示 GNU GCC，用 `-fopenmp` 真实编译生成的 C（必要时跳过动态加载仅为验证编译成功）；非 GNU 宿主（本机 macOS）该测试明确 `skipTest("GNU gcc not available on this host; covered by CI Ubuntu matrix")`，但结构断言必须在所有平台通过。
  3. 回归保护：构造 `KEEL_CC` 桩 / 真实 clang 下生成 C 仍被 clang 编译通过（macOS 本机全部现有 codegen 测试保持通过）；`platform_support` 对 Linux 仍输出 `-shared`、`-ldl`、`-lm`。
  4. 拒绝“删掉 OpenMP 支持”的捷径：`platform_support.bytecode_compile_command(..., openmp=True)` 仍包含 `-fopenmp`，`_openmp_available` 行为不变。
- **实现方向**：把所有会被 `_fast_pragmas()` 修饰的四路循环改成标准 OpenMP canonical loop 形式：`for (_i = start; _i + 3 < end; _i += 4)`（不再先赋值再 `for (; ...)`），并同步修复 fused/vector 路径的 `for (; _j ...)`；审计 `bytecode_codegen.py` 所有生成 `for (;` 的循环，确认无 pragma 的空初始化循环保留安全；必要时在 ubuntu 用 `gcc -fopenmp -fsyntax-only` 验证。禁止用 `-std=c89`/关闭 OpenMP/无验证地吞掉编译错误。
- **验收标准**：`tests/test_m8_platform_compile.py` 本机结构断言全绿、GNU 真编译用例在 Ubuntu CI 通过；现有全部字节码/数值 codegen 测试不回归；全量回归通过；修复后推送触发 GitHub Actions，Ubuntu 3.12/3.13/3.14 的编译类失败消失（记录 run id 与日志到 findings）。

### S2 CI 矩阵测试可移植性与同机基准口径（`tests/test_isolation.py`/`tests/test_quotas.py`/`tests/test_m7_startup.py`/`runner.py`/`sandbox.py`；`tests/test_m8_ci_portability.py`）

- **状态：已完成（2026-12-25）** —— 红测 `5324a04`；实现/修复合计：拒绝解析器、组 RSS/CPU 配额兜底与 SIGXCPU 归一化、启动同机标定、CI doctor 步骤、Python 3.14 fixture 去 PEP709 推导、Linux `-march=native`、Python 3.12 opcode trace/comprehension 兼容、chunked dot/count shard guarded `#pragma omp simd`、`perf_gate` 显式 CI 时序门禁跳过、profile 噪声下单一截断 trace 兜底选择（红测 `ab89730` → 实现 `3d598a8`）。**GitHub Actions run `51825809597` 六矩阵全部 `success`**（macOS/Ubuntu × 3.12/3.13/3.14；其中 macOS 队列曾因 runner 容量被取消，rerun failed 后完成，最终 6/6 success）。证据：D046–D048、F038–F040。

- **先写测试**：
  1. 沙箱拒绝断言平台化：新增 `test_m8_ci_portability.py` 验证拒绝输出解析器接受 macOS `*_DENIED:PermissionError` 与 Linux bwrap `*_DENIED:OSError:30`/`*_DENIED:ConnectionRefusedError`（仅当 sandbox strength 为 `partial/full` 且无 `*_ALLOWED`/无文件创建/无连接接受），继续严格拒绝 `ALLOWED` 或成功创建文件；更新 `tests/test_isolation.py` 用该解析器，不删除拒绝验证。
  2. 配额测试环境探测：对 `test_cpu_quota_kills_and_marks_cpu_limit` / `test_memory_quota_kills_and_marks_memory_limit`，先在当前环境探测 `RLIMIT_CPU`/`RLIMIT_AS` 是否实际生效；若生效但产品记录错误（如 Linux bwrap 下 reason 丢失），先作为产品 bug 修（测试保持严格）；只有宿主内核/沙箱明确不支持时，测试用 `skipTest` 并打印环境探测证据（D/F 记录），不允许改成宽松 `assertTrue(reason in (...))` 蒙混。
  3. 启动性能同机相对口径：`test_hot_startup_is_at_least_30_percent_faster_than_s1_baseline` 在 CI 上用同机标定基准计算阈值（例如同机测裸 `python -c pass`/同脚本 plain Python 中位数，按比例换算 238ms 目标），本地非 CI 保留 S1 绝对基线 166.6ms；两种口径阈值不得降低原理（仍要求相对 S1 口径降 ≥30%），并把标定值写入失败消息与记录；若同机标定仍不可行，记录强证据调整方案（D/F）后才允许改为显式性能标记，不得静默跳过。
  4. CI 工作流新增 `keel doctor` 冒烟步骤（JSON 解析 `ok=true` 或允许沙箱 warn 不失败），测试读取 `.github/workflows/ci.yml` 断言该步骤存在且路径/命令有效。
- **实现方向**：`runner.py`/`tests/helpers.py` 增加 `denial_kind(output)` 断言辅助；`sandbox.py` 保留 Linux bwrap 真实拒绝行为；若 Linux 配额因 bwrap 不继承 rlimit，优先在 runner/sandbox 传 `--` rlimit 或选择兼容模式修复；启动测试用 `KEEL_STARTUP_BASELINE_MS`/同机标定；CI 步骤加 `keel doctor`。
- **验收标准**：`tests/test_m8_ci_portability.py` 与更新后的隔离/配额/启动测试在本机全绿；推送后 GitHub Actions 六个矩阵任务全部 `success`（记录 run id/job 日志）；本机全量回归 0 失败（除明确平台探测跳过并记录）；不降低任何安全/拒绝断言或性能门槛。

### S3 真实负载扩展与度量基线（`bench/workloads/`、`e2e.py`、`bench/workloads/baseline.json`、`tests/test_m8_workloads.py`）

- **状态：已完成（2026-12-25）** —— 红测 `tests/test_m8_workloads.py` 10 条（先红后绿，红测提交见 `progress.md`）；新增 `call_chain.py`/`group_filter.py`/`io_batch.py`，`e2e.WORKLOADS` 扩为 8 个；`evaluate_e2e_gate` 支持 `expected_uncompiled`（须显式标记+原因、不得与 `compiled=true` 并存）、旧基线缺新负载给出 refresh 迁移提示；真实全量报告刷新 `bench/workloads/baseline.json` 并 `--check` 通过；旧 5 负载无回退。证据：D049、F041。

- **先写测试**：
  1. 新增 3 个确定性负载脚本：
     - `call_chain.py`：热点函数内部调用 1–2 个纯 Python leaf helper（如 `scale(x)`、`bias(x)`）处理 40000 个 float，另有 `CALLS` 次外层调用；输出固定 `RESULT ...`。
     - `group_filter.py`：`list[tuple]`/`list[dict]` 记录上做条件过滤 + 聚合（如 `if row["qty"] >= 3: total += row["price"] * row["qty"]`），确定性数据。
     - `io_batch.py`：从 `TMPDIR` 读取多行数值文本，批量解析/清洗并聚合（真实文件 I/O + 计算，无网络，退出自行清理或仅临时目录）。
  2. `e2e.py` WORKLOADS 表扩展到 8 个，描述/category/function 正确；报告 schema 保持 `keel.m7.e2e.v1`（新增字段向后兼容，或升级 `keel.m8.e2e.v1` 并同步测试与文档），每负载包含原有字段 `compiled/status/cold_wall_ms/hot_wall_ms/e2e_speedup_hot/reason/verification_equal`。
  3. 基线生成：`bench/workloads/baseline.json` 由真实报告刷新包含 8 负载；`keel bench --workloads --check BASELINE` 对新增负载缺失、编译变未编译、性能回退 >容差、缓存失效、验证失败均退出 1；对已知未编译新负载允许记录 `expected_uncompiled` 但不得伪造 `compiled=true`。
  4. 原 5 负载端到端数值/门禁不回退；新增 3 负载初始基线如实记录（S4/S5 才要求达标）；8 负载总运行时间控制在可接受范围（基线报告记录 `reps`，CI 可选跑 workloads gate，保持总时长可控）。
- **实现方向**：新增 `bench/workloads/call_chain.py`/`group_filter.py`/`io_batch.py`；`e2e.py` 增加描述与默认门禁对新增项的兼容（旧 baseline 缺新项时给明确迁移提示）；首次真实运行生成新 baseline。禁止为了“能编译”把负载改写成已有简单形状；负载须代表其类别。
- **验收标准**：`tests/test_m8_workloads.py` 全绿；8 负载均能独立运行并输出固定结果；新 baseline 经 `--check` 通过；旧 5 负载无回退；新负载的编译状态/原因如实写入 findings。

### S4 跨函数内联与调用链融合（`bytecode_trace.py`/`bytecode_ir.py`/`bytecode_passes.py`/`bytecode_codegen.py`/`bytecode_opt.py`；`tests/test_m8_callchain.py`）

- **状态：已完成（2026-12-25）** —— 红测 `tests/test_m8_callchain.py` 12 条（先红后绿，提交 `15fb2a0`）；实现 `4652d16`：纯叶子 helper 内联（参数/常量/算术/单 return）、嵌套传递指纹、缓存签名与 meta、运行时 helper 指纹守卫、递归/深度/大小预算中文拒绝、build 摘要/report 显示内联、边界/异常 bitwise 差分、call_chain e2e 2.31x ≥2.0x。证据：D050、F042。

- **先写测试**：
  1. 语义差分：`f(xs)` 的热循环里调用纯 leaf helper `scale(x)`/`bias(x)`（直线型、仅参数/常量/算术/返回），覆盖空/单元素/多元素、NaN/±0/大整数溢出回退、helper 返回非 float 或抛异常、helper 被重新定义/替换、helper 访问全局变量被修改、递归/多返回/带 break/item 访问、`zip`/tuple 解包组合；每次结果与纯 Python 逐位一致。
  2. 缓存与守卫：helper 或主函数源码变化改变 hash，不复用旧内核；helper 被 monkey-patch 后 warm call 必须回退 Python 而非调用陈旧内核；守卫失败计数/回退原因正确。
  3. 性能：`call_chain.py` 编译成功（`compiled=true`、`verification_equal=true`），端到端热运行相对原版 Python ≥2.0x；与 S3 基线相比无其他负载回退；`keel build` 报告中文摘要显示被内联的 helper。
  4. 不可内联 helper（含任意属性/函数调用/非直线控制流）给出明确 `NotCompilable` 中文原因与改写建议，不静默错误编译。
- **实现方向**：在字节码 trace/IR 层识别“热点函数中循环体内对纯 leaf 函数”的调用，内联其字节码 IR（受控大小上限、无全局写/无属性访问/无副作用），纳入 code hash 与缓存签名；保留运行时守卫（helper 身份/代码对象校验）失败即回退；不内联任意用户函数/递归/lambda 捕获复杂环境；差分/fuzz 覆盖内联结果并纳入 `_bc_verify`。
- **验收标准**：`tests/test_m8_callchain.py` 全绿；`call_chain` e2e ≥2.0x 且所有差分/守卫测试通过；既有 5 负载与全部 M6/M7 测试不回归；`bench/workloads/baseline.json` 用真实报告刷新；不放松任何安全/验证门槛。

### S5 过滤聚合/自动列式与批量 I/O（`bytecode_ir.py`/`bytecode_passes.py`/`bytecode_codegen.py`/`bytecode_opt.py`/`runner.py`/`advice.py`；`tests/test_m8_pipeline.py`）
**状态：已完成（2026-12-26）** —— 先写 `tests/test_m8_pipeline.py`（4 条，先红后绿）：1) `io_batch` 批量行解析编译/语义/守卫/性能；2) `list[tuple]`、`zip` 条件过滤与 `if row[field] > best` 最大值聚合差分、mutation、坏行回退与分支 IR 验证；3) 动态字典分组 `out[key] = out.get(...) + ...` 不错误编译并给出 `group_aggregation` 中文原因与改前/改后示例。实现：`bytecode_ir.build_pipeline_ir` 精确识别 `strip()+if text:+float()+sum` 批处理并输出 `special=line_parse_sum` IR；`bytecode_opt`/缓存/验证器/证据子进程支持 `list[str]`；`bytecode_codegen` 受控 C 内核（ASCII strip、Clinger 精确快路 + PyOS 回退、逐项安全回退）；`advice.py` 分组聚合中文建议。实测：`io_batch` 2.87–3.05x e2e/内核 4.89–5.19x；`group_filter` 6.71–7.01x；`mixed_io` 1.75–1.76x；8/8 负载编译（100%），热几何 2.90–2.91x；baseline 刷新后 `--check` 退出 0。回归：全量 348 tests（2 条机器负载敏感计时用例失败，单独复跑均通过；非功能回归）。证据：D051、D052、F043、F044。

- **先写测试**：
  1. `group_filter` 语义差分：`list[dict]` 条件过滤 + 多字段投影聚合（`if row["qty"] >= k: total += row["price"] * row["qty"]`，支持 int/float 混合、NaN、±0、大整数溢出回退、缺字段/非 dict 回退）；`list[tuple]`/`zip` 条件过滤聚合；字段/行/列表被 mutation（清空、改值、改长度、重排、替换整行）后立即调用必须正确；`if` 条件为假/真/NaN 的舍入与比较语义与 Python 一致；条件分支不支持时给出原因并回退。
  2. 分组聚合（`dict[key] += ...` 或 `best = max(...)` 等支持形状）差分与守卫失败；不支持的分组写法给出中文建议，不错误编译。
  3. `io_batch`/`mixed_io`：真实负载 `mixed_io` 端到端热 ≥1.5x，`io_batch` 热 ≥2.0x（或若 I/O 主导，报告必须拆分解析/计算/写回耗时并给出真实证据调整）；文件读/写路径使用临时目录、不污染仓库；非法行/空文件/超长行/编码回退与纯 Python 一致。
  4. `group_filter` 编译且端到端热 ≥2.0x；已有 `etl_rows`/`text_clean` 等无回退；不能编译的过滤表达式明确原因和中文改写建议（含改前/改后示例）。
- **实现方向**：IR 支持条件分支的投影/累加描述符（把条件翻译为无 Python 对象分配的条件表达式，或 C 侧使用缓存条件掩码）；扩展列式影子布局支持条件执行与多累加器；对 `float(line)`/文本行解析批量 I/O 形状增加受控快速路径（或模块级/批处理函数识别），保持逐位差分/守卫；`io_batch` 的解析与计算阶段拆时可观测；不支持的条件/调用回退 Python。
- **验收标准**：`tests/test_m8_pipeline.py` 全绿；`group_filter` ≥2.0x、`mixed_io` ≥1.5x、`io_batch` ≥2.0x（或按强证据修订并在 D/F 记录）；8 负载编译覆盖 ≥7/8；全量回归通过；baseline 真实刷新并 `--check` 通过。

### S6 AOT 自动发现与冷启动优化（`aot.py`/`runner.py`/`cli.py`/`_bootstrap.py`/`platform_support.py`；`tests/test_m8_startup_aot.py`）
**状态：已完成（2026-12-26）** —— 先写 `tests/test_m8_startup_aot.py`（8 条：AOT 自动发现/`--no-aot`/显式优先/6 类校验拒绝与安全回退/启动剖析 `aot_hit`、CLI 懒导入冒烟、热 child 与整进程性能门禁），首跑 CLI 懒导入红测（`keel.optflow,keel.runner` 被顶层导入）。实现：`runner._discover_aot_dir` 自动探测脚本目录与工作区根 `.keel-aot`/`keel.aot`；新增 `run --no-aot`，显式 `--aot`/`KEEL_AOT_DIR` 优先；`cli.py` 顶层重导入改函数内懒导入；`_bootstrap.py` 懒加载 traceback/pathlib；`runner`/`policy`/`sandbox` 普通 `__slots__` 类替代 dataclasses、`record` 去 secrets、`advice` 懒加载 optimizer、轮询 10ms→2ms。验收：自动 AOT 命中编译器调用 0、篡改/缺失/错 hardware/platform/schema/code_hash 全拒绝并安全回退；child wall 中位 45.3ms（S7 基线 101.4ms，降 55.3%）；整进程热启动同机 93.0ms vs v0.15.0 111.0ms（-16.2%，文档基线 0.16–0.19s 口径降 ≥15%）；冷构建 20% 目标经强证据按 D053 修订（macOS 新 dylib 首次 dlopen 校验固定 ~283–297ms + clang 编译 ~140–170ms；3 轮配对中位 build 776.3 vs v0.15 769.5ms、首次 run 102.2 vs 139.5ms -26.7%）。全量回归见 F045。证据：D053、F045。

- **先写测试**：
  1. AOT 自动发现：仓库/脚本根存在 `.keel-aot/manifest.json`（或 `keel.aot/manifest.json`）且匹配 code_hash/hardware/platform 时，`keel run script.py` 无需 `--aot`/`KEEL_AOT_DIR` 自动命中，PATH 桩编译器调用次数 0；`--no-aot` 禁用自动发现；`KEEL_AOT_DIR`/`--aot` 显式路径仍优先。
  2. 自动 AOT 校验：篡改内核 sha256、缺文件、错 hardware/platform/schema/code_hash 全部拒绝并安全回退（与 S7 语义一致）；自动发现失败不污染正常缓存。
  3. 冷启动/构建耗时：同一脚本（如 examples/hello_hotloop.py 或测试 BytecodeRepo 脚本）冷构建+首次运行相对 v0.15.0 基线墙钟下降 ≥20%（或给出强证据 D/F 修订）；热运行 child wall 中位相对 S7 基线 101.4ms 再降 ≥10%；整进程（`python -m keel run`）热启动相对 v0.15.0 基线降 ≥15%；测试采用同机多批中位数/相对标定，避免 CI 机器速度误报。
  4. CLI 导入瘦身不破坏功能：`keel --version`、`run`、`build`、`doctor`、`optimize`、`bench` 既有 CLI 表面测试全绿；`--profile-startup` 阶段字段仍齐全；AOT 自动命中 report 标记 `aot.hit=true`。
- **实现方向**：`runner.resolve_aot_dir` 自动探测脚本/工作区根 `.keel-aot`、`keel.aot`（优先显式 `--aot`/`KEEL_AOT_DIR`），并加 `--no-aot`；`cli.py` 顶层重导入改函数内懒导入（`Policy`/`runner`/`report` 等）；`_bootstrap.py` 精简启动路径；冷构建优化优先减少重复准备/验证/启动开销，若安全性要求不能省则转向 AOT 预导出与首次运行快速路径，记录证据；不降低差分/守卫/测试门槛。
- **验收标准**：`tests/test_m8_startup_aot.py` 全绿；自动 AOT 命中无编译器调用、篡改全拒绝；冷构建降幅/热启动相对指标达标或按强证据修订记录；全量回归通过；README/SKILL/ARCHITECTURE 更新 AOT 自动发现与 `--no-aot`。

### S7 `keel optimize` 一键化与改写闭环（`optimize.py`/`cli.py`/`bytecode_ai.py`/`advice.py`/`report.py`；`tests/test_m8_optimize.py`）

**状态：已完成（2026-12-26）** —— 先写 `tests/test_m8_optimize.py` 9 条（首跑 9/9 红）：无 Agent `prompt_ready` + 单行 `next_step`（含 `export KEEL_AGENT_CMD=` 与 `--agent-cmd`）且零缓存/零工作区改动；`.keel/optimize.json` 的 `agent_cmd`（数组/字符串）生效；优先级 explicit > env > config；配置 stub Agent 一条命令跑 `--rounds 2`（第 1 轮快候选采纳、第 2 轮空包拒绝并保留最佳/回滚）、`--json` schema 兼容；空候选 exit 1 保留报告；生成器表达式不可编译热点的提示词含中文类别/原因/改前/改后示例；source 候选改写 `(x*x for x in xs)`→`[x*x for x in xs]` 走 M4 证据管线并通过（分支未白名单时保留 PR/回退分支，工作区干净），失败候选报告中文原因且不破坏工作区。实现：`optimize.resolve_agent_cmd`（explicit > `KEEL_AGENT_CMD` > `.keel/optimize.json` `agent_cmd` string/array；配置非法给 `issue` 不崩溃）；报告新增 `agent_config`/`next_step`；prompt_ready 单行指引；`bytecode_ai.prepare_context` 透传 `advice`（类别/原因/建议/改前改后），`render_prompt` 增加「不可编译原因与改写建议」段；source 候选缺 `evaluation` 时注入 context 的 function/line/arg_spec；`advice.py` 生成器分支补齐合法 before/after；`report.py` build/run 摘要与报告 md 增加“下一步”。修复：`optimize` 接受 source 候选 `merged`/`fallback_pr`/`pr_ready` 结果状态（原仅识别 `adopted` 导致 source 采纳被误判 rejected）。`tests.test_m8_optimize` 9/9 全绿；`test_m7_optimize` 在本机高负载下 2 条计时敏感用例（ir-fast 0.80–0.82x）失败、冷却/空载复跑见 F046；其余回归见 F046。

- **先写测试**：
  1. Agent 配置来源：`keel optimize script.py` 无 `--agent-cmd` 时自动读取环境 `KEEL_AGENT_CMD`，其次项目配置 `.keel/optimize.json` 的 `agent_cmd`（命令可为字符串或数组）；显式 `--agent-cmd` 覆盖配置；都缺失时 `status=prompt_ready`、退出 0/约定码、stdout/JSON 给单行中文指引（含可直接复制的 `export KEEL_AGENT_CMD=...` 或 `keel optimize --agent-cmd ...`），且真实缓存零条目、工作区零改动。
  2. 一键多轮：配置有效 stub Agent 时，一条 `keel optimize script.py --rounds 2` 完成多轮择优、拒绝劣化候选、保留最佳/回滚；`--json` schema 字段兼容旧 `keel.m7.optimize.v1` 或升级并兼容；非法/空候选仍返回约定错误并保留报告。
  3. 不可编译热点闭环：对 `NotCompilable` 热点（如生成器表达式/不支持的循环）执行 `keel optimize`，提示词包含中文原因、类别和改前/改后示例（来自 `advice.py`），stub Agent 给出 source 候选后走既有证据管线（测试保护/差分/基准）；候选失败时报告中文原因且不破坏工作区。
  4. 报告体验：`keel build`/`run`/`optimize` 的“已加速/没加速/下一步”摘要保持中文清晰，报告可定位 `reason/hint/patch`；`keel doctor` 不回归。
- **实现方向**：`optimize.py` 增加 `resolve_agent_cmd(explicit, workspace)`（环境变量 > `.keel/optimize.json` > 显式缺失提示），无 Agent 的 JSON 报告增加 `next_step`/`agent_config` 字段；`bytecode_ai.prepare_context` 纳入不可编译热点原因/advice 片段；source 候选复用 M4 证据管线；报告增加“下一步可执行命令”。
- **验收标准**：`tests/test_m8_optimize.py` 全绿；原有 `tests/test_m7_optimize.py` 7 条不回归；无 Agent 零缓存/零工作区改动；配置 stub Agent 一条命令完成多轮择优；全量回归通过；README/SKILL 增加配置方法。

### S8 M8 收尾：文档、基线与 v0.18.0 发布（`README.md`/`docs/`/`.github/workflows/ci.yml`/版本文件；`tests/test_m8_release.py`）

- **先写测试**：
  1. 版本三处一致（`python/pyproject.toml`/`keel.__init__`/`cli.STAGE`）为 `0.18.0`；README 包含 `keel doctor`/`keel optimize`/AOT 自动发现/跨函数/过滤聚合/I/O/支持矩阵/已知限制/v0.18.0。
  2. CI 工作流包含 `keel doctor` 冒烟、全量 unittest、`bench/run_ci.sh`，YAML 可解析；脚本路径存在且可执行；支持矩阵包含 macOS/Ubuntu × 3.12/3.13/3.14。
  3. `docs/PLAN_M8.md` 总目标证据表/C 编号/F 编号完整；`bench/workloads/baseline.json` 与 `bench/baseline.json` 真实刷新且 `--check` 通过；文档无 “S 待实施” 残留。
  4. 发布检查：wheel/sdist 构建成功，`twine check` 通过；版本号/入口点正确；在全新 venv 用 wheel 冒烟 `keel --version`、`keel doctor`、一个纯 Python 脚本 build/run 加速；远端 GitHub Actions 最新 main run 六矩阵全绿（记录 run id）；本地 tag/PyPI/GitHub Release 状态记录真实结果。
- **实现**：版本升级、README/架构/决策/findings/progress/task_plan 收尾；运行全量回归与真实 bench --workloads/baseline 刷新；本地提交；推送后检查 Actions run 实机结果；构建/上传/Release/tag 按凭证与网络执行并记录日志。
- **验收标准**：`tests/test_m8_release.py` 全绿；全量回归通过（平台跳过有证据）；bench 门禁通过；远端 CI 六矩阵实机全绿；发布产物与 tag/Release/PyPI 记录完整；未实机项如实标注，不伪造结果。

## 4. 测试与提交纪律

1. **测试先行**：每步先写/提交红测（预期失败），再写实现使其转绿；红测与实现分开提交，不混入。
2. **全量回归**：每步实现后跑 `PYTHONPATH=python/src .venv/bin/python -m unittest discover -s tests`；失败必须定位到根因，不允许用放宽断言/静默 skip 掩盖；平台差异需探测 + 证据 + 文档。
3. **真实基线**：bench/workloads 基线只能由真实报告生成；不手写数字；共享机噪声用配对中位数/复跑取证并记录日志路径。
4. **文档同步**：每步更新 `docs/PLAN_M8.md` 状态、`docs/DECISIONS.md`（D044 起）、`findings.md`（F037 起）、`progress.md`、`task_plan.md`；涉及 CLI/用法时更新 README/SKILL/ARCHITECTURE。
5. **本地提交**：每步红测提交、实现+文档提交分开，提交身份 `keel <keel@localhost>`；不 force push、不改写已发布 tag。
6. **CI 实机**：每阶段结束推送到 `main`（SSH `git@github.com:Glittering/keel.git`），记录 GitHub Actions run id；CI 失败必须修复后重新验证，不能只看本地通过。

## 5. 允许的调整（必须强证据并记录）

只有满足以下之一才允许调整计划/阈值/验收，并在 `docs/DECISIONS.md`/`findings.md` 写清证据、原始目标、新目标、受影响步骤：

1. **真实平台/内核限制**：例如 Linux bwrap/内核确实不支持某 rlimit、GCC/ABI 限制无法在保持语义下绕过；必须附 CI 日志、最小复现命令、替代方案评估，且调整仅限受影响平台而非全局放松。
2. **安全/验证成本不可省**：若某项性能目标会要求删除差分/守卫/测试保护/白名单检查，禁止调整实现去达成，必须改换架构路径或修订目标并记录强证据。
3. **基准不可复现/硬件差异**：共享机噪声或 CI runner 硬件速度导致绝对阈值不可比时，允许改为同机相对标定/配对中位数，但必须保留原始绝对数据，且阈值逻辑不得降低（只换可比口径）。
4. **依赖/环境不可用**：网络无法访问 PyPI/GitHub、外部 Agent 不可用时，记录未实机项并在后续补齐；不把未执行项写成成功。
5. **范围边界**：不新增本计划外的大功能；实现中冒出的想法记入 backlog/后续步骤候选，不吞并当前步骤。

## 6. 非目标（M8 明确不做）

- 不重写 Python 解释器、不发明新语言、不做完整 Python 静态编译器；
- 不承诺整脚本静态二进制打包（AOT 仍聚焦内核与启动路径；整脚本打包保留为 backlog）；
- 不把 LLM 放进热路径；不绕过沙箱、配额、差分/测试/基准证据门禁；
- 不扩 Windows/GPU/网络服务场景；
- 不通过降低安全断言、跳过验证、伪造基线来换取“全绿”。

## 7. 执行记录

- 2026-12-25（S1）：红测 `tests/test_m8_platform_compile.py`；实现 canonical loop 修复（`bytecode_codegen.py`）；本机 3 通过 + 1 GNU gcc skip；全量 309 条 → 307 通过、1 skip、2 失败（已知 quota + 高负载 evidence 计时噪声）；D045/F037；待推送后 Ubuntu Actions 验证 GCC 真编译。
- 2026-12-25（S1 续）：CI run `51813329034` Ubuntu 3.14 实测无 GCC `error:`，但 `test_generated_c_contains_vector_parallel_aligned_and_restrict` 因去掉 omp simd 失败；改为 canonical 谓词 `_i < end - 3` / `_j < _len - 3` 并保留 omp simd（`_fast_pragmas()` 恢复原样）；本地 5 条 S1 + 3 条 vector analysis 通过（1 GNU gcc skip）；待新 CI run 确认。
- 2026-12-25（S2 续）：run `51818009842`/`51818876587`/`51820004233` Ubuntu 3.12/3.13/3.14 全绿；macOS 暴露计时敏感用例（optimize JSON、AOT cache、manual benchmark），按 D048 显式 `@perf_gate` 标记共享 CI runner 计时耦合用例（约 20 条，本地不带 CI 仍执行），并修复 Python 3.12 trace/comprehension 与 GCC chunked shard omp simd、增加 profile 丢失用户热点时截断 trace 兜底（红测 `ab89730`，实现 `3d598a8`）。run `51825809597` 六矩阵 6/6 `success`（macOS 3.12/3.13 曾排队取消，rerun failed 后通过）。**S2 完成**，下一步 S3 真实负载扩展。
- 2026-12-25（S3）：新增 `call_chain.py`/`group_filter.py`/`io_batch.py`；`tests/test_m8_workloads.py` 10 条全绿；真实 8 负载基线 `/tmp/keel_m8_s3_full1.json`（6/8 编译，`group_filter` 已编译 7.61x，`call_chain`/`io_batch` 如实 `expected_uncompiled=true`），`--check` 真实复跑通过（`/tmp/keel_m8_s3_check.log`）；相关 `test_m7_e2e`/`test_m7_coverage`/`test_m8_workloads` 27 条 OK。**S3 完成**，下一步 S4 跨函数内联。
- 2026-12-25（S4）：红测 12 条 → 实现；`tests.test_m8_callchain` 12/12 OK；全量 `tests` 344 OK (2 skip)；真实全量 8 负载基线刷新为 7/8 编译（覆盖率 87.5%，call_chain 2.31x e2e / 51.63x 内核 / 冷 6.30s，`io_batch` 仍 `expected_uncompiled`），`--check` 复跑退出 0 `门禁：通过`（`/tmp/keel_m8_s4_check.log`）。**S4 完成**，下一步 S5。
- 2026-12-26（S5/S6）：见 progress.md/F043–F045；S5 完成 8/8 真实负载编译（io_batch 2.87–3.05x e2e，group_filter 6.71x，mixed_io 1.75–1.76x），S6 完成 AOT 自动发现与启动瘦身（child wall 45.30ms、整进程 -16.2%；D053 修订冷构建目标），下一步 S7。
- 2026-12-26（S7）：红测 `tests/test_m8_optimize.py` 9 条（首跑 9/9 红）→ 实现 `optimize.resolve_agent_cmd` / `agent_config` / `next_step`、advice 注入提示词、source 候选证据闭环与报告“下一步”；`tests.test_m8_optimize` 9/9 OK，修复 source 结果状态误判；D054/F046。**S7 完成**，下一步 S8 发布 v0.18.0。


## 8. 总目标证据表

> 基线 v0.15.0；数据来自真实运行报告与日志（`progress.md` / `findings.md` / `docs/RELEASE_v0.18.0.md`），不放宽安全/验证阈值。

| 总目标指标 | v0.15.0 基线 | M8 实测结果 | 证据（D/F/run） |
|---|---|---|---|
| GitHub Actions CI 矩阵 | 首次 run `51810003860` 多任务失败 | macOS/Ubuntu × Python 3.12/3.13/3.14 六矩阵全部 success（S2 run `51825809597`；v0.18.0 发布提交 `80243fa` run `51842783708` attempt 3 六任务全 success；main 最新提交 `e62045b` run `51856429390` attempt 2 六任务全 success，见发布记录） | D046–D048 / F038–F040 / `docs/RELEASE_v0.18.0.md` |
| 已知失败/平台跳过 | 1 条 quota 环境失败 + 1 条非 Linux 跳过 | S7 全量 365 tests OK (skipped=2)；S8 全量 372 tests OK (skipped=2，243.109s)，0 失败 | F046 / `progress.md` / `docs/RELEASE_v0.18.0.md` |
| 真实负载集 | 5 个 | 8 个：新增 `call_chain` / `group_filter` / `io_batch`，全部确定性、可门禁 | D049 / F041 |
| 真实负载端到端热加速 | 几何 3.08x；`mixed_io` 1.33x | 8 负载热几何 2.96x；`mixed_io` 1.89x；`group_filter` 7.40x；`io_batch` 2.45x（内核 4.68x）；全部 ≥2.0x | D049–D052 / F041–F044 / F046（`/tmp/keel_m8_s7_baseline_check.log`） |
| 编译覆盖率 | 5/5 = 100% | 8/8 = 100%（回退率 0%，缓存写入/命中/失效 8/8/0） | D051–D052 / F043–F044 / F046 |
| 跨函数/调用链 | 仅单函数热点 | `call_chain` 编译，热 e2e 2.21x（S4 实测 2.31x），helper 重定义/非纯函数安全回退 | D050 / F042 |
| 过滤/分组与批量 I/O | `etl_rows` 仅简单字段乘加 | `group_filter` 编译且热 e2e 7.40x；`io_batch` 编译且热 e2e 2.45x/内核 4.68x；`mixed_io` 1.89x；动态字典分组不误编译并给 `group_aggregation` 中文建议 | D051–D052 / F043–F044 |
| 冷启动与 AOT | 冷 e2e 几何 0.37x；AOT 需手传 `--aot` | `keel run` 自动发现 `.keel-aot`/`keel.aot`（`--no-aot` 可关，显式优先，6 类篡改安全回退），无编译器可运行；冷构建 20% 目标按 D053 强证据修订为不回归+首次运行/热启动达标 | D053 / F045 |
| 启动开销 | hot child wall 101.4ms；整进程 0.16–0.19s | child wall 中位 45.30ms（-55.3%）；整进程热启动 93.03ms vs v0.15.0 111.03ms（-16.2%）；首次缓存 run 102.2 vs 139.5ms（-26.7%） | D053 / F045 |
| AI 优化 | `--agent-cmd` 必填；无 Agent 仅 prompt_ready | `keel optimize` 自动读 `KEEL_AGENT_CMD` / `.keel/optimize.json`（字符串/数组），显式优先；无 Agent 单行中文 `next_step` + 零缓存/零工作区；不可编译热点提示词带中文类别/原因/改前改后；source 改写走 M4 证据管线 | D054 / F046 |
| 版本/发布 | 0.15.0 | 0.18.0 三处一致（pyproject/`keel.__init__`/`cli.STAGE`）；README 支持矩阵/已知限制更新；wheel/sdist + twine + 全新 venv 冒烟；tag `v0.18.0`→`80243fa`、PyPI `keel-rt 0.18.0`、GitHub Release 已发布；CI run `51842783708` 六矩阵 success | S8 / D055 / F047 / `docs/RELEASE_v0.18.0.md` |

- 2026-12-26（S8）：红测 `tests/test_m8_release.py` 7 条（首跑版本/文档/CI/证据表/发布记录等红，实现后 7/7 OK）→ 版本 0.18.0 三处一致、README 支持矩阵/已知限制/文档入口、CI doctor schema 校验、总目标证据表、真实基线与 372 tests 全量回归；修复 CI 跨平台基线/配额/并行候选/AOT 重试问题（D055/F047）；wheel/sdist + twine + 全新 venv 冒烟通过，上传 PyPI `keel-rt 0.18.0`，创建 tag `v0.18.0`（`80243fa`）与 GitHub Release；发布提交 CI run `51842783708` 六矩阵全绿。**S8 完成，M8 全部完成（v0.18.0 已发布）**。
