# Task Plan（执行工作记忆）

> 规范来源：`docs/PLAN.md`（规划）、`docs/ARCHITECTURE.md`（架构）、`docs/DECISIONS.md`（决策）。
> 本文件只记录当前执行状态和工作分解；规划冲突时以 `docs/PLAN.md` 为准，任何偏离先写 DECISIONS.md 再改。

## 当前目标

**当前状态（2026-12-27）：M9 全部完成并发布 v0.19.0（S1–S8）；M10 全部完成并验收**：S1 普通 Python 显式权限/长驻模式（本地全量 + CI run `51991154871` attempt 3 六矩阵 success，D066/F056）；S2 真实开源项目实测（`TheAlgorithms/Python::is_prime` 脚本内计时 48.52x、整进程墙钟 10.48x/CPU 10.00x；`docs/OSS_BENCHMARK_M10.md`、`bench/oss_m10/run_oss_benchmark.py`、`tests/test_m10_oss_benchmark.py`、D067/F057；本地全量 463 tests OK，提交 `d2b5ff8`/`3499f16` 后 CI run `51996443062` 六矩阵全部 success）。** 下一步：按 `docs/OSS_BENCHMARK_M10.md` 边界推进 M11（入口/模块/类方法自动观测、列表写入/方法调用 IR、报告真实未加速原因），先写 `docs/PLAN_M11.md` 与红测。** 项目全景、开发纪律、测试水准与交接清单见 `docs/PROJECT_OVERVIEW.md`。若启动下一阶段：按测试先行→实现→全量回归→文档/决策→提交推送→CI 六矩阵 success→验收的顺序推进。以下为历史阶段记录：

**M9 进行中（2026-12-26，`docs/PLAN_M9.md`，S1–S8，三阶段 v0.19.0）**：M9-P0 契约与门禁（S1 语法校验 ✅ → S2 类型/形状/别名/效应语义校验）→ M9-P1 原生编译纵向（S3 类型化 IR/参考解释器 → S4 最小 C 后端 → S5 `keel build/run` 接入）→ M9-P2 数据/迁移/发布（S6 record/enum/Result → S7 Agent Core-1 工作流/热函数迁移原型 → S8 语料/基准/CI 六矩阵/v0.19.0 发布）。**S1 已完成**：`docs/CORE1_SPEC.md` + `keel.corelang` 语法门禁 + `keel core check FILE [--json]`（`tests/test_m9_core_spec.py` 6/6，红测 `b073771`，D058/F048）；版本仍 0.18.0。**S2 已完成**：`typecheck.py`/`validate.py` 静态类型/形状/别名/效应检查 + `docs/CORE1_SPEC.md` §4 语义契约/36 诊断码（`tests/test_m9_core_types.py` 5/5 + S1 6/6，红测 `cc9ebef`，D059/F049）。**S3 已完成**：`corelang/ir.py`/`ir_build.py`/`interp.py`/`ir_opt.py` 类型化 CFG IR、参考解释器（7 个确定性运行时错误码）、常量折叠/DCE/保守 LICM；`typecheck.py` 支持带上下文空列表与 `core.type.int_literal_range`（37 语义码）；`tests/test_m9_core_ir.py` 13/13 + S2 5/5 + S1 6/6，红测 `8b960ae`，D060/F050。**下一步：提交实现、推送并验 CI 六矩阵；随后 S4 先写 `tests/test_m9_core_native.py` 红测，再实现最小 C 后端与原生可执行。**


**M7 计划已敲定（2026-12-25，D035）：端到端可用性与性能补齐（`docs/PLAN_M7.md`，S1–S8，三阶段 v0.13.0–v0.15.0）** —— S1 端到端度量与真实工作负载集 → S2 业务行校验优化 → S3 嵌套循环与小函数开销 → S4 常见写法覆盖 → S5 字符串/文本循环 → S6 `keel optimize` 一条命令 AI 闭环 → S7 启动剖析与 AOT 预编译缓存 → S8 平台自诊断/CI 矩阵/发布收尾。每步测试先行，严格按计划推进；**S1–S3 已完成（S1 端到端基线；S2 `business_rows` 配对 61 次 1.15x C、`etl_rows` 端到端热 3.35–4.09x，物化 float×float 投影列 + 进程级共享 dict watcher hub；S3 嵌套双层归约位精确特化、配对净热循环 vs C ~1.000x（D038 调整全调用口径为净热循环 ≥0.99x + 全调用 ≥0.95x 守卫）、`nested_matrix` e2e 2.61x、小输入 ≤10% 旁路）；下一步 S4 常见写法覆盖**。

**M6 全部完成（S1–S10，2026-12-25），M6-P3 版本 v0.12.0**：S9 AI 字节码优化闭环（D033/F027）+ S10 性能回归门禁与度量（D034/F028）完成；`keel bench` 子命令、`bench/` 5 类样例与 C 参考、可执行 `bench/run_ci.sh`、`bench/baseline.json` 就绪；M6 十套件 107 条全绿；全量 238 条 → 237 通过（唯一失败为已知环境限制 `test_cpu_quota_kills_and_marks_cpu_limit`）。

