# Keel Skill（给编码 Agent 的入口说明书）

> M5-P0 起内部流水线命令改为 `keel internal manifest|evidence|agent ...`；旧写法 `keel evidence/...` 仍兼容（隐藏别名）。

Keel 是普通 Python 的默认安全执行层、自适应原生加速层与证据验收层。本 Skill 只教编码
Agent 怎么**使用** Keel；运行时安全、特化、守卫、回退、证据都不依赖本文件，也不依赖
LLM 或网络。

核心原则：**LLM 永远不在执行热路径上**。你（编码 Agent）在边上读报告、提补丁；补丁只有
在隔离分支上通过测试保护、差分/fuzz 与基准证据后，才会成为可审的 PR 或被白名单放行。

## 何时用

- 用户要求运行/优化普通 Python 脚本，并用证据判断“改对了没有”；
- 用户要把 Agent 生成的补丁通过权限模式交给 Keel 审核/开 PR/低风险自动合；
- 需要可审计的诊断、证据包、PR 记录与回滚信息。

## 一条命令接 AI 修复（M5-P2）

```sh
keel build path/to/script.py --out .keel-out --fix
# 只写提示词：.keel-out/agent/prompt.md（含诊断、体检建议、提案 schema、约束）；工作区零改动

keel build path/to/script.py --out .keel-out --fix --agent-cmd "<你的编码 Agent 命令>"
# Keel 以环境变量把任务交给你的 Agent：KEEL_FIX_PROMPT / KEEL_FIX_OUT（提案写入路径）/
# KEEL_FIX_REPORT / KEEL_FIX_SKILL / KEEL_FIX_SCRIPT / KEEL_FIX_WORKSPACE
# Agent 把 keel.m4.proposal.v1 JSON 写入 KEEL_FIX_OUT 或打印到 stdout；
# Keel 自动校验 → worktree → 测试保护 + 差分/fuzz + 基准 → PR（默认）/ 白名单合并（--auto）
```

结果写入 `<out>/fix.json`，并在 `report.md` 追加：`## AI 建议（未执行）` /
`## AI 建议（已通过证据）`（分支、`pr.md`、回滚命令）/ `## AI 建议（被拒绝：原因）`。

## 一条命令多轮 AI 优化（M7-S6 `keel optimize`）

```sh
# 只写提示词/计划：<out>/optimize/prompt.md、plan.json；工作区零改动，不写缓存
keel optimize path/to/script.py --out .keel-out

# 接入任意编码 Agent 做最多 N 轮（默认 2，最大 5）：
keel optimize path/to/script.py --out .keel-out --rounds 2 --agent-cmd "<你的编码 Agent 命令>"

# 配置一次长期复用（无需每次写 --agent-cmd）：
export KEEL_AGENT_CMD='<你的编码 Agent 命令>'
# 或写项目配置 .keel/optimize.json：
# {"agent_cmd": ["<命令>", "<参数1>", "<参数2>"]}   # 也可以是单个字符串命令
```

Agent 命令优先级：显式 `--agent-cmd` > 环境变量 `KEEL_AGENT_CMD` > `.keel/optimize.json` 的 `agent_cmd`。
全都未配置时命令返回 `status=prompt_ready`（退出码 0），在 stdout/JSON 的 `next_step` 给出单行可复制指引
（`export KEEL_AGENT_CMD=...` 或 `keel optimize --agent-cmd ...`），真实缓存零条目、工作区零改动。
报告 `optimize.json` 额外包含 `agent_config`（来源/命令/配置路径/issue）与 `next_step`。

