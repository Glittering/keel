# Keel（龙骨）

> **Core-1：用 Python 语法子集写核心热路径，交给 Keel 编译成本机机器码；AI 生成优先只写 Core-1。**

Core-1 主入口（推荐）：

```sh
keel core check hot.py                  # 语法/类型/别名/效应/IR 静态门禁
keel core build hot.py --out .keel-out  # 原生 C 编译 + 缓存 + 报告（execution_backend=core1-native）
keel core run   hot.py --out .keel-out  # 直接运行本机机器码；非 Core-1 文件报诊断，不静默回退
keel core migrate old.py --function sum_list  # 旧 Python 纯函数 -> Core-1 候选（可选）
```

> **普通 Python（可选兼容）：安全运行、把热点自动编译成 C 内核、没加速的地方告诉你原因和改法。**

写的时候是普通 Python；`keel build` 摸底并预编译，`keel run` 直接跑（自动命中内核）；不符合条件的自动退回纯 Python，结果永远一致。

**定位与边界（M12）**：Core-1 是主路径（显式受限核心语言、原生机器码、三方差分与门禁）；它适合中小型纯计算热核与 AI 生成核心热代码，不承诺任意 Python 包自动翻译。完整推演见 [docs/PROJECT_POSITIONING.md](docs/PROJECT_POSITIONING.md)（适合做什么 / 怎么用 / 未来前景 / 明确优势）。

**状态（2026-12-27）：M13 Host + Core-1 双层应用架构完成（v0.20.0）** —— 新增 `keel project build/test/run` 统一项目管理、`keel service start/status/logs/stop` 服务生命周期与能力权限（网络/工作区/长驻）、爬虫/Web API/混合计算三个真实示例与总验收、Host/混合应用基准报告（`bench/m13_apps/run_app_bench.py`）和 AI 项目工作流/评测 harness（`bench/m13_ai/run_ai_eval.py`）。真实进程/外部 HTTP 验收通过：爬虫抓取 3 页写入校验结果、Web API 持续运行 1.2s+ 多次真实请求并优雅停止、混合 Web 应用自动端口 `POST /analyze` 的 Core-1 与 Python 结果/参考值一致；性能报告 A 类既有门槛全部首次通过，B 类五项 0 错误，C 类 size=200000 compute 2.26x 且 `max_abs_diff=0.0`（完整数据/限制见 [docs/M13_PHASE6_RESULT.md](docs/M13_PHASE6_RESULT.md) 与 [docs/RELEASE_v0.20.0.md](docs/RELEASE_v0.20.0.md)）。**边界**：macOS 隔离仍为 `sandbox-exec` partial；Linux `bwrap` 隔离已在 Ubuntu 24.04 实机（VM 全量 + GitHub Actions 六矩阵 run `52135013132` 全绿）验证（Ubuntu 24.04 需 `kernel.apparmor_restrict_unprivileged_userns=0`）；PyPI `keel-rt 0.20.0` 已发布（<https://pypi.org/project/keel-rt/0.20.0/>）；AI 评测 fixture 不代表真实 AI 成功率，真实 AI Agent 未测；共享主机计时存在噪声，基准改用 CPU 时间与更多重复次数，门槛/基线未降低。

**状态（2026-12-26）：M9 Core-1 有限核心语言与原生编译完成（v0.19.0）** —— 新增 Core-1 v0（标量/数组/固定字段 record/enum/Result[T, E]/Option[T]/受限 match/循环/基础 print_* 与 input_* 边界），通过 `keel core check` 的文件由 `core1-native` 后端直接生成 C 固定布局与标签联合并编译为本机机器码，不再走 Python 热点追踪；`keel core migrate` 提供旧 Python 纯热函数的确定性迁移原型（默认不改源文件，`--apply` 需 git 干净+提案校验+备份/差异+原子写回）；Agent Core-1 门禁要求只输出 Core-1 且必须通过 `keel core check`；optimize 提示词/报告附带 Core-1 迁移引导；新增 26 条合法 + 47 条非法语料与 7 项 Core-1 基准门禁（含 S4 五基准 + record/enum 结构化基准）。**与普通 Python 的分界**：普通 Python 继续走沙箱 + 热点字节码/AOT 加速，Core-1 只覆盖有限核心语言，适合显式类型的热点纯计算与稳定数据布局，不追求任意 Python 包自动翻译。