**PyPI 改名：`keel-runtime-py` → `keel-rt`，版本 0.5.0（2026-12-25，D023）**：`keel` 被占用，`keel-py` 被 PyPI ultranormalize 相似性规则拒绝（碰撞已有 `keelpy`），`keel-run` 碰撞 `keelrun`；`keel-rt` 上传成功 https://pypi.org/project/keel-rt/0.5.0/ ，已改 `python/pyproject.toml`、`keel.__version__`、README/ARCHITECTURE/PLAN/DECISIONS，重新构建并 `twine check` 通过，全新 venv 从 PyPI `pip install keel-rt` 后 `keel 0.5.0` 冒烟通过；全量测试 101/102（唯一失败 `test_cpu_quota_kills_and_marks_cpu_limit`：本机当前不强制执行 `RLIMIT_CPU`，用 3 行独立脚本复现，与本次改名无关）。

**M4 已完成（2026-12-25），并发布 v0.4.0（D022/F016）**：GitHub `Glittering/keel` 公开、GitHub Release + PyPI `keel-runtime-py`、MIT；`docs/PLAN.md` 规划内 M0–M4 全部完成，后续可选 Linux bwrap 与 pytest 实机验证、可选托管 PR 集成。

M4 验收结果（docs/PLAN.md，全部通过；证据见 findings F014、D020）：
1. [x] `keel run` → Agent 可读诊断 + 带证据包 PR：`diagnosis.md` 含热点/优化/回退/证据/代码片段；`pr.json`/`pr.md` 引用 `evidence.json`（`pass`，bundle `e_1490e5effe2b`）；`tests/test_agent_core.py`、`tests/test_agent_workspace.py`。
2. [x] 任何模式不静默改工作区：`pr` 后 `main` 未动、`git status` 干净、源码未改，改动只在 `keel/agent-*` 分支；`advisory`/无提案零改动；`tests/test_agent_workspace.py`、`tests/test_agent_auto.py`。
3. [x] 尝试改测试被拒并记录原因：改 `tests/test_sample.py` → `rejected` 退出 1、原因含路径与 `protected`、`audit.jsonl` 记 `proposal_rejected`、无分支/证据/PR；`tests/test_agent_core.py`、`tests/test_agent_workspace.py`、`tests/test_agent_cli_skill.py`。
4. [x] `auto` 仅接受白名单变换，越界回退 PR：`local-annotation`/`pure-specialization-marker` 实测 auto 合并并记录 `git revert -m 1` 回滚；标签声称 `loop-invariant-hoist` 但实际不符 → `fallback_pr` 不合并保留分支；新增测试文件 → 回退 PR；`tests/test_agent_core.py::WhitelistTests`、`tests/test_agent_auto.py`、`tests/test_agent_cli_skill.py`。
5. [x] 无 Agent/无网络环境 M1–M3 不受影响：`agent.py` 标准库、无网络/LLM 调用；原 73 条 M1–M3 测试在 M4 下全部通过；全量 **102/102 通过**（M4 收尾发现重载计时漂移，D021/F015 修正后 2 轮全量通过，约 47–62s）。
- 版本：`keel-runtime` 0.4.0（`python/pyproject.toml`、`keel.__version__`）；CLI `STAGE` M4 完成；`skills/keel/SKILL.md` 已交付。
- 稳定性修正：D021/F015（`_evidence_child._benchmark` 主/手动通道交错采样；M2 #5 配对差中位数；M3 计时测试 11/13 reps + 跨进程独立检查有界重试）。

历史：M3 阶段（已完成，保留记录）：

M3 验收结果（docs/PLAN.md，全部通过）：
1. [x] 任一候选补丁/内核生成完整 `EvidenceBundle` JSON 与 markdown 摘要（`evidence.json` + `evidence.md`；6 条 bundle + 6 条 flow 测试；F012）；
2. [x] 伪造错误输出内核（恒返回 42）→ 差分 3/3 捕获 + fuzz 12/12 → verdict `fail`（退出码 1）；
3. [x] 削弱测试（改断言/删除测试文件）→ 清单哈希保护 `rejected`、`protected=false`、文件名进入 reasons，不参与判定；
4. [x] 报告加速比 vs 手动基准误差在 ±15% 内：实测报告 111.67x vs 手动 116.80x，误差 4.39%。
- 测试：73/73 通过（`.venv/bin/python -m unittest discover -s tests -v`，约 16.2s）。

## 工作协议

- 每个切片：**先写测试 → 跑出红 → 写实现 → 跑绿 → 更新 progress.md/findings.md → commit**。
- 不扩大当前里程碑范围；发现必须偏离规划的问题：先把证据写进 `findings.md`，决定写进 `docs/DECISIONS.md`，再改。
- 测试夹具里的失控循环/内存分配要带安全上限，避免红测或缺陷导致挂起/孤儿。

## M1 切片（完成）

