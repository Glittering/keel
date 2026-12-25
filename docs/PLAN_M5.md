# Keel M5 规划：从「Agent 验收工具」到「一键加速器」

> 状态：**P0 完成（v0.6.0）、P1 完成（v0.7.0）、P2 完成（v0.8.0，2026-12-25）**。执行时每完成一步勾选。
> 上游：`docs/VISION.md`（定位不变）、`docs/PLAN.md`（M0–M4 已完成）、`docs/DECISIONS.md`。
> 本阶段要解决的用户原话：「现在的 keel 不是太好用……最简单的，不应该是用 keel run，或者 build 一下，
> 然后 ai 就把代码给改好了，能够加速，能够用 C 等编译的地方都给处理好了。如果有些因为代码写的问题
> 没法加速、还有性能问题的地方，都会给标注出来，说明原因，告诉怎么优化，并给出优化的代码。」

---

## 0. 目标与非目标

**目标（用户视角只有两条命令 + 一份人话报告）：**

```sh
keel run app.py      # 平时就用这个：沙箱里跑，能加速的自动加速，终端只打三行摘要
keel build app.py    # 体检 + 预编译：分析热点 → 生成/验证 C 内核 → 写缓存 → 出报告
```

报告固定两栏：

1. **已加速**：函数、文件:行号、基线耗时、内核耗时、加速比、缓存状态（已写入 / 命中）；
2. **没加速**（按耗时排序）：文件:行号、函数、耗时占比、**白话原因**、**改写后的代码**、**预计收益**。

原来的 `manifest / evidence / agent` 收进 `keel internal ...`（AI/验收用，主帮助里不再出现）。

**明确不做（避免过度承诺）：**

- 不做「全量静态编译 Python」：动态语义（字典/属性/import/异常）无法安全全量编译。Keel 只对
  **可证明等价**的热点循环生成 C 内核 + 运行时守卫，条件不满足自动退回纯 Python，结果永远一致。
- 不改用户源码。唯一的自动改动是 P2 的 `--fix`：经提案 → 隔离分支 → 证据 → PR（复用 M4）。
- LLM 永不进入运行热路径；`run` / `build` 离线可用。
- Python 解释器启动与 import 时间不在加速范围内；能省的是 cProfile 开销与热循环本身。

**阶段与版本**：P0 体验收口（v0.6.0）→ P1 真加速（v0.7.0）→ P2 AI 闭环产品化（v0.8.0）。

---

## 1. M5-P0：体验收口（v0.6.0）

> 验收一句话：拿一个「有热点但没加速」的真实脚本跑 `keel build`，报告指出**正确的函数**、说人话、给出能直接用的改写代码；`keel --help` 只剩主命令。

### 步骤

1. [x] **CLI 收敛**（`python/src/keel/cli.py`）
   - 新增 `keel build <script> [--out DIR] [--wall-ms/-–cpu-ms/--mem-mb]`：
     沙箱基线运行（带 profile）→ 选热点 → 对可处理热点编译/验证/基准/写缓存 → 写报告；
     退出码：`0` 成功（含「有未加速项」）、`1` 基线运行失败、`2` 用法/输入错误。
   - `keel run` 终端摘要精简为 3 行（结果行、加速行、报告路径）；`--verbose` 保留现在的完整摘要。
   - `keel internal manifest|evidence|agent` 接管原实现；顶层旧命令保留为隐藏别名（`--help` 不显示），
     退出码与产物路径不变，保证现有脚本/测试可用。
   - `keel status` 只显示版本、`run`/`build` 用法与 `internal` 提示；`plan` 保留。
2. [x] **热点选择修正**（新模块 `python/src/keel/advice.py`，`optimizer.analyze_record` 改用它）
   - 候选只来自用户源码里的真实 `def`；过滤 `<module>`、`<built-in …>`、`_imp`/`importlib`/编解码等框架帧。
   - 按 self ms 排序取 top-N（默认 5），记录 `func / file / line / self_ms / share / calls`。
   - 回归用例：`<module>` 比热点函数更热时仍选热点函数（现在会错选 `<module>`）。
3. [x] **人话报告**（`python/src/keel/report.py`）
   - `report.md` 新增固定两节：`## 已加速`、`## 没加速`；原有字段（沙箱、配额、热点表）保留。
   - 终端摘要与 `report.md` 共用同一份结构化数据（新增 `advice` 列表写进 `RunRecord`）。
   - 每句原因都是中文白话，不出现 `UnsupportedPattern` 的内部英文消息（内部消息只放 JSON）。
