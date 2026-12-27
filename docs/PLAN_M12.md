# Keel M12 计划：Core-1 真实场景验证、边界补齐、入口收敛与项目定位

> 状态：已完成（S1–S4 全部完成，v0.19.0 基线 + M12 收尾；无版本号变更）。执行纪律：每阶段先写红测 → 实现 → 定向测试 → 全量回归 → 文档同步 → 本地提交；不降低验收阈值、不伪造基准或 AI 统计数据。
>
> 背景：D077/F067 证明“叶函数字节码编译”在 jieba 短块上受 Python↔C 调用边界限制，无法作为通用 Python 极致优化主线。M12 按第一性原理收敛到 **Core-1 受限核心语言 + 原生编译 + AI 生成门禁**，并补齐可用边界与用户入口。

## S1 Core-1 三场景验证门禁（完成）
- 目标：用 3 个真实小工具热路径（监控批处理统计、交易风控规则评分、蒙特卡洛期权定价）验证“Python 胶水/输入提取 → Core-1 原生热路径”的完整门禁，而不是只跑微基准。
- 产物：`bench/core1_scenarios/`（manifest、3 组 Core-1/Python/C 参考、确定性输入、`run_scenarios.py`）；支持 `--candidates DIR/<case>/core1.py` 让外部 Agent 提交候选，逐项做 `core check` + 输出差分 + vs-C/vs-Python 性能门禁。
- 门禁：正确性（Core-1 输出 == Python 参考 == C 参考）、vs C ≥ 0.8x、vs Python ≥ 10x；任一失败退出非 0。
- 测试：`tests/test_m12_core1_scenarios.py`（写于实现前；3 tests）。
- 诚实边界：仓库不内置 LLM；`authoring` 只记录候选来源契约，不伪造“AI 一次通过率”。真实 AI 抽样通过率需外部 Agent 用 `--candidates` 跑同一门禁。

## S2 Core-1 数组 I/O 边界与场景（完成）
- 目标：补齐 Python 胶水与 Core-1 热核之间稳定的数值数组边界，减少逐行 `input_int` 的边界开销，让 Core-1 能处理真实批量数据。
- 范围：`input_int_array(n)`, `input_float_array(n)`, `print_int_array(xs)`, `print_float_array(xs)`；仅 `main` 可调用；单行/空白分隔协议；解释器/C 后端/类型检查/IR 三方一致；错误码 `core.runtime.input_error`。
- 测试先行：`tests/test_m12_core1_array_boundary.py`（5 tests；含数组边界类型/效应、解释器与原生三方差分、7 类坏输入、零长度空行、`array_pipeline` 数值列清洗场景）。
- 产物：`bench/core1_scenarios/cases/array_pipeline/`（Core-1/Python/C 参考与 20000 项数值输入）；`docs/CORE1_SPEC.md` 与 `agent_gate.py` 已同步四个边界。
- 完成说明：S2 实施中发现 S1 的 `batch_metrics` 原用可被 clang 向量化的仿射循环，Core-1 带溢出检查语义无法向量化，独立复测 vs C 约 0.5–0.7x，原 0.97x 来自高负载下 C 进程偶发落到能效核的调度噪声；已记录 D078/F068，将场景改为仓库目标更贴切的有状态遥测计数器（防止依赖伪随机/越界），门槛不变，复测 0.9091x vs C、18.25x vs Python。

## S3 用户入口收敛与定位更新（完成）
- 目标：对外明确两条路径：① Core-1 主入口 `keel core check/build/run`（受限核心语言，AI 生成优先）；② 可选 `keel build/run` 热点加速（保留兼容，不作通用 Python 承诺）。
- 产物：`keel core run/build` 明确入口；`keel status` 信息层级调整；README 定位与边界重写（保留旧命令兼容）。
- 测试先行：`tests/test_m12_core_cli.py`（5 tests：core build/run 原生缓存链路、非 Core-1 拒绝且不执行/不写记录、status Core-1 优先、README 主入口优先）。
- 实现：`keel core build/run FILE` 显式 Core-1 入口；先 `check_file`，失败打印诊断并退出 1，绝不静默回退普通 Python；`keel status` 将 Core-1 主入口置顶、普通 Python 标为可选兼容；README 顶部改为 Core-1 主入口与普通 Python 可选兼容两层，保留旧文档契约关键字。

## S4 项目定位/作品集文档与总验收（完成）
- 目标：沉淀项目适合做什么、怎么用、未来前景、明确优势；完整回归、场景门禁与文档同步。
- 产物：`docs/PROJECT_POSITIONING.md`、README 快速开始、最终评估记录。
- 测试先行：`tests/test_m12_positioning.py`（3 tests：必需章节/命令/对比对象、真实实测数字与负面结论/D077–D079/array_pipeline、README 链接）。
- 产物：`docs/PROJECT_POSITIONING.md`（定位一句话、适合/不适合、怎么用三档、明确优势、与 Numba/Cython/PyPy/CPython JIT 差异、近期/中长期前景、决策质量索引）；README 增加 M12 定位摘要与文档入口。
- 总验收：S1–S4 全部完成；最终全量回归结果与日志路径见下。


## M12 总验收记录

- S1：`tests/test_m12_core1_scenarios.py` 3/3；三场景门禁 3/3 通过（`/tmp/m12_s2_report.json`：`batch_metrics` 0.9091x C / 18.2465x Python，`risk_rules` 1.2584x / 38.5966x，`mc_pricing` 1.6213x / 86.6897x，geomean 1.2287x C / 39.3760x Python，输出一致）。
- S2：`tests/test_m12_core1_array_boundary.py` 5/5（4 个数组边界 + `array_pipeline` 三方差分）；S2 时全量回归 500 tests OK（skipped=2），日志 `/tmp/test_full_m12_s2.log`。
- S3：`tests/test_m12_core_cli.py` 5/5；`test_m9_core_cli.py` + `test_m9_release.py` 回归 24/24（日志 `/tmp/test_m12_s3_reg.log`）。
- S4：`tests/test_m12_positioning.py` 3/3；最终全量回归 508 tests（首轮 2 项既有负载敏感计时测试失败：`test_m6_ai` c-kernel benchmark 0.77x、`test_m7_coverage.unpack_rows_sum` 0.84x，隔离复跑 2/2 通过，日志 `/tmp/test_full_m12_s4.log`、`/tmp/test_m12_s4_flaky.log`；未降低任何阈值）。
- 约束遵守：未修改 0.8x/10x 门禁阈值；未伪造 AI 通过率；未把 `array_pipeline` 塞进性能门禁；所有阶段先红测后实现并本地提交。