- [x] **S0 准备**：修复验收样例热点偏差；建立工作记忆文件。
- [x] **S1 策略与沙箱构造**：Policy/覆盖/校验；macOS SBPL；Linux bwrap；none+警告（12 测试）。
- [x] **S2 运行、观察与隔离**：沙箱执行、cProfile 热点、异常/退出码、RunRecord/report、工作区/网络隔离（+7 测试）。
- [x] **S3 配额强制**：wall/CPU/memory 配额与归因、非法配额拒绝（+4 测试）。
- [x] **S4 验收与收尾**：补齐工作区外/无限循环示例/离线 3 条验收测试（+3 测试）；更新规划、架构、决策、README；版本 0.1.0。
  - 偏差已记录：D011（Go daemon 延后，M1 用 Python runner）、D012（macOS 内存配额改 RSS 轮询）、D013（样例输入修正）。

## M2 切片（完成）

- [x] **S0 可行性探测**（2026-12-24）：确认 Python 3.13 下 Numba 0.68.1 可用但热路径开销/列表性能不满足验收；决定 clang/LLVM AOT C 内核 + ctypes（D014），样例输入改为 numpy float64 数组（D015），不抽 Go daemon（D016）。证据 F007–F010。
- [x] **S1 优化器选择与报告**：从 RunRecord/profile 选热点（`dot`）、给出“为什么慢/是否可特化/不支持原因”；测试先行。
- [x] **S2 特化内核 + 守卫 + 回退**：clang/LLVM AOT 编译数值归约（`dot` 类）为原生内核 + ctypes；入口守卫 dtype/形状/连续性；失败/不支持走原 Python；测试先行。
- [x] **S3 实测基准与缓存**：同机同输入新旧输出一致 + 加速比阈值 ≥1.2x；按 code_hash/类型形状/平台/硬件指纹缓存与失效重建；验收 5 条（#5 整体时间）。证据 F011。

## M3 切片（完成）

- [x] **S1 证据核心**：`EvidenceBundle` 构造/确定性 `bundle_id`、`compute_verdict`（fail/insufficient_evidence/pass 规则）、markdown 渲染与原因列表；测试先行 `tests/test_evidence_bundle.py`（6 条）。
- [x] **S2 测试保护与运行**：`keel manifest` 哈希清单；修改/删除受保护测试 → `rejected`（不计入通过数），新增测试只记 `added_tests`；unittest/pytest 发现与解析；沙箱子进程运行测试；`tests/test_evidence_tests.py`（8 条）。
- [x] **S3 沙箱评估**：`_evidence_child.py` 差分（解释 vs 内核 3 组；基线 vs 补丁 3 组）、fuzz 12 组 + 守卫正反例 5 组、同机交替中位基准（7 次，阈值 1.2x）+ 独立手动基准（9 次，误差 ≤15%）、基准不适用补丁；`tests/test_evidence_evaluation.py`（4 条）。
- [x] **S4 高层与 CLI**：`build_evidence`（缓存内核自动查找、错误处理、证据缺失判 insufficient_evidence）、`keel evidence` / `keel manifest` 端到端；`tests/test_evidence_flow.py`（6 条）；记录 D018/F012，更新文档，版本 0.3.0。

## 阶段状态

- M0：完成（2026-12-25 发布准备：MIT、`Glittering/keel`、PyPI `keel-runtime-py`，D022/F016）
- M1：**完成**（26/26 测试；五条验收通过）
- M2：**完成**（49/49 测试；五条验收通过；版本 0.2.0）
- M3：**完成**（73/73 测试；四条验收通过；版本 0.3.0；D018/F012）
- M4：**完成并发布 v0.4.0**（102/102 测试；五条验收通过；D020/F014；计时稳定修正 D021/F015；MIT、`keel-runtime-py`、`Glittering/keel`，D022/F016）

## M4 切片（完成）

- [x] **S1 诊断、提案校验与白名单**：`diagnose`、`validate_proposal`、`check_whitelist`（`local-annotation` / `loop-invariant-hoist` / `pure-specialization-marker`，按实际内容 AST 验证）；`tests/test_agent_core.py`（13 条）。
- [x] **S2 隔离 worktree 分支、PR、证据与审计**：`run_agent` 基线诊断、提案安全门、`git worktree` + `keel/agent-*` 分支应用、`evidence.build_evidence`（新增 `baseline_entry`）补丁证据、`pr.json`/`pr.md`、`audit.jsonl`、`agent.json`；`tests/test_agent_workspace.py`（5 条）+ `tests/agent_helpers.py`。
- [x] **S3 auto 白名单合并/回滚、越界回退 PR、证据失败阻断**：`auto` 合并记录 `git revert -m 1`、白名单原因、`fallback_pr`、`blocked`；`tests/test_agent_auto.py`（4 条）。
- [x] **S4 CLI 边界/错误码、Skill 与文档收尾**：`keel agent` CLI、退出码 0/1/2；`skills/keel/SKILL.md` + `skills/README.md`；`tests/test_agent_cli_skill.py`（6 条）；文档/版本 0.4.0；D020/F014。