**状态（2026-12-26）：M8 跨平台可靠性与端到端性能层完成（v0.18.0）** —— Linux/GCC/OpenMP 编译兼容与 macOS/Ubuntu × Python 3.12/3.13/3.14 CI 矩阵已修通；真实负载扩到 8 个（新增 `call_chain` 跨函数调用链、`group_filter` 过滤/分组聚合、`io_batch` 批量文本 I/O），8/8 编译（100%），热几何约 3.0x、`mixed_io` 1.89x、`group_filter` 7.4x、`io_batch` 2.45x；`keel run` 自动发现 `.keel-aot`/`keel.aot` 预编译内核（`--no-aot` 可关）；`keel optimize` 自动读 `KEEL_AGENT_CMD`/`.keel/optimize.json`（显式 `--agent-cmd` 优先），无 Agent 给单行“下一步”中文指引，不可编译热点（如生成器表达式）的提示词带中文原因/类别/改前改后并支持源码改写走证据管线。主命令仍是三条：`keel run`（沙箱 + 配额运行，能加速的自动用 C 内核，缓存命中时跳过 cProfile，终端 4 行摘要）、`keel build`（热点分析 + 预编译 + 人话报告：`已加速` / `没加速（原因 + 改前改后代码 + 预计收益）`）与 `keel optimize`（多轮 AI 优化闭环：打包上下文给外部 Agent，逐轮验收候选，仅采用实测最快的内核并保留回滚命令）。除 M5 的 numpy 数值模式外，**普通 Python 的 list 循环（如 `for x in xs: total += x * x`）现在也会在 `keel build`/首次 `keel run` 时被字节码追踪、特化成原生 C 内核并缓存**，热启动直接命中缓存；M6-P1 已补齐 while/break/continue/if-else/min-max/索引循环/`range(len)`/`enumerate`/多返回/元组返回/嵌套循环等控制流（兼容 Python 3.13 与 3.14 字节码），并在生成 C 前执行 IR 优化 pass（常量折叠、复写传播、强度削减、LICM、可证明边界检查外提、DCE），优化内核实测无回退；**S7 容器特化**把 `list[dict]` 字段求和 / `list[tuple]` 解包自动编译成列式影子 SoA（实测业务函数 9.5x–34.1x，容器变更安全重打包）；**S8 向量化与并行**对大输入归约生成对齐/`restrict`/4-lane 向量化 C 并支持多核分片（相对 `clang -O3 -ffp-contract=off` 单线程 C 基准几何平均单线程 ~1.09x、多核 ~2.8x，`KEEL_PARALLEL=0` 可关并行，可用 `KEEL_PARALLEL_SHARDS` 调分片）；类型/元素/溢出不符时守卫自动回退纯 Python 并把原因写进报告。**S9 AI 字节码优化闭环**已完成：`keel build <script> --fix` 在字节码热点上把 trace + IR + `arg_spec` + 基准数据打包成提示词；无 `--agent-cmd` 时只写 `agent/prompt.md`（工作区零改动），加 `--agent-cmd "<命令>"` 则回收 `keel.m6.ai.v1` 候选包（IR pass 配置 / 新 C 内核 / 源码改写），经静态白名单 + 测试保护 + 沙箱差分/fuzz/基准证据门禁后采纳，多候选按实测加速比自动选最快，其余写 `not_selected` 原因；非白名单/不安全候选写 `candidate_rejected` 原因；内核候选只写缓存不改工作区（`ai_candidate`/`ai_context` + 审计事件），源码候选仍走 M4 证据与 PR/白名单合并。**S10 性能回归门禁与度量**（`keel bench`）已落地：5 类样例（纯数值 / `list[dict]` 业务 / 字符串 / 嵌套循环 / I/O 混合）+ 单线程 `clang -O3` C 参考，输出可复现 JSON 报告（几何平均加速比、编译覆盖率、回退率、冷/热启动、缓存命中），`--check bench/baseline.json` 与 `bench/run_ci.sh` 在加速回退、覆盖率下降、回退率升高、验证不一致或缓存失效时返回失败。完整计划与实现记录见 [docs/PLAN_M6.md](docs/PLAN_M6.md)；下一阶段规划见 [docs/PLAN_M7.md](docs/PLAN_M7.md)（M7 端到端可用性与性能补齐；S1–S8 已全部完成）。对 M5 数值热点（numpy），`--fix` 仍生成原 M5 提示词并让 Agent 提案走「校验 → 隔离分支 → 证据 → PR/白名单合并」闭环（`--auto` 仅对白名单低风险改动自动合并并记录回滚；Keel 自身不联网、不内置模型）。可自动编译的写法覆盖索引循环、多累加器、`abs/max/条件表达式`、min/max 归约、int64 整数归约；M1–M4 的流水线能力保留在 `keel internal manifest|evidence|agent`（旧顶层命令兼容）。M5 计划见 [docs/PLAN_M5.md](docs/PLAN_M5.md)。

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

## 快速开始（v0.20.0；v0.19.0 / v0.18.0 用法继续兼容）

