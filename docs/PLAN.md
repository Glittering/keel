# Keel 规划

> 状态（2026-12-25）：**M0 骨架完成（发布前事项待办）→ M1 安全运行与观察完成 → M2 自适应原生加速完成 → M3 自动证据与验收完成 → M4 Agent 闭环完成** → **M5（体验收口 / 真加速 / AI 闭环产品化）规划中**，见 `docs/PLAN_M5.md`。
> 执行记录与测试证据见 `progress.md` / `findings.md`；测试代号见 `tests/`。

## 里程碑总览

| 阶段 | 目标 | 产出 | 状态 |
|---|---|---|---|
| M0 | 规划与骨架 | 文档、CLI 骨架、示例 | 完成（MIT；PyPI `keel-rt`，D023；原 `keel-runtime-py`，D022） |
| M1 | 安全运行与观察 | `keel run` 沙箱 + 配额 + 运行记录 + 热点报告 | **完成**（26 条测试通过） |
| M2 | 自适应原生加速 | 热点特化 → 原生内核 → 守卫 → 回退 → 缓存 → 基准 | **完成**（49 条测试通过） |
| M3 | 自动证据与验收 | 测试套件接入、差分、fuzz、证据包与 verdict | **完成**（73 条测试通过） |
| M4 | Agent 闭环 | 报告 → Agent 诊断/补丁/PR → 三档权限 → Skill | **完成**（102 条测试通过） |
| M5 | 体验收口 → 真加速 → AI 闭环产品化 | `keel build` + 人话报告 + 命令收敛 → 新模式 + 热启动免 profile → `build --fix` | 规划中（[docs/PLAN_M5.md](PLAN_M5.md)） |
| 以后 | 可选扩展 | C/Rust/Triton 后端、形式合同/证明插件、类型子集 DSL、自有 IR | — |

---

## M0：规划与骨架（完成；2026-12-25 发布准备）

- [x] 项目命名与仓库初始化
- [x] `README.md` / `docs/VISION.md` / `docs/ARCHITECTURE.md` / `docs/DECISIONS.md`
- [x] `keel` CLI（`status` / `plan` / `run`）
- [x] `examples/hello_hotloop.py` 验收样例（输入构造已修正，使 `dot` 为真实热点，D013）
- [x] 发布前补齐 LICENSE（MIT，`Copyright (c) 2026 Glittering`）与 PyPI 包名检查（`keel-runtime` 已被无关项目占用 → 发行名 `keel-runtime-py`，导入名/CLI 仍为 `keel`；仓库 `Glittering/keel`，D022/F016；0.5.0 起改为 `keel-rt`，D023）

**验收**：`pip install -e python && keel status` 可运行（已用 Python 3.13 venv 验证）。

---

## M1：安全运行与观察（完成，2026-12-24）

**目标**：`keel run <script.py>` 能在默认沙箱和配额下运行普通 Python，结束产出机器可读的运行记录与热点报告；不改代码、不做自动加速。

实现范围（全部完成）：
- [x] 沙箱启动：macOS `sandbox-exec` 默认拒绝 SBPL（strength `partial`）；Linux `bwrap` 命令构造（strength `full`，见风险）；无后端时 `none` + 记录/报告警告。
- [x] 默认策略：无网络、工作区只读、仅本次运行的临时目录可写；`TMPDIR` 指向该目录，关闭字节码写入。
- [x] 配额：墙钟（父进程超时 `SIGKILL` 进程组）、CPU（`RLIMIT_CPU`，SIGXCPU/硬限 SIGKILL）、内存（父进程每 ~20ms 采样 RSS，超限 SIGKILL；macOS 27 无法调低 `RLIMIT_AS`/`RLIMIT_DATA`，D012）。
- [x] 采集：退出码/信号、耗时、CPU 时间、峰值 RSS、cProfile 热点 top-N、异常摘要（类型/消息/traceback）。
- [x] 记录：每次追加 `$KEEL_HOME/runs.jsonl`（默认 `~/.keel/runs.jsonl`）或 `--out DIR/runs.jsonl`；`report.md`、`profile.json`、`trace_digest`。
- [x] 报告：终端摘要 + `report.md`，显式标注沙箱强度、配额用量、热点、异常、证据路径。
- [x] 管理员/平台配额覆盖：`--wall-ms/--cpu-ms/--mem-mb`（不是开发者代码合同；超出默认由平台/管理员控制，非法值拒绝）。
- [x] M1 运行时实现为纯 Python 标准库 runner；Go daemon 抽离延后（D011）。