4. [x] **建议引擎（离线、确定性，先覆盖 6 类）**（`python/src/keel/advice.py`）
   - A. 差一点就能编：int 累加器、`for i in range(len(a))`、`acc += a[i]*b[i]`、多累加器、带 `if` 的累加 →
     给「改成标准累加循环即可自动加速」的改法；
   - B. 循环里字典/对象属性访问（`r["price"]*r["qty"]`）→ 给 numpy 结构化/平行数组向量化改写 + 预估；
   - C. 循环里调函数/构造对象 → 建议内联或把属性/方法取到循环外（附代码）；
   - D. 列表推导/`sum(x for x in ...)` → 给 `numpy` 或 `map/sum` 改法；
   - E. IO/等待类热点 → 标注「不是计算热点，加速器不处理」；
   - F. 热点在第三方库内部 → 标注「非用户代码」，只给替代调用建议。
   - 每条建议字段：`kind / reason / before / after / est_gain(高|中|低) / confidence`；
     `after` 必须过 `ast.parse`；无法给建议时明确写「暂无自动建议」。
5. [x] **测试与验收**
   - 新增 `tests/test_m5_build.py`：build 产出两栏；未加速项含中文原因 + `before/after` + `est_gain`；
     `hello_hotloop` 的 build 报告「已加速」含 `dot`。
   - 新增 `tests/test_m5_cli_surface.py`：`keel --help` 顶层只列 `run/build/internal/status/plan`；
     旧 `manifest/evidence/agent` 命令仍可用；`keel run` 默认摘要 ≤ 6 行。
   - 手工验收：`total_prices(rows)`（30 万行 dict 求和）→ 报告指向 `total_prices`，
     原因是「循环里有字典查找，C 内核无法保证等价」，给出 numpy 改写与预估收益。
   - 全量测试：除本机环境限制的 `test_cpu_quota_kills_and_marks_cpu_limit` 外全部通过。

---


**P0 实施/验收记录（2026-12-25，v0.6.0）**：
- 新增 `python/src/keel/advice.py`（`keel.m5.advice.v1`），`report.py` 新增「已加速 / 没加速」两节与 `render_build_summary`；`cli.py` 新增 `build`、`internal`，旧 `manifest/evidence/agent` 走 argv 别名；
- 新测试 `tests/test_m5_build.py`（8 条）+ `tests/test_m5_cli_surface.py`（5 条）；更新 `test_run_basic` 的摘要断言与 `test_agent_cli_skill` 的 `status` 断言；
- 手工验收：`total_prices(rows)` 30 万行 dict 求和 → 报告指向 `total_prices`（不再是 `<module>`），原因「循环里在按字段/属性取值」，改后代码 `np.asarray + np.sum`（`ast.parse` 通过），预计收益「高（数据已是 numpy 数组时）」；`int 0` 初值 → 建议改 `0.0`；`for i in range(n)` → 建议改 `zip`；
- 全量测试：114/115 通过；唯一失败仍是本机环境限制的 `test_cpu_quota_kills_and_marks_cpu_limit`（与本次无关）。

## 2. M5-P1：真加速（v0.7.0）

> 验收一句话：多种常见热点能从「不建议」变成「已加速」且结果与 Python 完全一致；缓存命中后再跑明显更快。

### 步骤

1. [x] **模式扩展**（`optimizer.extract_pattern` + `codegen.py` + `runtime_opt.py` 守卫；每模式独立测试类）
   - S1 索引循环：`for i in range(len(a)): acc += a[i]*b[i]`（单参数 `range(n)` 同理）。
   - S2 多累加器 / 更多表达式：`acc1 += …; acc2 += …`；`acc += x*x`、`abs(x)`、`max(x,0)`、`x if x>0 else 0`。
   - S3 min/max 归约：`if x > m: m = x` 或 `m = max(m, x)` 的单循环。
   - S4 整数归约：int 累加器，C 侧 int64 + 溢出检测（越界即走守卫回退 Python 大整数）。
   - 每个模式必须过：3 组差分 + 12 组 fuzz + 守卫正反例 + 同机基准 ≥1.2x，才写缓存；
     编译通过但没到 1.2x 或未通过验证 → 报告写「已尝试，未启用」及原因，不静默丢失。
2. [x] **缓存命中免 profile**（`optflow.py` / `runner.py`）
   - 工作区缓存里有当前代码哈希的计划时，子进程跳过 cProfile、直接带守卫执行；
     报告标 `hotspot source: cached plan`，摘要/报告不再打印 cProfile 热点表。
   - 验收：`examples/hello_hotloop.py` 冷 / 热两次 `keel run` 的 wall 对比（热 startup < 冷 50%），
     `dot` 仍 applied 且加速比 ≥100x，输出一致。