```sh
python3.13 -m venv .venv
.venv/bin/pip install -e "python[optimize]"   # 或 pip install "keel-rt[optimize]"（numpy 用于优化/加速示例）

# 0) 平台自诊断：输出可机器读 JSON（Python/平台/编译器/缓存/沙箱/AOT/字节码 schema）
#    全部关键项通过退出 0；缺编译器/缓存不可写等关键项失败退出 1，并给中文修复建议
.venv/bin/keel doctor
.venv/bin/keel doctor --aot .keel-aot      # 也可用 KEEL_AOT_DIR 检查 AOT 目录状态

# 1) 体检 + 预编译：分析热点 → 生成/验证 C 内核 → 写缓存 → 出报告
.venv/bin/keel build examples/hello_hotloop.py --out .keel-out
cat .keel-out/report.md     # 固定两栏：## 已加速 / ## 没加速（原因、改前改后代码、预计收益）

# 2) 平时就这么跑：沙箱 + 配额，能加速的自动加速，终端 4 行摘要
.venv/bin/keel run examples/hello_hotloop.py --out .keel-out
# 需要细节（热点表、沙箱、配额、原始原因）时加 --verbose

# 3) 超时配额：墙钟 1.2s 到点被杀，exit 137，status timeout
.venv/bin/keel run examples/infinite_loop.py --out .keel-out --wall-ms 1200

# 4) 让 AI 接手没加速的热点（可选）：先生成提示词；接入任意编码 Agent 后自动校验 + 出 PR
.venv/bin/keel build examples/optimize_me.py --out .keel-out --fix
.venv/bin/keel build examples/optimize_me.py --out .keel-out --fix --agent-cmd "<你的编码 Agent 命令>"
#    外部命令从环境变量读取：KEEL_FIX_PROMPT（提示词）/ KEEL_FIX_OUT（提案 JSON 写入路径）/ KEEL_FIX_REPORT / KEEL_FIX_SKILL
#    加 --auto 只对白名单低风险改动（local-annotation / loop-invariant-hoist / pure-specialization-marker）自动合并并给回滚命令
#    没给 --agent-cmd 时只写 .keel-out/agent/prompt.md，不改工作区任何文件

# 5) 一条命令让 AI 多轮优化（离线；不内置模型，接入你自己的编码 Agent）
.venv/bin/keel optimize examples/hello_hotloop.py --out .keel-out
#    没有 --agent-cmd 时依次读环境变量 KEEL_AGENT_CMD，再读项目配置 .keel/optimize.json 的 agent_cmd（字符串或数组）
#    都未配置时只写 .keel-out/optimize/prompt.md 与 plan.json，工作区零改动、不写缓存，并输出单行“下一步”指引
#    配置一次即可长期复用：
#      export KEEL_AGENT_CMD='<你的编码 Agent 命令>'
#      或写 .keel/optimize.json：{"agent_cmd": ["<命令>", "<参数1>", "<参数2>"]}
.venv/bin/keel optimize examples/hello_hotloop.py --out .keel-out --rounds 2 --agent-cmd "<你的编码 Agent 命令>"
#    显式 --agent-cmd 优先级最高，其次 KEEL_AGENT_CMD，最后 .keel/optimize.json 的 agent_cmd
#    外部 Agent 从 KEEL_OPTIMIZE_CONTEXT / KEEL_OPTIMIZE_ROUND / KEEL_OPTIMIZE_OUT 读取任务并返回 keel.m6.ai.v1 候选包
#    Keel 逐轮跑白名单 + 测试保护 + 差分/fuzz + 基准，逐轮择优；只把最终最佳安装进缓存，报告 .keel-out/optimize.json / optimize.md 含回滚命令
#    加 --json 只输出机器可读的 optimize.json 摘要（适合脚本/CI 调用）；报告含 agent_config / next_step
#    不可编译热点（如生成器表达式）的提示词会带中文类别、原因和改前/改后示例，Agent 可返回 source 改写走证据管线

# 6) 性能回归门禁（CI / 优化前后对比）：跑 5 类样例并对照基线，失败退出码 1
bench/run_ci.sh
.venv/bin/keel bench --only numeric_sum,strings --out /tmp/keel-bench.json
.venv/bin/keel bench --check bench/baseline.json --out /tmp/keel-bench.json
.venv/bin/keel bench --workloads --out /tmp/keel-e2e.json   # 端到端真实负载（整进程墙钟）与门禁
KEEL_WORKLOADS_CI=1 bench/run_ci.sh                        # 同时跑内核套件与真实负载门禁

# 6b) 启动剖析与 AOT 预编译（无编译器环境也能复用已编译内核）
.venv/bin/keel run examples/hello_hotloop.py --out .keel-out --profile-startup
#    输出/写 .keel-out/startup_profile.json：python_boot/import/sandbox/profile_or_cache/compile/script/total
.venv/bin/keel build examples/hello_hotloop.py --out .keel-out --aot .keel-aot
.venv/bin/keel run examples/hello_hotloop.py --out .keel-out                   # 自动发现 .keel-aot/ 或 keel.aot/
#    也可以继续显式传 --aot DIR 或 KEEL_AOT_DIR=DIR（显式路径优先级高于自动发现）
#    --no-aot 可禁用自动发现（但仍尊重显式 --aot / KEEL_AOT_DIR）
#    AOT 清单/内核被篡改、缺失、脚本变更、硬件/平台不匹配时自动拒绝并安全回退，不执行未校验产物

# 7) AI / 验收流水线（普通人一般不用；旧写法 keel evidence/manifest/agent 仍兼容）
.venv/bin/keel internal manifest tests --out .keel-test-manifest.json
.venv/bin/keel internal evidence examples/hello_hotloop.py --tests tests --out .keel-out
.venv/bin/keel internal agent examples/hello_hotloop.py --out .keel-out/agent
```

# 8) M13 Host + Core-1 项目与服务（真实示例在 examples/m13_*）
.venv/bin/keel project build examples/m13_mixed_analytics
.venv/bin/keel project test examples/m13_mixed_analytics
.venv/bin/keel project run examples/m13_crawler --network allow --network-target 127.0.0.1 --workspace rw -- --url http://127.0.0.1:8000/ --follow --out out/pages.json
.venv/bin/keel service start examples/m13_web_api --name api --port 0 --network allow --network-target 127.0.0.1 --health-url "http://127.0.0.1:{port}/health" --json
.venv/bin/keel service logs examples/m13_web_api --name api --tail 50
.venv/bin/keel service stop examples/m13_web_api --name api --json

### 当前能自动加速的写法

一个函数满足以下形式即可被自动编译成 C 内核（运行前会差分/基准验证：实测 ≥1.2x 才启用并缓存）：