Agent 契约：每轮读环境变量 `KEEL_OPTIMIZE_CONTEXT`（context JSON）、`KEEL_OPTIMIZE_ROUND`（1 起）、
`KEEL_OPTIMIZE_OUT`（候选包写入路径），可选 `KEEL_OPTIMIZE_PROMPT` / `KEEL_OPTIMIZE_REPORT`；
把 `keel.m6.ai.v1` 候选包写入 `KEEL_OPTIMIZE_OUT`（或打印到 stdout）。Keel 对每轮候选跑白名单 +
测试保护 + 差分/fuzz + 基准证据门禁，只在 staging 缓存中比较，实测加速比严格更优才替换最佳；
最终只把最佳内核安装进工作区缓存。完整记录在 `<out>/optimize.json` 与 `optimize.md`（`rounds` /
`adopted` / `rejected` / `evidence` / `rollback`），每轮证据在 `<out>/optimize/round-N/`。
退出码：0 = 至少采纳或已是最优（无 Agent 的 prompt_ready 也返回 0）；1 = 候选全部失败/空包；
2 = 用法/输入错误。`--json` 只输出机器可读报告；`--auto` 仅对源码候选走 M4 白名单合并。
不可编译热点（如生成器表达式）的提示词包含中文类别、原因与改前/改后示例；Agent 返回 `source` 候选时
自动补全热点 `evaluation`，走测试保护 + 差分/fuzz + 基准证据管线；失败时报告中文原因且不破坏工作区。
`keel build`/`keel run` 的没加速摘要与报告也会给出“下一步”（手动按改前/改后改，或接入 Agent 自动改写）。

## 第三方库热点可见性与只读观测（M11-S2）

`keel build`/`keel run` 遇到 `site-packages` 里的热点时，会在“没加速”列表和 `report.md` 中列出库函数、路径、unsupported ops 与原因（只读分析，不改库文件），并在 `truncated=true` 时标注“只采集到部分事件”。需要显式观测库函数时：

```sh
keel build path/to/script.py --out .keel-out --observe-lib textdistance
keel run path/to/script.py --out .keel-out --observe-lib jieba --observe-lib /path/to/lib.py
```

`--observe-lib MODULE_OR_FILE` 可重复、默认关闭；只在显式传入时包装目标模块/函数/类方法并记录 `library_observation` 与库函数字节码 trace。M11-S3b 起，对观测到且通过严格守卫的库类方法（如 `textdistance.Levenshtein._cycled`）`keel build` 可只读编译，之后热 `keel run` 会自动从缓存 plan 派生库观测目标并命中内核（无需重复传 `--observe-lib`）；S4b 起对象容器 IR 还支持局部 dict（构造/查找/成员测试/下标写入）、`s[a:b]` 字符串切片与 `self.FREQ` 实例 dict 缓存，可编译 `jieba.Tokenizer.get_DAG` 与 `calc`（S4c 闭包/`max` 生成器对象 IR；build 微基准约 1.40x/1.91x，warm 99976/99976 命中内核、0 回退；库文件只读不改）；未覆盖的库代码（如 `viterbi`、`DELETE_SUBSCR`/字典合并）仍只报告原因。

## 数值列表字节码 IR（M11-S3a）

- 入口脚本局部数值列表（`BUILD_LIST`、重复/拼接、下标读写、`append`、`len`）、`min`/`int`、双参 `range` 可编译为 `intvec` 内核；Levenshtein DP 入口脚本实测内核 12.41x。
- M11-S3b 已补齐库类方法 `self`/`self.test_func` 特化与 warm 自动派发：真实 `textdistance` 热 `keel run` 22.48x（`keel build --observe-lib textdistance` 后自动命中）；`jieba` 的 `Tokenizer.get_DAG`/`calc` 在 S4b/S4c 已可编译，整库公平热运行 1.01x（≥2x 目标未达；短块调用边界地板，S4d 转向外层调用链融合）。M11-S4a 起，库热点 advice 会给出结构化 `blockers`（闭包/生成器表达式、字典/成员测试/下标写入、字符串切片等分类）与可操作的 `before/after` 改写示例，`report.md` 渲染「阻塞分类」；S4c 继续闭包/生成器表达式与 `calc`/`viterbi` 对象 IR。

## 平台自诊断（M7-S8 `keel doctor`）