3. [x] **建议引擎扩展**
   - list/zip 归约直接生成 numpy 版本（含 dtype/shape 注意事项）；
   - 报告附「当前能被自动编译的写法清单」，让用户知道边界在哪。
4. [x] **演示样例**：新增 `examples/optimize_me.py`（3 个热点：1 个可编、1 个差一点、1 个需向量化）供 `keel build` 演示。
5. [x] **测试与验收**：每模式红→绿；全量测试；`keel build examples/optimize_me.py` 报告同时出现「已加速 1 / 没加速 2（带改法）」；
   热启动耗时实测写入 `findings.md`。

---


**P1 实施/验收记录（2026-12-25，v0.7.0）**：
- 模式：`optimizer.py` 重写为 v2 模式（保留旧单累加器兼容字段）；支持索引循环（`range(len(a))` 与 `n = len(a); range(n)`）、多累加器（返回元组）、`abs/max/min/条件表达式`、`if x > m: m = x` 与 `m = max(m, x)` 的 max/min 归约、整数累加器（int64 输入 + `__builtin_add_overflow` 溢出回退 Python；`-fwrapv`）；`codegen.py` 新增自描述 v2 ABI（`keel_abi()`）+ 兼容旧 ABI；`runtime_opt.py` 按 pattern 选 float64/int64 守卫；`_verify.py` 按 pattern 生成 int/float 用例并比较元组/整数；`optflow.py` 校验观测 dtype、索引循环要求等长输入；
- 缓存命中免 profile：`runner.py` 在命中缓存计划且非 `build` 时设 `KEEL_PROFILE_SKIP=1`，`_bootstrap.py` 跳过 cProfile 写 `profile.skipped=true`；记录 `hotspot_source="cached plan"`，报告标 Hotspot source 并说明跳过 profile；`keel build` 仍强制 profile 以继续报告剩余热点；建议引擎在无 profile 时用优化记录生成「已加速」；
- 建议引擎：可编译但非本次目标的热点给 `not_selected` 提示；int 初值遇 float 输入仍给 `int_accumulator`；`input_not_eligible`/`guard_fallback` 文案补充 int64；
- 样例 `examples/optimize_me.py`：`keel build` → 已加速 1（`dot_index` 索引循环，实测 141.8x）/ 没加速 2（`dot_int` 初值整数、`total_price` 字典字段）；
- 实测热启动（`hello_hotloop.py`，3 次中位数）：冷 719.4 ms → 热 126.6 ms（17.6%，验收 <50% 通过）；`dot` 仍 applied；
- 测试：新增 `tests/test_m5_patterns.py` 9 条（索引循环两种写法、多累加器、abs/max/条件表达式、min/max 归约 3 种、int64 正确性与溢出回退、守卫 dtype、optimize_me 集成、热启动免 profile、int64 端到端）；全量 124 条 → 123 通过（唯一失败仍是本机 `RLIMIT_CPU` 环境限制的 `test_cpu_quota_kills_and_marks_cpu_limit`）。

## 3. M5-P2：AI 闭环产品化（v0.8.0）

> 验收一句话：`keel build app.py --fix` 一条命令把「体检 → 让外部 Agent 写补丁 → 验证 → PR/白名单合并」串起来，安全边界与 M4 完全一致。

### 步骤

1. [x] **`keel build --fix`**（`cli.py` + 新 `python/src/keel/fixer.py`）
   - [x] `--agent-cmd "<外部 Agent 命令>"`：把诊断（`diagnosis.md` + 提案 schema 说明，复用 `skills/keel/SKILL.md`）
     交给该命令，回收 `keel.m4.proposal.v1` 提案 JSON；
   - [x] Keel 自身零网络、无内嵌 LLM；未给 `--agent-cmd` 时只打印「给 Agent 的现成提示词 + SKILL 路径」，不改任何文件；
   - [x] 回收的提案走既有 M4 管线：validate → `git worktree` 隔离应用 → 证据（测试保护 + 差分/fuzz + 基准）→
     默认 `pr`；`--auto` 时白名单低风险才合并并记录回滚；所有事件进 `audit.jsonl`。
   - [x] 结果并入体检报告：`## AI 建议（已通过证据）` / `## AI 建议（被拒绝：原因）`，附 `pr.md` 路径与回滚命令。