```python
def dot(a, b):              # 1~2 个位置参数；不带装饰器 / 默认值 / *args
    total = 0.0             # 浮点累加器（初值写 0 会被提示改成 0.0）
    for x, y in zip(a, b):  # 或 for x in a，或索引循环 for i in range(len(a))
        total += x * y      # 支持 + - *、abs(x)、max(x, 0.0)、x if x > 0 else 0.0
    return total            # 多累加器用元组返回：return s, sq

def peak(a):                # min/max 归约同样可以编译
    m = -1.0
    for x in a:             # 或 m = max(m, x) / m = min(m, x)
        if x > m:
            m = x
    return m

def isum(a, b):             # 整数累加器（输入必须是 int64 数组）
    total = 0
    for x, y in zip(a, b):
        total += x * y
    return total
```

- 输入必须是 **numpy 连续（C-contiguous）一维数组**：浮点内核要 `float64`，整数内核要 `int64`；条件不满足时自动退回纯 Python（`fallback`），结果始终与 Python 一致；
- 索引循环的两种写法都行：`for i in range(len(a))` 或 `n = len(a)` 后 `for i in range(n)`；要求所有输入数组等长；
- 整数内核溢出处（C `int64` 加法）会中止内核并自动退回 Python，不会给出错误的数；
- 首次 `keel run` / `keel build` 编译 + 验证 + 写缓存；再次运行命中缓存（`applied`），且 `keel run` 跳过 cProfile 热启动更快（实测 ~0.72s → ~0.13s）；
- 不符合的写法不会静默跳过：报告「没加速」写明函数、位置、白话原因，并尽量给出改前/改后代码，同时给出“下一步”（手动按示例改或接入 Agent 自动改写）；示例见 `examples/optimize_me.py`（1 个可编 + 2 个差一点/需向量化）。
- 字节码后端（普通 list/tuple/dict 数据，不要求 numpy）还支持 `for x in xs`、`for i in range(len(xs))`、`for i, x in enumerate(xs)`、`for x, y in zip(xs, ys)`、`list[tuple]` 解包/字段循环，以及 `for v in [x * x for x in xs if x > 0]: ...` 这类可直接融合的单层列表推导；生成器表达式、循环里的任意函数调用或属性访问不会被静默降级，会在「没加速」里给出明确的内部原因与中文改写建议。

默认输出目录为 `~/.keel`（可用 `KEEL_HOME` 覆盖）；`--out DIR` 指定本次输出目录：
- `runs.jsonl`：每次运行追加一条 `RunRecord`（含 `sandbox.strength`、`exit`、`quota_used`、`profile`、`exception`、`optimization`、`advice`、`artifacts`）；
- `report.md`：最近一次运行的人话报告（`## 已加速` / `## 没加速` + 原有 `## Hotspots` / `## Optimization` 细节）；
- `profile.json`：最近一次 cProfile 原始数据（若进程被杀得早则可能没有）。

原生内核缓存默认在 `<workspace>/.keel/cache/<key>/`（`KEEL_CACHE_DIR` 可覆盖），key 由代码哈希、函数/行号/模式、输入形状、平台和硬件指纹生成；删除缓存、改代码或换硬件指纹会自动重建。`KEEL_HW_FINGERPRINT` 可用于模拟/覆盖硬件指纹。

管理员/平台配额覆盖：`--wall-ms` / `--cpu-ms` / `--mem-mb`（默认 30000 ms / 10000 ms / 512 MB）。这是平台策略覆盖，不是开发者写在代码里的合同；非法值启动前拒绝（退出码 2）。

安全边界：沙箱强度显式记录并展示——macOS `partial`（`sandbox-exec`）；Linux `full`（`bwrap` 真实隔离，已在 Ubuntu 24.04 VM 与 GitHub Actions 实机验证；Ubuntu 24.04 需 `kernel.apparmor_restrict_unprivileged_userns=0`）；无沙箱后端时 `none` + 警告。优化器父进程只做 AST 分析与编译，不执行用户代码、不改源文件；验证、基准与证据评估（差分/fuzz/守卫/测试）都在独立沙箱子进程内运行。

`keel internal evidence`（旧写法 `keel evidence` 兼容）的证据规则：测试在沙箱子进程用 unittest（有 pytest 标记且已安装 pytest 时用 pytest）运行；测试保护清单中的文件被修改或删除时直接 `rejected`、不计入通过数；内核候选需通过解释路径 vs 内核的 3 组差分、12 组 fuzz + 守卫正反例、同机中位基准（默认阈值 1.2x）与独立手动基准误差 ≤15%；补丁候选需通过基线 vs 候选的差分与 fuzz（基准不适用）。任一硬失败为 `fail`，证据缺失/未完成为 `insufficient_evidence`，全部通过才 `pass`。

`keel internal agent`（旧写法 `keel agent` 兼容）的工作方式：外部编码 Agent 读 `diagnosis.md` / `evidence.md` 后写提案 `{"schema":"keel.m4.proposal.v1","summary":...,"transform":...,"changes":[{"path","content":完整文件}],"diagnosis":...,"evaluation":{"function","line","shapes"}}`；`keel agent` 校验提案（拒绝修改已有测试/测试清单/策略/越界/空改动）、在 `git worktree` + 新分支 `keel/agent-*` 中隔离应用并调用证据层评估（补丁候选：基线 vs 候选差分/fuzz + 测试保护），证据 `pass` 才提交并写出 `pr.json`/`pr.md`（附证据包与回滚信息）。`auto` 还需单个入口脚本改动且实际内容通过白名单校验（`local-annotation` / `loop-invariant-hoist` / `pure-specialization-marker`），才在干净工作区执行 `--no-ff` 合并并记录 `git revert -m 1 <merge>`；否则 `fallback_pr`。产物：`agent.json`、`diagnosis.md`、`evidence.json`/`evidence.md`、`pr.json`/`pr.md`、`test-manifest.json`、`audit.jsonl`。无网络/LLM 调用；编码 Agent 用法见 [skills/keel/SKILL.md](skills/keel/SKILL.md)。