## Errors Encountered

记录在 `progress.md` 日志；关键失败与修正：F001 样例热点偏差、F002 macOS RLIMIT_AS/DATA 不可用、F005 嵌套 sandbox-exec 不可用、F013 M2 验收 #5 测试 wall 噪声（D019 改交替采样 CPU 时间）、F015 重载共享机器下 M2/M3 计时验收漂移（D021：bench/manual 交错采样、配对差中位数、有界重试；不放宽任何阈值）。

## M5 计划（2026-12-25 起，见 `docs/PLAN_M5.md`）

- 目标：把 Keel 从“给 AI 验收流水线用的工具”收敛成“普通人一键 Python 加速器”。
- **P0 体验收口（v0.6.0）：完成** —— [x] CLI 只剩 `status/plan/run/build/internal`；[x] 热点只选用户 `def`（过滤 `<module>`）；[x] 报告「已加速 / 没加速（白话原因 + 改前改后代码 + 预计收益）」；[x] 离线建议引擎 `advice.py`（6+ 类）；[x] 测试 115 条（114 通过，`test_cpu_quota_*` 为本机环境限制）；README/ARCHITECTURE/DECISIONS(D024)/SKILL/PLAN_M5 更新；版本 0.6.0 发布 PyPI `keel-rt`。
- P1 真加速（v0.7.0）：待实施（索引循环、多累加器、更多表达式、int64 溢出回退；缓存命中免 profile；`examples/optimize_me.py`）。
- P2 AI 闭环产品化（v0.8.0）：待实施（`keel build --fix --agent-cmd ...` 走 M4 提案/证据/PR）。
- **P1 真加速（v0.7.0）：完成** —— [x] 模式扩展：索引循环（`range(len(a))` / `n = len(a); range(n)`）、多累加器（元组返回）、`abs/max/min/条件表达式`、min/max 归约（`if x > m: m = x`、`m = max(m, x)`）、int64 整数归约（溢出回退）；[x] 缓存命中免 profile（`keel run` 冷 719ms → 热 127ms）；[x] 建议引擎扩展（`not_selected`、int64 文案）；[x] `examples/optimize_me.py`；[x] 测试 124 条（123 通过，环境限制 1 条）；[x] 版本 0.7.0 发布 PyPI/GitHub。
- **P2 AI 闭环产品化（v0.8.0）：完成** —— [x] `fixer.py` + `keel build --fix [--agent-cmd ...] [--auto] [--tests ...]`；[x] `<out>/agent/prompt.md` 提示词 + `KEEL_FIX_*` 环境变量契约（提案可写文件或 stdout）；[x] 提案走 M4 validate/worktree/证据/PR/auto/audit；[x] 报告追加 `## AI 建议（未执行 / 已通过证据 / 被拒绝：原因）` + `<out>/fix.json`；[x] `tests/test_m5_fix.py` 7 条；[x] 全量 131 条（130 通过，环境限制 1 条）；[x] 版本 0.8.0 构建/发布。

## M6 计划（2026-12-25 敲定，见 `docs/PLAN_M6.md`）