### M1 验收（docs 原始五条）

1. [x] `keel run examples/hello_hotloop.py` 在 30s 配额内完成，退出码正确：
   - 证据：`tests/test_run_basic.py::test_hello_hotloop_records_and_reports_dot_hotspot`；手工 wall ~46ms，exit 0。
2. [x] 无限循环示例在墙钟配额到点被杀，退出码非零，记录 `timeout: true`：
   - 证据：`tests/test_quotas.py::test_infinite_loop_example_times_out`（`examples/infinite_loop.py --wall-ms 800`）；`tests/test_quotas.py::test_wall_quota_kills_and_marks_timeout`；手工 `--wall-ms 1200` → 1205ms 被杀、exit 137、`timeout: true`。
3. [x] 尝试写工作区/工作区外/联网被默认策略拒绝（至少 partial）：
   - 证据：`tests/test_isolation.py` 三条（`write_workspace.py`、`write_outside.py`、`network_connect.py`），均 `PermissionError`，`sandbox.strength=partial`。
4. [x] 报告指出 `hello_hotloop.py` 的热点是向量点积循环 `dot`：
   - 证据：`test_hello_hotloop_records_and_reports_dot_hotspot` 断言 `top[0].func == "dot"`，报告/终端含 `dot`；手工 self 2.765ms、占 71.2%。
5. [x] 关掉网络也能完整工作：
   - 证据：M1 实现只用 Python 标准库（无第三方依赖、无外网调用）；子进程网络被沙箱拒绝；测试仅用 127.0.0.1 本地监听验证拒绝，不依赖外部网络。离线测试 `test_works_with_network_disabled_in_process` 用 sitecustomize 禁用父/子 Python 的 socket，`hello_hotloop.py` 仍正常完成。

测试命令：`.venv/bin/python -m unittest discover -s tests -v`（26 条通过）。

### M1 风险/局限（透明记录）

- **Linux `full` 沙箱路径只做了命令构造单元测试**，未在 Linux 实机验证（当前开发机为 macOS 27）。已知待修：bwrap 下 Python 是 bwrap 的子进程而不是同 PID，当前 RSS 采样只读根 PID，Linux 实机验证时必须改为按进程组聚合 RSS 并复测。M2 前/部署到 Linux 时补实机验证；未验证前 Linux 上对外只能称“待验证的 bwrap 路径”。
- macOS 沙箱强度为 `partial`（不是内核级强隔离）；内存配额靠 20ms 轮询 RSS，极端瞬间峰值可能略超配额后才被杀（M1 可接受，记录峰值）。
- cProfile 会带来开销，只用于 M1 观察；它不改变脚本语义，但不用于精确性能结论。
- 默认 `profile.json`/`report.md` 只保留最近一次；历史记录在 `runs.jsonl` 追加。

---

## M2：自适应原生加速（完成，2026-12-24）

**目标**：对 M1 找到的热点自动编译原生内核、加守卫、失败回退、实测有效才启用。

实现范围（全部完成）：
- [x] 优化器骨架（Python，`optimizer.py`）：读 RunRecord/profile，选热点（函数/循环），记录“为什么慢/是否可特化/不支持原因”；跳过 builtin/stdlib/site-packages/venv 噪声；导入模块热点明确 `not_supported`。
- [x] 原生后端（`clang-llvm`，D014）：把受限数值归约循环生成 C，调用系统 `cc` `-O2 -ffp-contract=off` 编译动态库，运行时 `ctypes` 按 C ABI 调用（不导入 Numba）；无编译器/编译失败自动降级为“只报告 + 解释执行”。
- [x] 守卫与回退（`runtime_opt.py`）：入口检查精确 `numpy.ndarray`、float64、1-D、缓存 shape、C 连续；不匹配/关键字参数/内核错误一律走原 Python 并统计原因；失败不崩溃。
- [x] 基准与验证（`_verify.py`）：在独立沙箱子进程内加载入口函数（`runpy`，不触发 `__main__`），3 组确定性输入比对 Python 与内核输出（逐位相等）；同机交替 5 次取中位数，加速比 < 1.2x 丢弃（`discarded`）。
- [x] 缓存（`cache.py`）：key 由 `code_hash + function/line/pattern + shapes + hardware + platform` 生成 32 位 hex；落盘 `.keel/cache/<key>/`（`meta.json`、`kernel.c`、动态库）；删除缓存或更换硬件指纹/代码/平台后自动重建；`pending`→`verified` 原子更新。
- [x] 编排与报告（`optflow.py`、`runner.py`、`_bootstrap.py`、`report.py`）：冷运行观察签名→编译→验证→缓存（`prepared`）；热运行加载缓存内核（`applied`/`fallback`）；运行记录新增 `optimization` 字段，`report.md`/终端摘要增加 Optimization 段与状态/加速比/回退原因。
- [x] 评估 Go daemon 抽离（D011/D016）：M2 无并发/IPC 或性能瓶颈证据且环境无 Go 工具链，继续 Python runner。