## Core-1：有限核心语言与原生机器码（v0.19.0）

Core-1 是 Keel 的显式类型有限核心语言（仍是 Python 语法子集），定位是让 AI/人只写基本语法，由编译器直接产出本机机器码：

```sh
keel core check example.py                          # 语法+类型+别名+效应+IR 可编译门禁（失败退出 1）
keel core migrate hot.py --function sum_list --json # 旧 Python 纯函数 -> Core-1 候选（默认不改源文件）
keel core migrate hot.py --function sum_list --out .keel-core1
keel core build .keel-core1/hot.sum_list.core1.py --out .keel-out  # 记录 execution_backend=core1-native
keel core run   .keel-core1/hot.sum_list.core1.py
```

- 支持：`int/float/bool`、`list[int]`/`list[float]`/`list[bool]`、固定字段 record、标签联合 enum、`Result[T, E]`、`Option[T]`、受限 `match` 穷尽分支、`if/while/for i in range(...)`、纯函数/递归、`main` 中 `print_int/print_float/print_bool` 与 `input_int/input_float`。
- 不支持（明确中文诊断）：import、动态 dict/set、字符串、闭包/装饰器/默认参数、异常、生成器、任意属性/方法调用、切片、元组解包等；Core-1 与普通 Python 明确分界：普通 Python 继续由沙箱 runner 与热点字节码/AOT 加速，Core-1 负责有限语法的高确定性原生编译，不承诺任意 Python 包自动等价翻译。
- 迁移原型：`keel core migrate FILE --function NAME` 支持标量循环、数组循环、条件聚合、纯递归、record 构造/字段聚合；不支持的写法逐条给出中文原因与改法，不伪造成功；`--apply` 仅在 git 干净且有 HEAD 时写回，保留提案校验、备份与统一 diff。
- Agent 工作流：`keel.corelang.agent_gate.render_prompt(...)` 给出只输出 Core-1 的提示词，`validate_agent_output` 不写工作区地校验候选；Agent 候选不得绕过 `keel core check` 进入编译/合并。
- 实测与门禁：`bench/core/corpus` 26 合法/47 非法语料与 `keel core check` 一致；`bench/core/run_core_bench.py` 跑 5 项 S4 基准 + record/enum 结构化基准，输出 `keel.m9.corebench.v1` JSON（C/Python 几何、编译耗时、缓存命中/热启动），在输出不一致、阈值不足或相对上次回退时非 0 退出；CI 六矩阵增加语料检查、真实 C 编译器冒烟与 Core-1 基准门禁。

## M13 Host + Core-1 项目工作流与真实任务（v0.20.0）

M13 提供双层项目结构：Host（Python 应用层）+ Core-1（有限核心语言原生计算内核）+ Keel 平台（项目构建/测试/运行、能力权限、Service Runtime）。推荐给编码 Agent 的工作流文档见 [docs/AI_PROJECT_WORKFLOW.md](docs/AI_PROJECT_WORKFLOW.md)，可直接复制的纯 Host 模板见 `templates/m13_host_app`，提示词与错误修复模板见 `templates/m13_ai_project/`：

```sh
keel project build DIR        # 构建项目（纯 Host 或混合内核）
keel project test DIR         # 在受控沙箱内运行项目测试
keel project run DIR -- ARGS  # 运行完整 Host 应用/混合应用
keel core check kernels/x.core  # Core-1 语法/语义/IR 类型校验门禁
keel service start DIR --name api --network allow --health-url "http://127.0.0.1:{port}/health" --json
```

工作流：需求 → 完整 Host 应用 → 测试/验证 → profiling 识别热点 → 仅对适合的纯计算热点写 Core-1 → 接口/类型校验 → 构建 → 完整测试 → 真实性能对比 → 决定保留或回退；不为了使用 Core-1 强行重构全部逻辑或牺牲正确性。

真实任务与验收证据（v0.20.0，`tests/test_m13_acceptance.py`）：
- **爬虫**：独立子进程 `keel project run` 对真实本地 HTTP 服务抓取 3 页并写出 `out/*.json`，外部服务端确认收到 `/`、`/page2`、`/page3` 请求，0 错误；
- **长驻 Web API**：`keel service start` 真实托管 `examples/m13_web_api`，外部 HTTP 客户端写入并读取条目，持续 1.2s 以上健康检查通过、PID 稳定，`keel service stop` 后进程退出且端口关闭；
- **Host+Core-1 混合 Web 应用**：`keel project build` + `keel service start` 自动分配端口，真实 `POST /analyze` 的 Core-1 与 Python 输出都和独立参考计算一致，非法输入返回 `validation_error`，停止后无残留进程；
- **性能与限制**：`bench/m13_apps/run_app_bench.py --profile full` 详细数据见 [docs/M13_PHASE6_RESULT.md](docs/M13_PHASE6_RESULT.md)，发布与安装矩阵见 [docs/RELEASE_v0.20.0.md](docs/RELEASE_v0.20.0.md)。

macOS 隔离受 `sandbox-exec` 平台限制（非完整文件系统白名单）；Linux `bwrap` 已在 Ubuntu 24.04 VM 与 GitHub Actions 实机验证；P5.2 已提供 `bench/m13_ai/run_ai_eval.py` 评测 harness（支持外部 `--agent-cmd` 与 CI 确定性 fixture Agent），真实 AI Agent 尚未接入/未测，fixture 通过率不代表真实 AI 成功率。