```sh
keel doctor                      # 输出 keel.m7.doctor.v1 JSON；关键项失败退出 1
keel doctor --aot .keel-aot      # 也可用 KEEL_AOT_DIR 检查已导出的 AOT 目录
```

检查 Python 版本、平台/架构、编译器（`KEEL_CC`/`cc`/`clang`）、缓存目录可写性、沙箱后端、AOT 目录与字节码 schema。缺编译器/缓存不可写时 `ok=false` 退出 1 并给中文修复建议；沙箱退化为 `none` 或 AOT 目录异常记为 `warn` 不阻塞（详见返回的 `checks[*].hint`）。

## 启动剖析与 AOT 预编译（M7-S7）

```sh
keel run path/to/script.py --out .keel-out --profile-startup   # 或 KEEL_PROFILE_STARTUP=1
# 输出/写 <out>/startup_profile.json：python_boot/import/sandbox/profile_or_cache/compile/script/total
keel build path/to/script.py --out .keel-out --aot .keel-aot   # 导出 keel.m7.aot.v1 清单 + 预编译内核
keel run path/to/script.py --out .keel-out                     # 自动发现 .keel-aot/ 或 keel.aot/（无需再传 --aot）
keel run path/to/script.py --out .keel-out --no-aot             # 关闭自动发现；显式 --aot / KEEL_AOT_DIR 仍优先
keel run path/to/script.py --out .keel-out --aot .keel-aot     # 显式路径，优先级最高
```

`keel run` 会从脚本所在目录向上到工作区根依次查找 `.keel-aot/manifest.json` 与 `keel.aot/manifest.json`，同时匹配当前脚本 `code_hash`、硬件指纹和平台时直接复用预编译内核，不调用编译器；`--aot`/`KEEL_AOT_DIR` 显式路径优先于自动发现，`--no-aot` 只关闭自动发现。AOT 清单与内核被篡改/缺失、脚本 code hash 变化、hardware/platform 不匹配时拒绝使用并安全回退（有编译器则重建，否则明确报原因），绝不执行未校验产物。

## 标准流程

1. **先跑基线并读报告**（不经过 Agent 改任何文件）：

   ```sh
   keel run path/to/script.py --out .keel-out
   ```

   看 `report.md` / `runs.jsonl`：热点函数、优化状态（`prepared` / `applied` /
   `fallback` / `not_supported` / `discarded`）、回退原因、加速比。
   只想要可读诊断时：

   ```sh
   keel internal agent path/to/script.py --mode advisory --out .keel-out/agent
   ```

2. **按报告写提案**（不要直接改用户工作区；把完整新文件内容写进 JSON）：

   ```json
   {
     "schema": "keel.m4.proposal.v1",
     "summary": "Add a float annotation to dot's accumulator",
     "diagnosis": "Report points at dot; annotate local accumulator only.",
     "transform": "local-annotation",
     "changes": [
       {"path": "path/to/script.py", "content": "<full new file content>"}
     ],
     "evaluation": {"function": "dot", "line": 19, "shapes": [[200000], [200000]]}
   }
   ```

   `evaluation` 可省略：Keel 会从 `keel run` 准备好的缓存计划读取函数/行号/形状；没有
   缓存计划时最好显式给出。提案只能改入口脚本（`keel agent` 的 `<script>`），这样证据
   包里的差分/fuzz 才覆盖真实候选。

3. **让 Keel 校验、跑证据、走权限**（默认 `--mode pr`）：

   ```sh
   # 默认：隔离 worktree 中应用 → 测试保护 + 差分/fuzz → 通过才提交分支并开本地 PR
   keel internal agent path/to/script.py --proposal proposal.json --out .keel-out/agent

   # 只读报告：校验提案但不改任何文件
   keel internal agent path/to/script.py --mode advisory --proposal proposal.json --out .keel-out/agent

   # 显式授权：白名单低风险且证据通过才自动合入；越界自动回退到 PR
   keel internal agent path/to/script.py --mode auto --proposal proposal.json --out .keel-out/agent
   ```