不做：任意 Python 代码的自动加速承诺；C 扩展/副作用/并发语义的特殊优化；GPU；改测试/期望值。

**验收**（保持原规划，全部通过）：
1. [x] `hello_hotloop.py` 的循环在同机测得稳定加速（目标 ≥ 3x，且输出与基线一致）：
   - 证据：`tests/test_m2_integration.py::test_hello_hotloop_prepares_then_applies_cached_kernel` 断言 `speedup >= 3.0`、`prepared`→`applied`、`dot=150000.000000`；手工实测 **102.75x**（baseline 中位 ~13.2ms，kernel ~0.117ms，3 组输入输出一致）；见 F011。
2. [x] 传入不同 dtype/形状/非连续输入时守卫失败 → 回退，结果正确：
   - 证据：`tests/test_m2_integration.py::test_guard_falls_back_for_dtype_shape_noncontiguous_and_list`（dtype float32 / shape 不符 / 非连续 / list，均 `fallback`、`kernel_calls=0`、输出正确、报告含原因）；`tests/test_kernel_guard.py` 10 条。
3. [x] 删除缓存或更换硬件指纹后自动重建：
   - 证据：`tests/test_m2_integration.py::test_cache_deletion_and_hardware_fingerprint_change_rebuild`；`tests/test_cache.py` 2 条。
4. [x] 不支持的代码（如动态属性操作）自动保持解释执行，报告写明原因：
   - 证据：`tests/test_m2_integration.py::test_dynamic_attribute_stays_interpreted_with_reason`（`not_supported`，原因含 `attribute`/`interpreted`，无缓存条目）；`tests/test_optimizer_analysis.py` 4 条。
5. [x] 优化后整体运行时间不高于基线（编译开销计入缓存后摊薄）：
   - 证据：`tests/test_m2_integration.py::test_overall_warm_run_not_slower_than_baseline`（交替 5 次冷基线 vs 5 次热缓存子进程 CPU 时间中位数；F013 将易受共享机器调度噪声影响的 wall 改为 rusage CPU 时间）；手工实测热运行 wall ~80.8–84.5ms ≤ 冷观察 ~101.1ms（F011），热 CPU 中位 ~77–87ms ≤ 冷基线 ~91–100ms。

测试命令：`.venv/bin/python -m unittest discover -s tests -v`（M2 完成时 49 条通过，约 16s；含 M3 后全量 73 条）。

**风险/局限**：
- 原生后端只覆盖 MVP 受限数值归约子集（1–2 个 float64 1-D 连续数组、`zip`/单数组循环、`+`/`-`/`*`、float 累加器）；其他代码保持解释执行。
- 阈值 1.2x 是保守下限；验收 #1 目标 ≥3x 由 `hello_hotloop.py` 实测满足（~100x）。极小输入（如 n=1）会因调用开销 `discarded`。
- 父进程在准备阶段会调用系统 C 编译器并做一次沙箱验证（子进程），编译/基准开销只在缓存未命中时发生。
- macOS 新路径 dylib 首次 `dlopen` 有一次性校验开销（F008）；M2 将内核先落到最终缓存路径再验证，使首次热运行复用已验证路径（D017）。
- 热运行仍带 cProfile 与守卫包装开销，但实测不高于基线观察运行。
- 沙箱范围/局限同 M1（macOS `partial`、Linux bwrap 待实机验证、内存配额 20ms 轮询）。