- 目标：字节码特化引擎（Bytecode JIT）——字节码追踪/类型反馈 → 类型化 IR → 无装箱 C 内核 → 守卫回退 → IR 优化/容器布局/向量化并行 → AI 优化闭环。
- 纪律：每步测试先行；严格按计划，调整须有强证据并记录。
- 步骤状态：S1 完成（`bytecode_trace.py`，8 测试）；S2 完成（`bytecode_ir.py`，10 测试）；S3 完成（`bytecode_codegen.py`，11 测试）；S4 完成（`bytecode_opt.py`/`_bc_verify.py` + 运行时/缓存/建议/报告接入，`tests/test_m6_runtime.py` 7 测试，含实测 13.4x 与热启动命中缓存）；S5 完成（控制流扩展 + Python 3.14 兼容：while/break/continue/if-else/min-max/索引循环/range(len)/while+len/enumerate/多返回/元组返回/嵌套循环；`tests/test_m6_controlflow.py` 17 测试，11 函数实测 10.8x–78.2x；3.13.15 与 3.14.7 下 M6 54 条全绿，3.14 `keel build sum_sq` 17.9x；全量 185→184，唯一失败为已知环境限制；D029/F023）；S6 完成（IR 优化 pass：`bytecode_passes.py` 六类 pass + `optimize_ir`，`tests/test_m6_passes.py` 11 测试先红后绿，优化内核差分与基准不回退；优化前后合计 1.561→1.488ms 1.049x，index_loop 1.154x；M6 65 条在 3.13.15/3.14.7 全绿，全量 196→195 唯一失败为已知环境限制；D030/F024）。**M6-P1 完成（S5+S6）**；阶段末发布 v0.10.0 完成。S7 完成（容器特化与数据布局：`container_layouts` 采样、`record<...>`/`field_get` IR、影子 SoA 持久缓存+Dict Watcher epoch 失效/全量校验降级、dict/tuple 布局缓存与验证；`tests/test_m6_layout.py` 11 测试先红后绿，5 个业务函数实测 9.50x–34.14x、端到端 `total_price` 21.80x；M6 七套件 76 条在 3.13.15/3.14.7 全绿，全量 207→206 唯一失败为已知环境限制；D031/F025）。S8 完成（向量化与并行：`analyze_vector_loops` 识别 sum/dot/max/min/count 及可融合循环；64B 对齐+restrict+4-lane 归约、max/min NaN/±0/初值语义、runs 压缩校验循环向量化 width4 interleaved4、sum/count 校验+计算融合、count 零阈值 1-bit 谓词掩码+popcount、pthread 线程池（4 默认/最多 8 分片、macOS QoS、失败安全回退单线程）+ OpenMP 探测分支、并行分片校验失败重建重放；`tests/test_m6_vector.py` 12 测试先红后绿，相对 `clang -O3 -ffp-contract=off` 单线程 C 几何平均单线程代表运行 1.088x、多核 2.840x，3 预热+61 配对采样后基准 8/8 轮通过；M6 八套件 88 条在 3.13.15/3.14.7 全绿；全量 219→218 唯一失败为已知环境限制；D032/F026）。**M6-P2 完成（S7+S8），阶段末发布 v0.11.0**。S9 完成（AI 字节码优化闭环：`bytecode_ai.py` + `fixer.py`/`runner.py`/`bytecode_opt.py`/`_bc_verify.py`/`bytecode_codegen.py`/`evidence.py`/`agent.py`/`_evidence_child.py` 接入；`keel.m6.ai.v1` 候选包支持 `ir-pass`/`c-kernel`/`source` 三类候选，静态白名单+测试+差分+fuzz+基准证据门禁，多候选按实测加速比自动选优，采纳写缓存条目并记 `ai_candidate`/`ai_context` 与审计事件，无 Agent 只出 `agent/prompt.md`；`keel build --fix` 字节码模式；源码候选 patch 证据改为按 `arg_spec` 生成纯 Python 输入，无 numpy 的 Python 3.14 也通过；`tests/test_m6_ai.py` 8 条先红后绿，M6 九套件 96 条 + `tests.test_m5_fix` 7 条全绿，全量 227→226 唯一失败为已知环境限制；代表实测 `ir-slow` 8.7433x 未选、`ir-fast` 27.522x 采纳、`c-kernel-1` 37.1486x 采纳、`source/local-annotation` merged；D033/F027）。下一步 S10 性能回归门禁与度量（`bench/` + `tests/test_m6_regression.py`）。

## M7 计划（2026-12-25 起，见 `docs/PLAN_M7.md`）

- 目标：端到端可用性与性能补齐（S1–S8，v0.13.0/v0.14.0/v0.15.0）。纪律：每步测试先行、全量回归、真实基线/文档后再进入下一步；偏差须强证据并记录。
- 步骤状态：S1 完成（端到端度量与真实工作负载，D036/F029）；S2 完成（业务行投影列与 watcher hub，D037/F030）；S3 完成（嵌套双循环位精确特化与小输入旁路，D038/F031）；S4 完成（常见写法覆盖：列表推导/zip/建议链路，D039/F032，测试 13 条全绿，全量 275→274 通过，唯一失败为已知 quota 环境问题）；S5 完成（字符串/文本循环：`str_iter_init/next`、`str_len`、`str_char`、单字符码点比较、ASCII 计数快路径与热启动瘦身，D040/F033，测试 10 条在 3.13.15 与 3.14 全绿，bench 5/5 覆盖率 100%，`strings` 81.43x vs Python、`text_clean` 端到端热 2.34x；全量 285→282，3 失败为已知 quota + 2 条 load 9–10 计时噪声，单测复跑通过）；S6 完成（`keel optimize` 多轮 AI 闭环：隔离缓存 baseline build、`KEEL_OPTIMIZE_CONTEXT/ROUND/OUT` 外部 Agent 契约、staging 缓存择优 + 每轮胜者快照、只安装最佳内核并清理同函数旧条目、prompt-only 零工作区/零缓存、`--json`；红测 `5969e7e`，`test_m7_optimize` 7/7，CLI+M5/M6 related 23/23，全量 292 条 290 通过 + 已知 quota + 1 条高负载计时噪声单独复跑通过；D041/F034）；S7 完成（启动剖析与 AOT 预编译缓存：`aot.py` manifest 导出/校验/加载，`run --aot/--profile-startup`、`build --aot`，`keel.m7.aot.v1`/`keel.m7.startup.v1`；红测 `7c07c09`，`test_m7_startup` 5/5，热 child wall 中位 101.4ms vs S1 238ms 降 57.4%，全量 297 条 295 通过 + 已知 quota + 高负载计时噪声单独复跑通过；D042/F035）；S8 完成（`keel doctor` JSON 自诊断、`platform_support.py` 平台编译选择、`.github/workflows/ci.yml` macOS/Ubuntu × 3.12/3.13/3.14 矩阵、README 支持矩阵/已知限制、版本统一 0.15.0、M7 总目标证据表；红测 `7dfb04f`，`test_m7_platform` 8 条 7 通过 + 1 条非 Linux 条件跳过；D043/F036）；**M7 全部完成（S1–S8，v0.15.0）**。