4. **读产物并决定下一步**：`diagnosis.md`、`evidence.json` / `evidence.md`、
   `pr.json` / `pr.md`、`agent.json`、`audit.jsonl`、`test-manifest.json`。

## 权限模式

| 模式 | 行为 |
|---|---|
| `advisory` | 只运行基线、产出诊断；校验提案但**不应用**、不建分支、不写证据/PR（被保护提案仍拒绝并记录）。 |
| `pr`（默认） | 在独立 `git worktree` + 新分支 `keel/agent-*` 应用完整文件修改，跑测试保护 + 差分/fuzz；证据 `pass` 才提交并写出带证据包的本地 PR 记录；不合并。失败则不保留分支。 |
| `auto` | 先按 `pr` 评估；只有**单个入口脚本改动**且实际 diff 通过白名单校验、证据 `pass`，才在干净工作区用 `--no-ff` 合并并记录可回滚命令。任何越界/合并失败回退为 `fallback_pr`，只保留 PR 分支。 |

`auto` 白名单（按实际 before/after 内容验证，不信任标签）：

- `local-annotation`：只增加局部变量类型注解（参数/返回注解或语义变化都不算）；
- `loop-invariant-hoist`：把纯循环不变量赋值提升到 `for` 前，替换回原表达式必须与 AST 等价；
- `pure-specialization-marker`：只在顶层 `def` 正上方增加 `# keel: specialize` 标记行。

## 安全红线（必须遵守）

- **禁止修改已有测试、期望值或运行时策略来让结果变绿**。`tests/` 下已有测试文件（及测试
  清单、`python/src/keel/policy.py`、`.git`/`.keel`）被提案改动会被直接拒绝并写入审计日志；
  允许在 `tests/` 下**新增**补充测试，但它会让 `auto` 越界回退到 PR。
- 不直接在工作区 `edit`/`write` 用户源码；只用提案 JSON 交给 `keel agent`。任何模式下
  Agent 都不应留下未提交的工作区改动（`git status` 干净或仅有新的 `keel/agent-*` 分支；
  `auto` 合入后主分支干净且可 `git revert -m 1 <merge_commit> --no-edit` 回滚）。
- 工作区有未提交的已跟踪改动、不是 git 仓库或 detached HEAD 时，`pr`/`auto` 会拒绝提案
  （先提交/暂存或切分支）；`advisory` 仍可只读诊断。
- 证据不是 `pass`（`fail` / `insufficient_evidence`）时不会创建 PR 或自动合入；不要绕过
  `keel evidence` / `keel agent` 的 verdict 直接宣称“优化有效”。
- 不要让 LLM 进入运行时热路径，不调用网络升级 UI；无 Agent/无网络时 `keel run`、
  `keel evidence`、`keel manifest` 必须照常工作。

## 输出与退出码

`keel agent` 退出码：`0` = 仅报告 / PR 就绪 / 已合并 / 白名单回退 PR；`1` = 提案被拒绝或
证据未通过（blocked）；`2` = 用法/输入路径错误（如脚本不存在、非法 mode）。

- `agent.json`（`keel.m4.agent.v1`）：status（`report_only` / `pr_ready` / `merged` /
  `fallback_pr` / `blocked` / `rejected`）、mode 与 mode_effective、诊断路径、证据
  bundle/verdict、分支/提交/回滚、reasons、run 产物。
- `evidence.json` / `evidence.md`：`keel.m3.evidence.v1`，测试保护 + 基线 vs 候选差分/
  fuzz（补丁基准 `not_applicable`）。
- `pr.json` / `pr.md`（`keel.m4.pr.v1`）：分支、base/head/merge commit、改动文件、
  证据包引用、白名单结果、回滚命令、审计日志路径。