2. [x] **安全边界不变**：改已有测试/测试清单/策略/越界路径 → 拒绝；证据非 `pass` 不落 PR；脏工作区拒绝。
3. [x] **测试与验收**（`tests/test_m5_fix.py`）
   - [x] 用桩 agent 命令（本地脚本输出固定提案）跑通 `build --fix` → `pr_ready`，生成 `pr.json`/`pr.md`；
   - [x] 拒绝路径：提案改测试、证据失败、越界变换 → 报告写拒绝原因，不产生分支/合并；
   - [x] 无 `--agent-cmd` → 零改动（`git status` 干净）。

---

## 4. 跨阶段约定

- **先红后绿**：每步先加失败测试再实现；每阶段结束跑全量测试。
- **纯标准库**：核心（run/build/advice）不引入第三方依赖；numpy 仍只在 `extras [optimize]`。
- **兼容**：旧 `manifest/evidence/agent` 命令 → `internal` 下继续可用；`runs.jsonl` 只新增字段不删旧字段。
- **发布**：每阶段完成 → 升版本 → `python -m build python` + `twine check` → 上传 PyPI `keel-rt` →
  `git push` + tag + `gh release`（与 v0.5.0 流程一致）。
- **文档**：每阶段更新 README（只写 `run`/`build` 两条主命令）、ARCHITECTURE、DECISIONS（D024 M5 方向）、
  PLAN 勾选、`task_plan.md` / `progress.md` / `findings.md`。
- **诚实报告**：每个阶段的实测数据（加速比、热启动耗时、未覆盖场景）写进 `findings.md`，失败项如实保留。

## 5. 风险与应对

| 风险 | 应对 |
|---|---|
| 新模式的语义等价性出错（尤其 S4 整数溢出） | 先差分/fuzz/守卫测试；越界输入必回退 Python；溢出用专门 fuzz 用例覆盖 `2^63` 边界 |
| 免 profile 热启动时守卫配置没注入，导致「看起来快了」 | 验收同时断言 `applied` 与输出一致；对比实验固定在同一机器与负载下记录 |
| 建议引擎给出的代码不正确 | `after` 必须过 `ast.parse`，并配对应模式的单元测试；只做规则内确定性变换 |
| `--fix` 依赖的外部 Agent 质量参差 | Keel 只做验证/隔离/PR；证据不过一律拒绝，报告写明原因 |
| 报告改版破坏现有测试断言 | 保留旧字段与旧小节标题，新增小节；测试改为面向结构化 `advice` 字段断言 |


**P2 实施/验收记录（2026-12-25，v0.8.0）**：
- 接口：`keel build <script> --fix [--agent-cmd "<命令>"] [--auto] [--tests DIR]`；新模块 `fixer.py`（schema `keel.m5.fix.v1`）写出 `agent/prompt.md`（诊断 + 体检建议 + 提案 schema + 硬性约束 + SKILL 路径）并把路径通过环境变量交给外部命令：`KEEL_FIX_PROMPT` / `KEEL_FIX_OUT`（提案写入路径）/ `KEEL_FIX_REPORT` / `KEEL_FIX_SKILL` / `KEEL_FIX_SCRIPT` / `KEEL_FIX_WORKSPACE`；提案也可直接从 stdout 的 JSON 回收；
- 未给 `--agent-cmd`：`status=prompt_ready`，只写提示词到 `<out>/agent/prompt.md`，终端与报告追加 `## AI 建议（未执行）`，工作区零改动；
- 给出 `--agent-cmd`：回收提案 → `agent.run_agent(mode="pr"|"auto", proposal=...)` 走 M4 管线（validate → worktree → 证据 → PR/白名单合并 → audit.jsonl）；通过时 `pr_ready`/`merged`/`fallback_pr`，报告写 `## AI 建议（已通过证据）`（摘要/改动/证据 bundle/分支/PR 路径/回滚命令）；失败/拒绝（改测试、越界、脏工作区、证据不过、命令失败、无提案）写 `## AI 建议（被拒绝：原因）` 且不建分支、不合并；结果同时落 `<out>/fix.json`；CLI 退出码：build 失败或修复被拒绝/失败 → 1，prompt_ready 且 build 成功 → 0；
- 验收：`tests/test_m5_fix.py` 7 条全通过（PR 路径、stdout 提案、prompt-only 零改动、改测试拒绝、命令失败、无提案、`--auto` 白名单合并 + `git revert -m 1` 回滚）；手工 `keel build examples/optimize_me.py --fix`（无 agent-cmd）→ 提示词与报告小节正常、`git status` 仅本次代码改动；
- 全量测试：131 条 → 130 通过（唯一失败仍为本机 `RLIMIT_CPU` 环境限制的 `test_cpu_quota_kills_and_marks_cpu_limit`）。