---

## M3：自动证据与验收

**目标**：把“怎么算对”的来源自动化，产出证据包与 verdict。

范围（做）：
- 发现并运行项目已有测试（pytest/unittest），结果纳入证据；
- 差分：新旧版本 / 特化与解释路径在采样输入上对比；
- fuzz/属性测试：对推断出的边界值、类型形状自动生成用例（MVP 可先有限组合）；
- 基准：重复运行、中位数、离群剔除；
- 证据包 `EvidenceBundle` 与 `verdict`（通过 / 失败 / 证据不足）；
- 测试保护：记录测试文件哈希，任何修改测试的行为被标记。

不做：形式合同、定理证明、覆盖率强门禁。

**验收**：
1. [x] 对任一候选补丁/内核，能生成完整 `EvidenceBundle` JSON 与 markdown 摘要：
   - 证据：`tests/test_evidence_bundle.py`（6 条）、`tests/test_evidence_flow.py::test_cli_manifest_and_passing_kernel_evidence`、`test_cli_patch_candidate_pass_and_fail`；实测 `keel evidence` 写出 `evidence.json` + `evidence.md`（F012）。
2. [x] 人为制造一个输出不一致的内核 → 差分捕获 → verdict 为 fail：
   - 证据：`tests/test_evidence_evaluation.py::test_wrong_kernel_is_caught_by_differential`、`test_fuzz_catches_boundary_only_wrong_kernel`、`tests/test_evidence_flow.py::test_cli_wrong_kernel_evidence_fails`；实测恒返回 42 的 C 内核被 3/3 差分与 fuzz 捕获，verdict `fail`（F012）。
3. [x] 人为削弱测试 → 被测试保护规则标记，不参与判定或直接拒绝：
   - 证据：`tests/test_evidence_tests.py::test_modified_test_file_is_rejected_by_protection`、`test_deleted_test_file_is_rejected_by_protection`、`tests/test_evidence_flow.py::test_cli_modified_tests_rejected`；清单哈希变化 → `rejected`、`protected=false`、文件名进入 reasons（F012）。
4. [x] 报告中的加速比与手动基准误差在可接受范围（如 ±15%）：
   - 证据：`tests/test_evidence_evaluation.py::test_good_kernel_passes_differential_fuzz_guard_and_benchmark`（独立计时复测误差 ≤15%）；实测报告 111.67x vs 手动 116.80x，误差 4.39%（F012）。

测试命令：`.venv/bin/python -m unittest discover -s tests -v`（M3 完成时 73 条通过，约 16s；M4 完成后全量 102 条，含计时稳定性修正见 D021/F015）。

**风险/局限**：
- 差分/fuzz 输入生成当前仅支持 1-D 形状；更高维候选会得到评估错误并判 `insufficient_evidence`，不误判 `fail`。
- fuzz 是固定 12 组有限组合（边界长度 + 值模式）+ 5 组守卫正反例，不是覆盖率门禁。
- 测试保护只覆盖显式测试目录内的文件（清单哈希）；目录外配置/依赖改动不在保护范围。
- 当前环境未安装 pytest：pytest 输出解析与运行器选择仅以合成输出 + mock 验证，未实机执行；Linux bwrap 沙箱同样待实机验证。
- 共享机器负载漂移：M3 基准的主/手动通道已改为按轮交错采样（D021/F015），15% 手动误差与 1.2x 阈值未变；极端负载（load avg >5）下跨进程独立计时仍可能有噪声，相关测试用配对差中位数与有界重试（F015）。
- 内核候选会启动测试与评估两个沙箱子进程；CLI 实测约 0.5s/次（含 7 次基准 + 9 次手动校验），不追求极低延迟，热路径不受影响。

---

## M4：Agent 闭环（完成，2026-12-25）

**目标**：Agent 读报告，提出补丁/优化，按权限模式走审核；人只在需要决策时出现。