## M8 计划（2026-12-25 敲定，D044）

- 规划文件：`docs/PLAN_M8.md`（S1–S8，v0.16.0/v0.17.0/v0.18.0）。
- 背景：v0.15.0 首次 GitHub Actions 矩阵 run `51810003860` 暴露 Linux/GCC OpenMP 编译失败（`#pragma omp simd` + 空初始化 for 循环）、Linux 沙箱/配额断言平台差异、启动性能绝对阈值跨机不可比；`mixed_io` 1.33x 未达 1.5x；负载集仅 5 个；AOT/optimize 仍需手工配置。
- 阶段：M8-P0（S1 GCC/Linux 编译兼容 → S2 CI 测试可移植性与同机基准）→ M8-P1（S3 真实负载扩展 → S4 跨函数内联 → S5 过滤聚合/自动列式与批量 I/O）→ M8-P2（S6 AOT 自动发现与冷启动 → S7 optimize 一键化 → S8 发布 v0.18.0）。
- 纪律：每步测试先行、红测提交、实现、全量回归、真实基线/文档、本地提交；强证据调整必须按 PLAN_M8 第 5 节记录 D/F。
- 当前进度：**S1 完成（D045/F037）**；**S2 完成（run `51825809597` 六矩阵 6/6 success，D046–D048/F038–F040）**；**S3 完成（D049/F041）**；**S4 完成（call_chain 2.31x e2e、7/8 编译、344 tests OK、基线 check 通过，D050/F042）**；**S5 完成（io_batch 2.87–3.05x e2e/内核 4.89–5.19x、8/8 负载编译 100%、group_filter 6.71–7.01x、mixed_io 1.75–1.76x、tuple/zip 条件过滤与 best 聚合差分通过、动态分组中文建议，基线 check 通过；D051/D052、F043/F044）**；**S6 完成（AOT 自动发现 `.keel-aot`/`keel.aot` + `--no-aot` + 显式优先 + 6 类篡改安全回退；CLI 懒导入/启动瘦身；child wall 45.30ms vs S7 101.4ms、整进程热启动 93.03ms vs v0.15.0 111.03ms -16.2%、首次 run -26.7%；冷构建 20% 目标按 D053 强证据修订；D053/F045）**；**S7 完成（`tests/test_m8_optimize.py` 9/9；`optimize.resolve_agent_cmd` 显式 > env > `.keel/optimize.json` 字符串/数组；prompt_ready 单行 `next_step` + 零缓存/零工作区；`agent_config`/`next_step` 报告字段；不可编译热点 prompt 中文类别/原因/改前改后；source 候选自动补 `evaluation` 走证据管线并修复 source 状态判定；D054/F046；全量 365 tests OK skipped=2，基线门禁通过）**；**S8 完成（v0.18.0 发布）**：`tests/test_m8_release.py` 7/7；版本三处一致；README 支持矩阵/已知限制；CI 六矩阵实机 run `51842783708` 六任务 success；本地全量 372 tests OK (skipped=2)；真实基线门禁双通过；wheel/sdist + twine + 全新 venv 冒烟；PyPI `keel-rt 0.18.0`、tag `v0.18.0`、GitHub Release 已发布（D055/F047）。**M8 全部完成，v0.18.0 已发布**。


## M8-S6 完成（2026-12-26）
- 红测 `tests/test_m8_startup_aot.py` 8 条：自动发现/`--no-aot`/显式优先/六类校验拒绝/启动剖析 `aot_hit`/CLI 懒导入/热 child 与整进程性能门禁。
- 实现：`runner._discover_aot_dir`、`run --no-aot`、CLI 懒导入、`runner/policy/sandbox` `__slots__` 类、`record` 去 secrets、`advice` 懒加载 optimizer、`_bootstrap` 懒加载 traceback/pathlib、轮询 2ms。
- 证据：`/tmp/keel_m8_s6_perf.log`（child 45.30ms、whole 93.03ms vs 111.03ms、first run 102.2 vs 139.5ms、build 776.3 vs 769.5ms）；`/tmp/keel_m8_s6_fixedcost.log`（新 dylib 首次 dlopen 283–297ms、clang 141–170ms）；D053/F045。
- 文档 README/SKILL/ARCHITECTURE/PLAN_M8 已同步；下一步 S7 optimize 一键化。


## M9 计划（2026-12-26 起，见 `docs/PLAN_M9.md`）