## 支持矩阵与已知限制（v0.20.0）

**v0.20.0 更新重点**：M13 Host + Core-1 双层项目与 Service Runtime 落地；`keel project build/test/run`、能力权限（默认无网络/工作区只读/显式授权）、三个真实示例与真实进程验收、Host/混合应用基准报告、AI 项目工作流与 fixture 评测 harness；Linux `bwrap` 沙箱修复并在 Ubuntu 实机与 CI 六矩阵验证；版本号统一 `0.20.0`。详细限制与实机证据见 [docs/RELEASE_v0.20.0.md](docs/RELEASE_v0.20.0.md)。

**v0.18.0 更新重点**：跨函数纯 leaf helper 内联与运行时指纹守卫（`call_chain`）；`list[dict]`/`list[tuple]`/`zip` 条件过滤与聚合、`io_batch` ASCII 文本行批处理（`group_filter`/`io_batch`）；自动 AOT 发现（`.keel-aot`/`keel.aot`，无需手传 `--aot`，无编译器也可复用已验证内核）；`keel optimize` 一键配置（`KEEL_AGENT_CMD` 或 `.keel/optimize.json` 的 `agent_cmd` 字符串/数组）与不可编译热点中文改写建议；`keel doctor` 冒烟纳入 CI。

**支持矩阵**

| 平台 | Python 版本 | 沙箱 | 验证状态 |
|---|---|---|---|
| macOS（arm64 / x86_64） | 3.12 / 3.13 / 3.14 | `sandbox-exec`（partial） | 开发机完整验证 + GitHub Actions CI 六矩阵 |
| Linux（Ubuntu x86_64/arm64） | 3.12 / 3.13 / 3.14 | `bwrap`（full，真实沙箱）或 `none` 降级并警告 | Ubuntu 24.04 VM 全量回归 + GitHub Actions CI 六矩阵（见 `.github/workflows/ci.yml` 与 `docs/RELEASE_v0.20.0.md`）；Ubuntu 24.04 需 `kernel.apparmor_restrict_unprivileged_userns=0` |
| Windows | — | — | 暂不支持（Linux/Windows 路径未承诺） |

**已知限制**

- M13 的 macOS 隔离为 `sandbox-exec` partial（不是完整文件系统白名单）；Linux `bwrap` 隔离已在 Ubuntu 24.04 VM 与 GitHub Actions CI（含 seccomp 拒绝 bind）实机验证；能力权限对平台无法内核级精确限制的项采用运行时准入并如实记录，不宣称等价隔离。
- M13 长驻服务与混合应用的验收是单机本地回环真实进程测试（爬虫 3 页、Web API 1.2s+、混合 3 次请求），不等同生产级压力/长期稳定性承诺；共享主机上 A 类基准计时可能波动，验收报告保留 attempts 并仅按同基线/同门槛重试，不降低门槛。
- M13 AI 评测 harness 的 8 场景 fixture 通过率是 CI 确定性夹具，不是真实 AI 成功率；真实 AI Agent 尚未接入/未测。
- 只加速被追踪到的热点函数（生成受限 C 内核），不做整脚本静态二进制打包；不能编译的写法在报告中给出中文原因、改前/改后代码和建议；动态字典分组（`dict[key] += ...`）保持 Python 执行并给中文改写建议，不错误编译。
- `keel optimize` 与 `build --fix` 不内置模型、不联网，需要你接入外部编码 Agent；采集/验收/择优/回滚由 Keel 完成。Agent 命令优先级：显式 `--agent-cmd` > `KEEL_AGENT_CMD` > `.keel/optimize.json` 的 `agent_cmd`；未配置时只出提示词与单行“下一步”指引，零缓存/零工作区改动。
- AOT 目录与脚本 `code_hash`、硬件指纹、平台绑定；脚本或机器变化后需重新运行 `keel build <script> --aot DIR`。AOT 仅预编译已验证内核，不包含整脚本。`keel run` 会自动发现脚本目录或工作区根下的 `.keel-aot/manifest.json` / `keel.aot/manifest.json`；`--no-aot` 关闭自动发现，显式 `--aot` / `KEEL_AOT_DIR` 仍优先；篡改/缺失/不匹配会拒绝并安全回退。
- 启动剖析的 `total` 是 runner 子进程墙钟（与 `keel bench` 的 `hot_wall_ms` 同口径），不含父 CLI 进程启动时间。
- 共享机高负载下计时类测试可能有噪声（如向量/嵌套/optimize 基准）；验收采用多轮配对中位数与复跑取证，不通过放宽阈值掩盖。
- Linux `bwrap` 沙箱与 CI 六矩阵实际结果记录在 `docs/RELEASE_v0.20.0.md`（Ubuntu 24.04 需允许非特权 user namespace）。

## 文档

