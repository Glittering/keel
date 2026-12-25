# Keel（龙骨）

> **普通 Python 的默认安全执行层、自适应原生加速层与证据验收层。**

写的时候是普通 Python；跑的时候自动进沙箱、按配额执行、热点自动变原生内核、失败自动退回；人只在异常和需要授权时出现。

**状态（2026-12-25）：M1、M2、M3、M4 完成** —— `keel run` 在默认沙箱与配额下运行普通 Python，产出 `runs.jsonl` 运行记录与 `report.md` 热点报告；M2 自动识别数值归约热点（如 `hello_hotloop.py` 的 `dot`），生成并编译 C 原生内核、加严格守卫、实测输出一致且 ≥1.2x 加速后写入缓存，下次运行自动启用，守卫不匹配则回退 Python 并记录原因；M3 的 `keel evidence` 把已有测试（unittest/pytest）、差分、fuzz/守卫与同机基准汇总成完整的 `EvidenceBundle` JSON 与 markdown 摘要并给出 `pass` / `fail` / `insufficient_evidence` 判决，`keel manifest` 记录测试文件哈希以拦截对测试的削弱；M4 的 `keel agent` 先跑基线产出可读诊断，接收外部编码 Agent 的结构化提案（`keel.m4.proposal.v1`），在隔离 `git worktree` 分支上应用并跑证据，通过才提交并产出带证据包的本地 PR 记录；`auto` 只对白名单低风险变换（局部注解、循环不变量提升、纯函数特化标记）自动合并并记录回滚命令，越界或证据失败安全回退/阻断；`skills/keel/SKILL.md` 教编码 Agent 使用；LLM 永不进入执行热路径。详见 [docs/PLAN.md](docs/PLAN.md)。

---

## 为什么做 Keel

几条绕不过去的事实：

1. 硬件只执行机器码。Python 慢是**动态语义的代价**，不是实现偷懒；想接近原生速度，热路径最终必须变成机器码。
2. 程序对不对，取决于执行是否符合**意图**；意图不在代码里。总得有个来源：已有测试、旧版本输出、线上流量、人的一句话，或者数学规格。
3. AI 让“写代码、改代码、试方案”极便宜，但错误率不会归零。瓶颈从“写”转到**验证、隔离、恢复、压榨硬件**。
4. 优化和验证需要的信息只来自四类地方：显式声明、静态推断、运行时观察、外部裁决。能从运行时和测试里学到的，就不该让人写。
5. 性能由热点决定，通常 5%–10% 的代码吃掉 90% 的时间；冷代码用 Python 慢一点不影响体感。

由此得到 Keel 的选择：

| 选择 | 原因 |
|---|---|
| **不造新语言** | 继续用 Python 做界面：模型最熟、生态最全、迁移成本最低 |
| **不重写 Python 解释器** | CPython 做底座；动态语义的代价在语义里，换 VM 也变不成 Rust |
| **默认零声明** | 不要求写合同、类型、例子、权限清单；信息从运行观察、已有测试、平台默认策略里拿 |
| **确定性运行时 + 外置 Agent** | 沙箱、配额、追踪、守卫、回退都在运行时里；LLM 不进热路径 |
| **证据优先，合同可选** | 用已有测试 / 线上回放 / 差分 / fuzz / 基准做 verdict；形式合同只作为高风险模块的可选插件 |

## 它是什么 / 不是什么

| 是 | 不是 |
|---|---|
| 普通 Python 的沙箱执行器 + 权限/配额层 | 新语言、新语法 |
| 基于 profile 的热点原生编译、守卫回退与缓存层 | 从零重写的 Python 解释器 |
| 自动测试 / 差分 / 基准 + verdict 报告 | 强制写 `requires` / `ensures` 的证明系统 |
| 可选的 Agent 诊断、补丁提案、PR 记录与白名单 auto 合并服务 + Skill | 让 LLM 直接改业务代码的黑盒 |
| 高风险模块可选接入形式合同/证明的插件位 | 默认要人学一套规格语言 |

## 架构

```text
普通 Python 代码（人 / Agent 照常写，不强制声明任何东西）
        │
        ▼
① 执行运行时（确定性；M1 为 Python runner，Go daemon 延后评估，D011）
   - 默认沙箱：默认无网络、工作区只读、仅运行临时目录可写
   - 默认资源配额：墙钟 / CPU / 内存；超限终止并标记
   - 观察：热点 profile、异常摘要、退出码、峰值内存
   - 记录：runs.jsonl + report.md + profile.json
        │
        │ 运行数据：哪里热、哪里没快起来、为什么
        ▼
② 自适应优化器（M2 起）
   - 热点 → 特化 / JIT / 生成原生内核（Numba/LLVM、C/Rust、以后 Triton/GPU）
   - 多版本 + 守卫；条件不满足立即退回 Python
   - 实测选最快，按「代码哈希 + 类型 + 形状 + 硬件」缓存
        │
        │ 报告：热点、回退原因、证据、建议
        ▼
③ Agent / 人（M4，可选）：只在「需要决策」时出现
   - Agent 诊断、写补丁、跑测试、开 PR
   - 默认：只报告 / 开 PR 待人审
   - 授权后：白名单内的低风险改动才自动合
```