- 目标：Core-1 有限核心语言与原生编译纵向（S1–S8，v0.19.0）；每步测试先行、全量回归、真实基线/文档后提交。
- 进度：S1 完成（语法门禁与规范，D058/F048）；S2 完成（类型/形状/别名/效应语义，D059/F049）；S3 完成（类型化 IR + 参考解释器 + IR 优化，D060/F050）；**S4 完成（最小 C11 后端与原生可执行 + 范围分析去检查，D061/F051，`tests/test_m9_core_native.py` 11/11，全量 407 tests OK skipped=2，基准 vs C 0.9687x / vs Python 13.87x）**；**S5 完成（`keel build/run` 自动分发 Core-1 原生 + 内容寻址缓存/无编译器命中/篡改拒绝 + 沙箱配额 + 中文报告/doctor，D062/F052，`tests/test_m9_core_cli.py` 10/10，全量 417 tests 中仅既有高负载计时用例抖动失败、定向重跑通过）**。下一步：S6 Core-1 v0 数据扩展与基础外部边界（`tests/test_m9_core_data.py` 先写红测）。

- **M9 S6 已完成（2026-12-26）**：Core-1 record/enum/Result/Option/受限 match 与 print_*/input_* 边界；`tests/test_m9_core_data.py` 12/12；S1–S5 定向 57/57；全量 429 tests 仅既有 `io_batch` 计时抖动、定向重跑通过；D063/F053。下一步：提交推送并验证 CI 六矩阵，然后 M9-S7。
- **M9 S7 已完成（2026-12-26）**：Agent Core-1 门禁 + 5 类旧 Python 热函数迁移 + optimize/skill 引导；红测 `7e8e3fd`；定向 89/89、全量 438 tests OK skipped=2；实测 `sum_linear(50000000)` 48.8x；D064/F054。下一步：提交推送并验证 CI 六矩阵，然后 M9-S8 语料/基准/CI 六矩阵/v0.19.0 发布收尾。


### M9-S8 语料/基准/CI 六矩阵/v0.19.0 发布收尾（完成）

- 红测：提交 `46818f4`，`tests/test_m9_release.py` 9 tests 首跑失败。
- 实现：`bench/core/corpus`（26 合法 + 47 非法 + manifest）、`bench/core/cases|c_ref|py_ref` + `bench_manifest.json` + `baseline.json`、`bench/core/run_core_bench.py`、`bench/core/ci_core1.py`；`.github/workflows/ci.yml` 增加 Core-1 语料/原生冒烟/基准门禁；版本三处升 `0.19.0`；README/ARCHITECTURE/CORE1_SPEC/DECISIONS(D065)/findings(F055)/PLAN_M9/PLAN_M9_S6_S8/RELEASE_v0.19.0 同步；旧版本断言测试更新为 `0.19.0`。
- 夹具对齐：`structured_enum_shapes` C 参考输出格式改为 `%.1f` 与 Core-1/Python `6375000.0` 对齐（不改 expected/阈值）。
- 验证与发布（真实结果）：全量回归 447 tests OK (skipped=2)；Core-1 定向 75/75；语料 26 合法 + 47 非法一致；smoke `core1-native` 输出 42；本地基准 geomean_vs_c=1.007 / geomean_vs_python=27.794；构建 wheel/sdist 通过 `twine check`，全新 venv 冒烟通过；提交 `c8e2315` 推送后 CI run `51975717550` 六矩阵 success（macOS 3.12 排队超时 cancellation 后 `gh run rerun --failed` 补跑通过）；tag `v0.19.0` + GitHub Release + PyPI `keel-rt 0.19.0` 已发布并验证。详见 `docs/RELEASE_v0.19.0.md`。

## M11 计划（2026-12-26 起，见 `docs/PLAN_M11.md`）

- 目标：真实主流库 `textdistance`/`jieba` 差距评估与自动优化能力补齐；每步测试先行、全量回归、真实数据/文档后再进入下一步。
- 步骤状态：**S1 完成**（红测 `tests/test_m11_real_lib_bench.py` 4/4；基准脚本 `bench/oss_m11/run_real_lib_bench.py`；报告 `docs/OSS_BENCHMARK_M11.md`；实测 textdistance 0.338x、jieba 0.372x，均 0 加速且输出一致；D068/F058）。**S2 完成**（红测 `tests/test_m11_lib_observe.py` 5/5；库热点可见性 + 静态 ops + truncated 标注；`--observe-lib` 可重复只读观测；textdistance 列 `_cycled`/`_ident`，opt-in 147 wrapped/7 traces；jieba 列 `gen_pfdict`/`get_DAG`/`viterbi`；仍 0 加速；D069/F059）。**S3a 完成（偏离记录 D070/F060）**：红测 `tests/test_m11_ir_list_ops.py` 6/6；trace/IR/passes/codegen 支持 `intvec` 局部数值列表（`BUILD_LIST`/重复/拼接/下标读写/append/len）、`min`/`int`/双参 `range`；入口脚本 `levenshtein_dp` `keel build` 内核 12.41x、热 `keel run` 整脚本约 7.6x；真实库复跑 textdistance 0.341x、jieba 0.378x（仍 0 加速），`_cycled` unsupported 降为 `[]`、`get_DAG` 剩 `BUILD_MAP/CONTAINS_OP/BINARY_SLICE`；**S3 原 ≥10x 硬门槛不降低，真实库类方法编译链路转入 S3b 待实施**。**S3b 完成（过程偏离 D071）**：库类方法 `self`/`self.test_func` 特化、库全局 `None` 反馈与守卫、跨模块差分验证、warm 自动库观测与内核派发；`tests/test_m11_lib_method_compile.py` 3/3，相关回归 85/85；真实 textdistance 热 `keel run` 0.283996 s→0.012478 s（**22.76x**，输出一致），jieba 仍 0 加速（0.373x，归 S4）。下一步：S4（`get_DAG`/`calc`/`viterbi` 所需 `BUILD_MAP/CONTAINS_OP/BINARY_SLICE/LOAD_DEREF/MAKE_FUNCTION` 等闭包/生成器/字典操作，jieba ≥2x；保持 textdistance ≥10x）。**兼容修正**：定位并修复 Python 3.12 分离 `STORE_FAST` 的 intvec 旧值覆盖与 `None` 常量分支折叠（此前 CI S3a 3.12 失败根因），3.12/3.13/3.14 定向 9/9（D072/F062）。