- [docs/PROJECT_POSITIONING.md](docs/PROJECT_POSITIONING.md) —— 项目定位、适合做什么 / 怎么用 / 未来前景 / 明确优势（M12 作品集文档）
- [docs/PROJECT_OVERVIEW.md](docs/PROJECT_OVERVIEW.md) —— 项目全景、开发节奏、测试水准、下一阶段建议与交接手册（建议先读）
- [docs/VISION.md](docs/VISION.md) —— 第一性原理、定位与取舍
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) —— 系统架构、组件、数据对象、运行时序
- [docs/PLAN.md](docs/PLAN.md) —— 里程碑、范围、验收标准、风险
- [docs/PLAN_M5.md](docs/PLAN_M5.md) —— M5 三阶段计划（体验收口 / 真加速 / AI 闭环产品化）
- [docs/CORE1_SPEC.md](docs/CORE1_SPEC.md) —— Core-1 语法/语义/IR/运行时规范
- [docs/DECISIONS.md](docs/DECISIONS.md) —— 关键决策记录（D001–D065）
- [docs/PLAN_M8.md](docs/PLAN_M8.md) —— M8 计划与总目标证据表
- [docs/PLAN_M9.md](docs/PLAN_M9.md) —— M9 Core-1 有限核心语言与原生编译纵向计划
- [docs/PLAN_M13_HOST_CORE.md](docs/PLAN_M13_HOST_CORE.md) —— M13 Host + Core-1 双层应用架构总计划
- [docs/M13_PHASE6_RESULT.md](docs/M13_PHASE6_RESULT.md) —— M13 性能报告与三大真实任务验收记录
- [docs/RELEASE_v0.20.0.md](docs/RELEASE_v0.20.0.md) —— v0.20.0 发布与安装矩阵记录
- [docs/RELEASE_v0.19.0.md](docs/RELEASE_v0.19.0.md) —— v0.19.0 发布与实机验证记录
- [docs/RELEASE_v0.18.0.md](docs/RELEASE_v0.18.0.md) —— v0.18.0 发布与实机验证记录
- `task_plan.md` / `findings.md` / `progress.md` —— 执行工作记忆、实测发现与执行日志

## 仓库结构

```text
keel/
├── python/src/keel/     # CLI、策略、沙箱、runner、观察、优化器/内核/守卫/缓存/验证、建议引擎(advice)、证据与验收、Agent 诊断/PR/auto、记录与报告
├── tests/               # 标准库 unittest（219 条：单元 + 集成 + 证据流 + Agent 闭环 + M5 build/CLI/patterns + M6 字节码 JIT/优化/布局/向量化并行 + fixtures）
├── examples/            # hello_hotloop.py、infinite_loop.py
├── runtime/             # Go daemon 占位（M2 评估后不抽离，见 D016）
├── skills/              # 编码 Agent 入口说明书 keel/SKILL.md（M4）
└── docs/                # 规划与决策文档
```

## 下一步

M0–M4 已完成；M5 三阶段全部完成（v0.6.0–v0.8.0）；**M13 Host + Core-1 双层应用架构全部完成（v0.20.0，P0–P6.2）**：项目构建/测试/运行、Service Runtime、能力权限、真实任务验收、性能/AI 评测与发布收尾（详见 [docs/PLAN_M13_HOST_CORE.md](docs/PLAN_M13_HOST_CORE.md)）。M6 全部完成（v0.9.0–v0.12.0：字节码特化/控制流/IR pass/容器布局/向量并行/AI 闭环与 bench 门禁）；M7 全部完成（v0.15.0，S1–S8）：端到端度量、业务行投影列、嵌套循环、字符串/文本循环、`keel optimize` 多轮闭环、启动剖析/AOT、`keel doctor` 与 CI 矩阵；**M9 Core-1 v0 全部完成（v0.19.0，S1–S8）**：有限核心语言、本机 C 后端、Agent 门禁、旧 Python 热函数迁移原型、语料/基准/CI 六矩阵与发布收尾（详见 [docs/PLAN_M9.md](docs/PLAN_M9.md)）；**M8 全部完成（v0.18.0，S1–S8）**：Linux/GCC 编译兼容与可移植 CI 矩阵、8 个真实负载（跨函数内联/过滤聚合/批量 I/O）、自动 AOT 发现与启动瘦身、`keel optimize` 一键配置与不可编译热点改写闭环、文档/基线与发布收尾（D045–D054/F037–F046，详见 [docs/PLAN_M8.md](docs/PLAN_M8.md)）。后续想法记入 backlog，不改变“AI 继续写 Python、keel 负责把它编译加速到接近/超越 C 并给出证据与改写建议”的主线。发布信息：GitHub `Glittering/keel`、PyPI `keel-rt`（`keel-runtime-py` 止于 0.4.0）、MIT（D022/F016/D023）。

## 普通 Python 项目的权限档位与长驻模式（M10-S1）

默认仍然是安全档：禁网、工作区只读、30s 墙钟 / 10s CPU / 512MB 内存。联网爬虫、需要写文件的工具、常驻 Web 服务需要**显式**开启对应权限，Keel 会把权限如实写进运行记录和报告：

```bash
# 联网爬虫：显式允许网络 + 写入当前工作区
keel run crawler.py --network allow --workspace rw

# 长驻 Web 服务：取消墙钟/CPU 配额（内存配额仍生效）
keel run server.py --network allow --workspace rw --long-running

# 预编译/分析同样支持这些权限参数
keel build server.py --network allow --workspace rw --long-running
```

- `--network deny|allow`（默认 `deny`）
- `--workspace ro|rw`（默认 `ro`；`rw` 允许写当前工作区）
- `--long-running`：服务模式，`wall_ms`/`cpu_ms` 不限（记录中写 `0`）；仍可叠加 `--mem-mb`；显式 `--wall-ms 0` 仍是非法的。
- 终端摘要、`report.md` 与 `runs.jsonl` 会显示 `network=allow / workspace=rw / 长驻模式`，默认权限行为不变。