## 快速开始（M1–M4）

```sh
python3.13 -m venv .venv
.venv/bin/pip install -e "python[optimize]"  # 核心 runner 纯标准库；optimize 额外安装 numpy
.venv/bin/keel status                   # 查看当前阶段
.venv/bin/keel plan                     # 查看规划文档位置

# 普通 Python 脚本在默认沙箱+配额下运行，写出记录和报告
# 首次运行：观察热点 → 编译/验证 C 内核 → 写缓存（状态 prepared）
.venv/bin/keel run examples/hello_hotloop.py --out .keel-out

# 再次运行：命中缓存内核（状态 applied），守卫不匹配则回退（fallback）
.venv/bin/keel run examples/hello_hotloop.py --out .keel-out

# 无限循环：墙钟 1.2s 到点被杀，exit 137，timeout: true
.venv/bin/keel run examples/infinite_loop.py --out .keel-out --wall-ms 1200

# 测试保护：记录已有测试文件哈希；之后任何改动/删除会被 evidence 拒绝
.venv/bin/keel manifest path/to/tests --out .keel-test-manifest.json

# 自动证据与验收：已有测试 + 差分 + fuzz/守卫 + 同机基准（含手动基准误差校验）
# 默认使用已缓存的内核；也可 --kernel FILE 或 --candidate FILE 评估补丁
.venv/bin/keel evidence examples/hello_hotloop.py \
  --tests path/to/tests --test-manifest .keel-test-manifest.json --out .keel-out
# 写出 .keel-out/evidence.json 与 evidence.md 并打印 markdown
# 退出码：pass=0，fail=1，用法/输入错误=2，insufficient_evidence=3

# Agent 闭环：先跑基线并给出可读诊断（无 --proposal 时只报告）
.venv/bin/keel agent examples/hello_hotloop.py --out .keel-out/agent
# 传入外部编码 Agent 写的提案 JSON，默认 --mode pr：隔离分支应用 → 证据通过才写本地 PR 记录
.venv/bin/keel agent examples/hello_hotloop.py --proposal proposal.json --out .keel-out/agent
# 只读报告：校验提案但不改文件、不建分支
.venv/bin/keel agent examples/hello_hotloop.py --mode advisory --proposal proposal.json --out .keel-out/agent
# 显式授权：仅单入口脚本 + 白名单变换 + 证据 pass 才自动合并（记录 git revert -m 1 回滚）；越界回退 PR
.venv/bin/keel agent examples/hello_hotloop.py --mode auto --proposal proposal.json --out .keel-out/agent
# 退出码：0 仅报告/PR 就绪/已合并/回退 PR；1 提案被拒绝或证据阻断；2 用法/输入错误

# 测试（标准库 unittest，无第三方依赖；优化示例需 numpy）
.venv/bin/python -m unittest discover -s tests -v
```

默认输出目录为 `~/.keel`（可用 `KEEL_HOME` 覆盖）；`--out DIR` 指定本次输出目录：
- `runs.jsonl`：每次运行追加一条 `RunRecord`（含 `sandbox.strength`、`exit`、`quota_used`、`profile`、`exception`、`optimization`、`artifacts`）；
- `report.md`：最近一次运行的人类可读摘要（含 `## Optimization`：状态、后端、加速比、守卫/回退原因）；
- `profile.json`：最近一次 cProfile 原始数据（若进程被杀得早则可能没有）。

原生内核缓存默认在 `<workspace>/.keel/cache/<key>/`（`KEEL_CACHE_DIR` 可覆盖），key 由代码哈希、函数/行号/模式、输入形状、平台和硬件指纹生成；删除缓存、改代码或换硬件指纹会自动重建。`KEEL_HW_FINGERPRINT` 可用于模拟/覆盖硬件指纹。

管理员/平台配额覆盖：`--wall-ms` / `--cpu-ms` / `--mem-mb`（默认 30000 ms / 10000 ms / 512 MB）。这是平台策略覆盖，不是开发者写在代码里的合同；非法值启动前拒绝（退出码 2）。