范围（全部完成）：
- [x] 诊断/补丁提示与工具：`keel agent SCRIPT` 先跑基线并产出可读诊断（热点函数/文件行号、优化状态/后端/加速比、运行时回退原因、异常、证据摘要、相关代码片段），Agent 拿到诊断、verdict 与片段后提交结构化提案 `keel.m4.proposal.v1`（完整新文件内容 + 可选 evaluation）；LLM 始终在运行时之外；
- [x] 三种模式：`advisory`（只报告，校验提案但不应用/不建分支）、`pr`（默认，隔离 `git worktree` + 新分支 `keel/agent-*` 应用改动 → 证据通过才提交并产出带证据包的本地 PR 记录 `pr.json`/`pr.md`）、`auto`（白名单低风险变换 + 证据通过才 `--no-ff` 合并，记录 `git revert -m 1` 回滚命令；越界或合并失败回退 `fallback_pr`）；
- [x] 白名单示例（按实际 before/after AST/diff 验证，不信任标签）：`local-annotation`（只加局部变量注解）、`loop-invariant-hoist`（纯循环不变量提升并反向还原与基线 AST 等价）、`pure-specialization-marker`（只在顶层 `def` 正上方加 `# keel: specialize` 标记）。仅单个入口脚本改动且命中白名单才可 `auto` 合并；
- [x] 禁止改测试/期望值/策略：提案修改已有测试文件、测试清单、`policy.py`、`.git/.keel`、越界路径或空改动一律拒绝（退出码 1）并把原因写入 `audit.jsonl`；允许在 `tests/` 下新增补充测试（计入 `added_tests`），但这会使 `auto` 越界回退 PR；脏工作区/非 git 仓库/detached HEAD 拒绝不改动；
- [x] 所有 Agent 产物带证据包与审计日志：`agent.json`/`diagnosis.md`/`evidence.json`/`evidence.md`/`pr.json`/`pr.md`/`test-manifest.json`/`audit.jsonl`；证据未 `pass` 不提交、不开 PR、不合并并删除临时 worktree/分支（`blocked`）；
- [x] Skill：`skills/keel/SKILL.md` 教编码 Agent 运行、读报告、写提案、权限模式、安全红线与何时找人；`skills/README.md` 索引。

不做（保持）：让 LLM 进执行热路径；无人值守自动改核心逻辑/公共 API/数据布局/并发代码；网络 PR 服务。

**验收**：
1. [x] 运行 `keel run` → Agent 产出可读诊断，并生成一个带证据包的 PR：
   - 证据：`tests/test_agent_core.py::DiagnosisTests`（2 条：热点/优化/回退/证据/片段/异常）；`tests/test_agent_workspace.py::test_pr_mode_creates_branch_pr_artifacts_evidence_and_audit`（`diagnosis.md` 含 `dot` 与代码片段；`pr.json`/`pr.md` 引用 `evidence.json` 的 `bundle_id` 与 `pass`）；实测 `pr_ready`、bundle `e_1490e5effe2b`、tests 2/2、diff/fuzz `pass`、bench `not_applicable`（F014）。
2. [x] 任何模式下 Agent 不会静默修改工作区（`git status` 干净或仅分支改动）：
   - 证据：`tests/test_agent_workspace.py` 三条（`pr` 后 `main` 未动、干净、源码未改，改动只在 `keel/agent-*` 分支；`advisory` 与无提案不改动）；`tests/test_agent_auto.py::test_auto_with_out_of_scope_change_falls_back_to_pr`（回退 PR 不改 `main`）；实测 `pr` 后 `git status` 为空、`main` 源码未变（F014）。
3. [x] 尝试改测试时被拒绝并记录原因：
   - 证据：`tests/test_agent_core.py::test_modifying_existing_test_is_rejected_with_reason`；`tests/test_agent_workspace.py::test_proposal_modifying_existing_test_is_rejected_and_audited`（`rejected`、原因含路径与 `protected`、审计 `proposal_rejected`、无分支/无证据/无 PR、测试文件未变）；`tests/test_agent_cli_skill.py::test_advisory_rejects_test_modification_and_records_reason`；实测拒绝原因为 `protected test file cannot be modified or deleted: tests/test_sample.py`（F014）。
4. [x] `auto` 模式只接受白名单变换，越界即回退到 PR 模式：
   - 证据：`tests/test_agent_core.py::WhitelistTests`（3 条白名单通过 + 语义变化/错误使用/未知变换拒绝）；`tests/test_agent_auto.py::test_auto_merges_whitelisted_passing_change_and_records_rollback`（真实 merge commit、`git revert -m 1` 回滚实测生效）、`test_auto_accepts_pure_specialization_marker_whitelist`、`test_auto_with_out_of_scope_change_falls_back_to_pr`（标签声称 `loop-invariant-hoist` 但实际不是 → `fallback_pr`、不合并、保留 PR 分支）；`tests/test_agent_cli_skill.py::test_auto_falls_back_to_pr_when_proposal_adds_new_test`；实测越界原因 `auto-merge fallback: whitelist rejected: loop-invariant-hoist did not add a hoisted invariant assignment`（F014）。