## M11-S4 状态更新（D073）

- **S4a 完成**：库热点阻塞分类（`advice.classify_library_blockers` 7 类）+ 可操作建议（含 `max(生成器)`→显式 for 改写示例）+ 报告「阻塞分类」+ 基准双库 `--observe-lib`/summary；测试 8/8 先红后绿；关联 46/46、全量 485 tests OK (skipped=2)；实测 textdistance 22.478x，jieba 0.38x（仍 0 加速，输出一致；无 plan 时 warm 脚本计时含 cProfile 减速，S4b/S4c 落盘 plan 后测公平热运行）。过程偏离：红测未单独提交（D073）。S4 原 ≥2x 门槛不降低，S4 整体未验收。
- **下一步 S4b**：对象容器 IR（dict 构造/查找/成员测试/下标写入、字符串切片、PyObject 返回值/精确类型守卫、`self.FREQ` 与 `self.check_initialized()`）→ 编译 `get_DAG` 输出一致。
- **再下一步 S4c**：闭包/生成器表达式/`max` 归约 + 字典/列表/元组对象 IR → 编译 `calc`/`viterbi`，复跑基准冲击 jieba ≥2x。


### M11-S4b 完成（2026-12-27）

- 对象容器 IR：局部 dict（构造/成员测试/下标读写）、字符串切片、PyObject 返回值/精确守卫、`self.FREQ` 实例 dict 缓存 + `self.check_initialized()` 自调用；ABI v3；`get_DAG` 真实编译并 5 组输出一致，build 微基准 1.358x；warm jieba 公平热运行 0.760x（49988/49988 内核调用、0 fallback），textdistance 22.776x。
- 关键修复：缓存校验支持 attrs/attr_types self spec（warm 加载）；候选按 profile 重试（`gen_pfdict` 失败后落到 `get_DAG`，同时 M8 `call_chain` 保持内联编译）；生成 C 辅助函数白名单兼容（M6 AI c-kernel 通过）；旧夹具字典阻塞改为 `DELETE_SUBSCR` 保留诊断覆盖。
- 验证：`test_m11_s4b_object_ir` 3/3（3.12/3.13/3.14）；定向 M11 13/13；M6 AI、M6 IR、M8 callchain 通过；全量 488 tests 中 485 通过 + 2 skipped，1 项为既有环境敏感 `test_m7_strings.text_clean`（HEAD 同机亦失败 1.75x），阈值不降低。
- 状态：**S4b 完成；S4 最终 ≥2x 门槛未达，不验收**。下一步 S4c：闭包/生成器表达式/`max` 归约 + viterbi 对象 IR，编译 `calc`/`viterbi`，复跑同一基准冲击 jieba ≥2x。文档 D075/F065/PLAN_M11/OSS_BENCHMARK_M11 第 10 节/README/SKILL 已同步。


- [x] M11-S4c 闭包/max 生成器对象 IR 编译 calc、多 plan/缓存、dict 参数验证与参数突变差分、快速库派发、正式测试
- [x] M11-S4c 优化推进：常量 int 下标快速路径、数值对 fusion max、单库专用守卫派发（jieba 1.011x，calc 微基准 1.9141x，get_DAG 1.4041x；S4 门槛未达）
- [ ] M11-S4d：编译/融合外层块循环调用链（`__cut_DAG`/`cut`/`lcut` 或等价融合内核），消除每块 Python↔C 边界，冲击 jieba ≥2x（门槛不变）


## M13 计划（Host + Core-1 双层应用架构，v0.20.0）

- 目标与步骤状态见 `docs/PLAN_M13_HOST_CORE.md`：P0–P6.1 已完成；**P6.2 完成**（红测 `35b39b4`；修复混合服务端口注入；版本 `0.20.0`；真实任务验收 5/5；wheel/sdist `twine check`；macOS 3.12/3.13/3.14 安装矩阵；全量回归与发布状态见 `docs/M13_PHASE6_RESULT.md` / `docs/RELEASE_v0.20.0.md`）。M13 全部完成。