安全边界：沙箱强度显式记录并展示——macOS `partial`（`sandbox-exec`）；Linux `full`（`bwrap` 命令构造已实现，尚未在 Linux 实机验证）；无沙箱后端时 `none` + 警告。优化器父进程只做 AST 分析与编译，不执行用户代码、不改源文件；验证、基准与证据评估（差分/fuzz/守卫/测试）都在独立沙箱子进程内运行。

`keel evidence` 的证据规则：测试在沙箱子进程用 unittest（有 pytest 标记且已安装 pytest 时用 pytest）运行；测试保护清单中的文件被修改或删除时直接 `rejected`、不计入通过数；内核候选需通过解释路径 vs 内核的 3 组差分、12 组 fuzz + 守卫正反例、同机中位基准（默认阈值 1.2x）与独立手动基准误差 ≤15%；补丁候选需通过基线 vs 候选的差分与 fuzz（基准不适用）。任一硬失败为 `fail`，证据缺失/未完成为 `insufficient_evidence`，全部通过才 `pass`。

`keel agent` 的工作方式：外部编码 Agent 读 `diagnosis.md` / `evidence.md` 后写提案 `{"schema":"keel.m4.proposal.v1","summary":...,"transform":...,"changes":[{"path","content":完整文件}],"diagnosis":...,"evaluation":{"function","line","shapes"}}`；`keel agent` 校验提案（拒绝修改已有测试/测试清单/策略/越界/空改动）、在 `git worktree` + 新分支 `keel/agent-*` 中隔离应用并调用证据层评估（补丁候选：基线 vs 候选差分/fuzz + 测试保护），证据 `pass` 才提交并写出 `pr.json`/`pr.md`（附证据包与回滚信息）。`auto` 还需单个入口脚本改动且实际内容通过白名单校验（`local-annotation` / `loop-invariant-hoist` / `pure-specialization-marker`），才在干净工作区执行 `--no-ff` 合并并记录 `git revert -m 1 <merge>`；否则 `fallback_pr`。产物：`agent.json`、`diagnosis.md`、`evidence.json`/`evidence.md`、`pr.json`/`pr.md`、`test-manifest.json`、`audit.jsonl`。无网络/LLM 调用；编码 Agent 用法见 [skills/keel/SKILL.md](skills/keel/SKILL.md)。

## 文档

- [docs/VISION.md](docs/VISION.md) —— 第一性原理、定位与取舍
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) —— 系统架构、组件、数据对象、运行时序
- [docs/PLAN.md](docs/PLAN.md) —— 里程碑、范围、验收标准、风险
- [docs/DECISIONS.md](docs/DECISIONS.md) —— 关键决策记录（D001–D021）
- `task_plan.md` / `findings.md` / `progress.md` —— 执行工作记忆、实测发现与执行日志

## 仓库结构

```text
keel/
├── python/src/keel/     # CLI、策略、沙箱、runner、观察、优化器/内核/守卫/缓存/验证、证据与验收、Agent 诊断/PR/auto、记录与报告
├── tests/               # 标准库 unittest（102 条：单元 + 集成 + 证据流 + Agent 闭环 + fixtures）
├── examples/            # hello_hotloop.py、infinite_loop.py
├── runtime/             # Go daemon 占位（M2 评估后不抽离，见 D016）
├── skills/              # 编码 Agent 入口说明书 keel/SKILL.md（M4）
└── docs/                # 规划与决策文档
```

## 下一步

M1（安全运行与观察）、M2（自适应原生加速）、M3（自动证据与验收）与 M4（Agent 闭环）均已完成并通过 102 条测试。M4 的本地 PR/auto 合并、拒绝/回退、审计与 Skill 已端到端验证（见 `findings.md` F014）；共享机器高负载下的计时验收漂移已用交错采样与配对差中位数修正（D021/F015）。发布信息：GitHub `Glittering/keel`、PyPI `keel-rt`（`keel-runtime-py` 止于 0.4.0）、MIT（D022/F016/D023）。后续可选：Linux bwrap 与 pytest 实机验证、接入托管 PR 服务。

## License

[MIT](LICENSE) © 2026 Glittering.

## 发布

- GitHub: <https://github.com/Glittering/keel>（tag `v0.4.0` 起）
- PyPI 发行名：`keel-rt`（导入名与 CLI 仍为 `keel`；`keel`、`keel-runtime`、`keelpy`、`keelrun` 已被无关项目占用，故 v0.5.0 起由 `keel-runtime-py` 改名）
  - `pip install keel-rt`
  - `pip install "keel-rt[optimize]"`（额外装 numpy，用于优化/加速示例）
  - 旧发行名 `keel-runtime-py` 只发布到 0.4.0，之后的版本请使用 `keel-rt`