- `audit.jsonl`：每个事件带 UTC 时间戳；包含 baseline_run、proposal_validated 或
  proposal_rejected、branch_created、changes_applied、whitelist_checked、
  evidence_built、proposal_blocked / commit_created、auto_merged / auto_fallback、
  pr_created、agent_finished 等。
- `test-manifest.json`：基线测试目录哈希清单（`keel.m3.test-manifest.v1`），用于拒绝
  修改/删除已有测试。

## 什么时候必须找人

- 证据 `fail` 或 `insufficient_evidence`（修复代码/补测试后再提，而不是改旧测试）；
- 提案不是白名单变换却希望自动合（只能走 PR 人审）；
- `auto` 回退 PR、合并冲突或回滚冲突；
- 想改公共 API、数据布局、并发代码、策略/权限，或需要越过默认沙箱/配额。


## Core-1 生成与迁移（M9-S7）

Keel 的 Core-1 是有限核心语言（标量/数组/record/enum/Result/Option/受限 match/循环与 `main` 输入输出边界），
通过 `keel core check` 后会直接编译为本机机器码（`backend=core1-native`），不再走 Python 热点路径。

- **Agent 门禁**：让 Agent 写 Core-1 时使用 `keel.corelang.agent_gate.render_prompt(...)`；Agent 只输出 Core-1 源文件，
  必须先用 `keel core check <候选文件>` 校验（语法+语义+IR 可编译），非法候选不得进入编译/合并。
  `validate_agent_output(source)` 返回结构化中文违规项/改法且不写工作区。
- **旧 Python 热函数迁移原型**：

  ```sh
  keel core migrate path/to/script.py --function hot_fn --json    # 只打印候选，默认不改源文件
  keel core migrate path/to/script.py --function hot_fn --out .keel-core1
  keel core migrate path/to/script.py --function hot_fn --out .keel-core1 --json
  keel core migrate path/to/script.py --function hot_fn --apply   # 需 git 干净；写回前校验 + 备份/差异 + 原子替换
  ```

  只支持可证明的纯计算子集（标量循环、数组循环、条件聚合、纯递归、固定字段 record 构造/字段聚合）；
  dict/set、字符串、闭包/嵌套函数、try 异常、生成器、默认参数、属性方法调用等会逐条给出中文原因，不伪造成功。
- **optimize 引导**：`keel optimize` 的提示词与报告会附带 Core-1 迁移摘要、`keel core check` 校验命令和
  `keel core migrate` 目标；原有 `keel.m6.ai.v1` 候选包与证据门禁不变。

## M13 AI 项目工作流（Host + Core-1）

构建/优化完整项目时，不要把所有逻辑塞进 Core-1：先用 Python Host 完成可运行应用并写测试，再用 profiling 证据决定是否对纯计算热点下沉 Core-1。完整流程、命令、错误修复闭环与禁止事项见 `docs/AI_PROJECT_WORKFLOW.md`；可直接复制的 Host 模板见 `templates/m13_host_app`，提示词/修复模板见 `templates/m13_ai_project/prompt.md`、`templates/m13_ai_project/error_recovery.md`。

```sh
keel project build DIR
keel project test DIR                 # 必须先全通过，后续优化不得改旧测试期望
keel project run DIR -- [args]        # 默认最小权限；网络/写入等显式申请
keel core check kernels/foo.core      # 仅对适合热点写 Core-1 后做接口/类型校验
keel service start DIR --name api --network allow --health-url "http://127.0.0.1:{port}/health" --json
```

- 工作流：需求 → 完整 Host → 测试/验证 → profiling/识别热点 → 仅适合热点写 Core-1 → 接口/类型校验 → 构建 → 测试 → 性能对比 → 保留或回退。
- 错误修复闭环：类型错误/结果错误/ABI 不匹配/编译失败按文档处理；先回退正确 Host，修复后重跑完整测试与性能复核。
- 禁止：为了使用 Core-1 强行重构全部逻辑、牺牲正确性、修改已有测试/期望或伪造基准；不宣称 Linux/macOS 隔离等价或未实现评测已通过。