## 真实开源项目优化实测（M10-S2）

固定 `TheAlgorithms/Python` commit `9059f70e80e3be3c987b9e7c20d63f5053b0d440` 的上游函数 `maths/next_prime_number.py::is_prime`（函数源码不改，只移除了交互式 `main` 并追加计时 driver），macOS arm64 / Python 3.13.15 实测（1 预热 + 5 次中位）：

- 脚本内计时（100 次调用）：原版 1.258002 s → Keel 热运行 0.025928 s（**48.52x**）
- 整进程墙钟：1.340879 s → 0.127935 s（**10.48x**）；整进程 CPU：1.333702 s → 0.133400 s（**10.00x**）
- `keel build` 内置微基准：12.1455 ms → 0.268292 ms/次（**45.27x**，`accepted=true`）；热运行 `cache_hit=true`、`kernel_calls=105`、`fallback_calls=0`，输出一致 `RESULT 100 EXPECTED 100`
- 完整协议、复现命令与当前边界见 [docs/OSS_BENCHMARK_M10.md](docs/OSS_BENCHMARK_M10.md)；脚本 `bench/oss_m10/run_oss_benchmark.py`。

## 第三方库热点可见性与只读观测（M11-S2）

当热点落在 `site-packages`/`dist-packages` 的第三方库函数/类方法里，`keel build`/`keel run` 不再只报“没加速 0 个”，而会在报告里列出库文件、函数、行号、静态反汇编得到的未支持字节码操作和原因，并明确标注 `trace_truncated`（`truncated=true` 表示“只采集到部分事件”）。Keel 只读分析，不会修改库文件。

```bash
# 默认：列出库热点 + 静态 unsupported ops（不包装库函数）
keel build app.py --out .keel-out

# 显式只读观测：临时包裹目标模块/包/文件的函数与类方法，采集首调签名与有界字节码 trace
keel build app.py --out .keel-out --observe-lib textdistance
keel run app.py --out .keel-out --observe-lib jieba --observe-lib /path/to/pkg/__init__.py
```

- `--observe-lib MODULE_OR_FILE` 可重复；仅在显式传入时启用，默认关闭；会带来观测开销，不影响正常语义。
- 运行记录 `runs.jsonl` 写 `library_observation`（targets/wrapped/errors），`bytecode_traces.json` 包含库函数 trace 作业。
- 默认不承诺任意第三方库自动加速；M11-S3b 起，对显式 `--observe-lib` 观测到的库类方法（如 `textdistance.Levenshtein._cycled`）可在只读验证后编译并在热 `keel run` 命中缓存内核：实测 textdistance 热运行 **25.39x**（构建时传 `--observe-lib textdistance`，之后 `keel run app.py` 自动启用）；M11-S4a 起库热点未加速时报告会给出结构化「阻塞分类」与改写示例（如生成器表达式→显式 for 循环）。`jieba` 的 `Tokenizer.get_DAG`/`calc` 已在 M11-S4b/S4c 编译（微基准分别约 1.40x/1.91x，热运行全部 99976 次调用命中内核、0 回退），整库公平热运行从 0.38x 提升到 **1.01x**；仍低于 ≥2x 目标，实测确认 ABI v3 ctypes 调用地板（约 0.66 µs/次）使仅编译叶函数无法达成整体 ≥2x，M11-S4d 转向编译/融合外层块循环调用链。实测数据与阻塞清单见 [docs/OSS_BENCHMARK_M11.md](docs/OSS_BENCHMARK_M11.md)，计划见 [docs/PLAN_M11.md](docs/PLAN_M11.md)。

## 数值列表字节码 IR（M11-S3a）

- 字节码 IR 新增局部数值列表 `intvec`：`BUILD_LIST` / 重复 / 拼接 / 下标读写 / `append` / `len`，以及 `min`、`int`、双参 `range`；字符串列表等非数值列表仍拒绝编译并安全回退。
- 入口脚本上的 Levenshtein DP 实测：`keel build` 内核微基准 **12.41x**（1.1795 ms → 0.095042 ms），热 `keel run` 整脚本约 7.6x；测试见 `tests/test_m11_ir_list_ops.py`。
- S3b 已补齐库类方法 `self`/`self.test_func` 特化、库全局 `None` 反馈与守卫、跨模块差分验证和 warm 自动库观测；真实 `textdistance` 热运行 **22.76x**（构建需 `--observe-lib textdistance`，warm 自动派生）；S4b/S4c 起 `jieba.Tokenizer.get_DAG`/`calc` 可编译（build 微基准 1.40x/1.91x，warm 99976/99976 命中内核），整库公平热运行 1.01x，仍未达 M11-S4 ≥2x 门槛（调用边界成本主导，D077），下一步 S4d 融合外层块循环；详见 `docs/PLAN_M11.md`、D071/D075、F061/F065。

## License

[MIT](LICENSE) © 2026 Glittering.

## 发布

- GitHub: <https://github.com/Glittering/keel>（tag `v0.4.0` 起）
- PyPI 发行名：`keel-rt`（导入名与 CLI 仍为 `keel`；`keel`、`keel-runtime`、`keelpy`、`keelrun` 已被无关项目占用，故 v0.5.0 起由 `keel-runtime-py` 改名）
  - `pip install keel-rt`
  - `pip install "keel-rt[optimize]"`（额外装 numpy，用于优化/加速示例）
  - 旧发行名 `keel-runtime-py` 只发布到 0.4.0，之后的版本请使用 `keel-rt`