5. [x] 无 Agent/无网络环境下 M1–M3 功能不受影响：
   - 证据：`agent.py` 仅标准库、无网络/LLM 调用；M1–M3 代码路径未依赖 `agent`；全量 102 条测试全部通过（含原 73 条 M1–M3 测试、M4 新增 28 条与计时稳定性修正 1 条，均不依赖外部网络）；`skills/keel/SKILL.md` 本身不进入运行时。

测试命令：`.venv/bin/python -m unittest discover -s tests -v`（**102 条通过**，约 38–62s，随共享机器负载变化；新增 M4 测试 28 条：13 core + 5 workspace + 4 auto + 6 CLI/Skill；另加 1 条 D021 交错采样测试）。

**风险/局限**：
- “PR”是本地隔离分支 + `pr.json`/`pr.md` 记录与证据包，不调用网络托管平台（本仓库无 remote、`gh` 也未接入）；接 GitHub/GitLab 托管 PR 属于部署集成，不在离线核心内。
- 提案只能完整替换文件内容（`changes[].content` 为完整文件）；证据差分仅针对入口脚本的函数，因此提案必须改动入口脚本，其他文件可作为补充改动一起进分支但不在差分覆盖内。
- `auto` 白名单是保守的结构验证（AST 等价/标记位置），不是对所有语义优化的完备证明；不认识的变换一律只能走 PR。
- `keel agent` 的评估需要缓存计划（`keel run` 预跑）或提案显式 `evaluation`（function/line/shapes）；无缓存且未给时拒绝并提示先 `keel run`。
- 测试保护仅覆盖 `--tests` 目录下的已有测试文件；目录外新增测试文件若命名像测试会在 `validate_proposal` 被拒绝，但目录外非测试文件仍可进入 PR 分支（需人审）。
- 脏工作区/未提交改动、非 git 仓库、detached HEAD 会在 `pr`/`auto` 下拒绝提案（先提交/切换分支）；`advisory` 仍只读诊断。
- 沙箱范围/局限同 M1–M3（macOS `partial`、Linux bwrap 待实机验证、pytest 待实机验证）。

---

## 以后（明确不在当前路线图）

- C/Rust 手写内核后端、Triton/GPU 后端；
- 高风险模块可选的形式合同/证明插件；
- 可选类型子集或带标注的 DSL；
- 自有 IR / 新语言（只有当前路线撞到硬天花板时才重新评估）；
- 自定义 VM / 重写解释器。

---

## 优先级与砍需求原则

1. **正确性 > 速度**：任何加速若不能证明语义一致，就保留解释执行；
2. **使用成本 > 功能多**：默认零声明、零配置；需要声明的东西一律降级为可选；
3. **确定性 > 智能**：执行路径不引入 LLM 和随机性；
4. **可回滚 > 自动化程度**：先能安全退回，再谈自动合入。

## 开放问题

- ~~Go daemon 从 M1 就拆分，还是先纯 Python runner、再抽 daemon？~~ 已决定（D011）：M1 纯 Python runner，Go daemon 延后到 M2 评估；接口保持 CLI / JSONL / JSON 语言无关。
- Numba 作为 M2 唯一后端是否足够验证闭环？倾向：先证明一条路，再加后端；实施前先验证 Python 3.13 环境兼容性。
- ~~包名 `keel-runtime` 是否与 PyPI 现有包冲突？~~ 已查：PyPI `keel-runtime` 已被无关项目占用（0.3.0）；改发行名 `keel-runtime-py`（D022），导入名/CLI 不变；随后 `keel` 仍被占用（2018 年的 0.1 项目），0.5.0 起最终改为 `keel-rt`（D023；`keel-py`/`keel-run` 被 PyPI 相似性规则拒绝）。
- Linux `full` 沙箱（bwrap）需要 Linux 实机验证后才能作为已证实的隔离能力。
