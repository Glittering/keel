# Keel 架构

> 状态（2026-12-25）：**M1、M2、M3 与 M4 已实现**。运行时采用 Python 标准库 runner（`python/src/keel/`，见 D011/D016）；M2 增加了自适应原生加速（热点分析 → clang/LLVM AOT C 内核 → 守卫/回退 → 沙箱验证/基准 → 缓存 → 报告）；M3 增加了自动证据与验收（已有测试 + 测试保护清单 → 差分/fuzz/守卫 → 同机中位基准 + 手动基准校验 → `EvidenceBundle` + `verdict` + markdown）；M4 增加了可选 Agent 闭环（报告诊断 → 外部 Agent 提案 → 校验/白名单 → 隔离 worktree 证据评估 → 本地 PR / 白名单 auto 合并与回滚 → 审计日志 → Skill）；Go daemon 仍为规划中的抽离形态（D016）。

## 0. M13 双层应用架构（v0.20.0）

M13 在原有普通 Python 加速器与 Core-1 编译器之上新增 Host 应用层与平台运行层：

- **Host 层**（Python 标准库/成熟库）：负责 HTTP 服务、HTML/文件/数据库 I/O、业务编排；`keel project build/test/run` 统一发现项目清单并管理构建产物。
- **Core-1 内核层**：只接收显式类型数值数组/固定 record，经 `keel.host.core_abi.CoreLibrary` ctypes ABI 调用原生库；不承担网络、文件与字符串生态。
- **平台层**：能力权限（默认无网络/工作区只读，显式 `--network allow --network-target ...`、`--workspace rw`、`--long-running`）、沙箱/配额、`keel service start/status/logs/stop` Service Runtime（PID/状态/日志/健康检查/优雅停止），以及 `bench/m13_apps/` 基准与 `bench/m13_ai/` 评测 harness。
- **示例**：`examples/m13_crawler`（Host 爬虫）、`examples/m13_web_api`（长驻 API）、`examples/m13_mixed_analytics`（Host JSON + Core-1 原生 `summarize` + HTTP `/analyze`）；模板在 `templates/m13_host_app`、`templates/m13_ai_project`。
- **边界**：Core-1 仍主导计算内核，不允许为应用能力向 Core-1 填 I/O/网络/动态字符串；macOS 隔离为 partial，Linux `bwrap` 隔离实机验证仍属已知待办；详细验收数据与限制见 `docs/M13_PHASE6_RESULT.md`。

## 1. 分层总览

```text
┌─────────────────────────────────────────────────────────────┐
│ 编写面：普通 Python 代码（人 / Agent 照常写）                 │
└──────────────────────────┬──────────────────────────────────┘
                           │ keel run（M1/M2 已实现）/ SDK 装饰器（以后）
┌──────────────────────────▼──────────────────────────────────┐
│ ① 执行运行时（确定性；M1/M2 Python runner，Go daemon 规划中）  │
│   sandbox · policy · quota · tracer · record · report        │
└──────────────────────────┬──────────────────────────────────┘
                           │ RunRecord / profile / report
┌──────────────────────────▼──────────────────────────────────┐
│ ② 自适应优化器（Python 编排 + 原生后端，M2 已实现）            │
│   hotspot → specialize → compile → guard → deopt → cache     │
└──────────────────────────┬──────────────────────────────────┘
                           │ evidence bundle + verdict (M3) + evidence.json / evidence.md
┌──────────────────────────▼──────────────────────────────────┐
│ ③ Agent 层（可选、异步、可关闭，M4 已实现）                   │
│   诊断 · 校验提案 · 隔离分支/PR · 白名单 auto 合并 · 审计      │
└─────────────────────────────────────────────────────────────┘
```

核心边界：**LLM 永远不在执行路径上**。关掉第 ③ 层，①② 仍然完整可用。

## 2. 组件职责

### 2.1 执行运行时

#### M1 已实现（`python/src/keel/`，纯标准库，D011）

| 文件 | 职责 |
|---|---|
| `cli.py` | `keel run <script> [--out DIR] [--wall-ms N] [--cpu-ms N] [--mem-mb N]`；`status` / `plan`；`manifest <tests_dir> [--out FILE]`；`evidence <script> [...]`（M3）；`agent <script> [--mode advisory|pr|auto] [--proposal FILE] [--out DIR] [--tests DIR]`（M4）；`run` 退出码透传（信号退出为 128+signal），`evidence` 退出码 0/1/2/3，`agent` 退出码 0/1/2 |
| `policy.py` | `Policy` 默认策略（无网络、工作区只读、墙钟/CPU/内存配额、top_n）；管理员覆盖只改配额；非法组合在启动前拒绝 |
| `sandbox.py` | 构造沙箱命令：macOS `sandbox-exec` + 默认拒绝 SBPL（`partial`）；Linux `bwrap`（`full`，命令构造已实现、待实机验证）；无后端时 `none` + 警告；SBPL 字符串转义 |
| `runner.py` | 创建本次可写临时目录；以 `python -B -m keel._bootstrap <entry>` 在沙箱内启动；`RLIMIT_CPU` 限制 CPU；父进程轮询墙钟与 `ps` RSS，超限 `SIGKILL` 进程组；`os.wait4` 取 rusage；读 profile、计算 `trace_digest`、写记录/报告/摘要 |
| `_bootstrap.py` | 沙箱子进程内：`runpy` 以 `__main__` 运行入口、cProfile 采集、捕获异常与 `SystemExit`、写 profile JSON 到运行临时目录；过滤 bootstrap 自身帧 |
| `report.py` | `report.md` 与终端摘要渲染（状态、沙箱强度、配额用量、热点、异常、警告、证据路径） |
| `record.py` | `sha256`、`run_id`、UTC 时间、后端信息、`KEEL_HOME` 默认目录、JSONL 追加 |

M1 不修改用户代码、不做自动加速、不调用 Agent、不提供网络升级 UI；运行临时目录用完删除。

#### 规划中的 Go daemon（`runtime/`，M2 评估后不抽离，D016）

| 模块 | 职责 | 不负责 |
|---|---|---|
| `sandbox` | 受限子进程启动（默认无网络、工作区只读、独立临时目录） | 模拟完整容器；强隔离依赖平台能力 |
| `policy` | 平台默认策略 + 管理员授权升级 | 理解业务代码语义 |
| `quota` | CPU/墙钟/内存/IO 上限；超限终止并记录 | 自动放宽配额 |
| `runner` | 启动 `python -m keel._bootstrap <entry>`，收集退出信息 | 替代 CPython |
| `tracer` | 采集调用/耗时/类型与形状数据（M1 为 cProfile；M2 可加采样） | 逐条指令插桩 |
| `record` | `RunRecord` 追加写入 JSONL | 存业务数据本身 |
| `replay` / `snapshot` | 纯函数重放、工作目录/临时目录快照与恢复（以后） | 通用进程检查点 |

**为何以后用 Go**：单二进制分发、启动快、并发与 OS 调用直接；接口保持 CLI / JSON / JSONL 语言无关。**为何 M1 不抽**：M1 验收用 Python runner 已全部达成；当前环境没有 Go 工具链，且尚无并发/IPC 需求（证据见 progress.md、D011）。

### 2.2 自适应优化器（M2 已实现）

| 文件 | 职责 |
|---|---|
| `optimizer.py` | 从 RunRecord/profile 选入口脚本热点；跳过 builtin/stdlib/venv 噪声；导入模块热点 `not_supported`；AST 识别受限数值归约（float 累加器、`zip`/单数组循环、`+`/`-`/`*`）；给出不支持原因（如动态属性） |
| `codegen.py` | 生成受限 C 内核 `double keel_kernel(const double* a0, ..., int64_t n)`；`cc -O2 -ffp-contract=off` 编译动态库（`KEEL_CC` 可覆盖）；`ctypes` 懒加载；失败抛 `CompileError` |
| `runtime_opt.py` | 运行时守卫（精确 ndarray/float64/1-D/缓存 shape/C 连续）与回退统计；`observe` 记录首次调用签名；`instrument` 读取 `KEEL_OPT_CONFIG` 安装守卫分发；懒加载 numpy/ctypes 保持热路径轻量 |
| `cache.py` | 确定性 32-hex key（code_hash/function/line/pattern/shapes/hardware/platform）；原子落盘 `<cache>/<key>/{meta.json,kernel.c,kernel.<ext>}`；`pending`→`verified`；`load_plans` 校验字段/状态/内核存在 |
| `_verify.py` | 独立沙箱子进程验证：`runpy` 加载入口函数、3 组确定性输入逐位比对输出、同机交替 5 次取中位数、阈值 1.2x；返回 JSON 结果 |
| `optflow.py` | 父进程编排（不执行用户代码）：冷运行 `prepared`/`discarded`/`not_supported`；热运行 `applied`/`fallback`；编译/验证/缓存异常不拖垮用户运行；`skipped`/`error` 状态 |
| `_bootstrap.py` | 冷运行内存 AST 注入 `observe`；热运行注入 `instrument`；过滤 Keel 包内帧；附带 `observation`/`optimization_runtime` |
| `report.py` | `report.md` 增加 `## Optimization` 段；终端摘要增加优化状态/加速比/内核与回退计数/原因 |

数据流：冷运行子进程观察签名 → 父进程分析热点 → 编译 C 内核 → 在最终缓存路径写 `pending` 条目 → 沙箱验证子进程比对输出+同机基准 → 达标则标记 `verified`（下次运行 `applied`），否则删除/`discarded`。热运行父进程按 `code_hash + hardware + platform` 找到缓存计划，子进程 AST 注入守卫分发，命中内核则走原生，否则回退 Python。

特化的硬约束：
- **语义不变**：输出必须与基线逐位一致，否则丢弃内核；
- **可回退**：守卫失败走 Python 原路径，正确性优先于速度；
- **收益可证**：没有实测加速（≥1.2x）就不启用；
- **失败可观测**：回退次数、守卫原因进运行记录与报告；
- **安全边界**：父进程只做 AST 解析/C 生成/编译，用户代码只在沙箱子进程执行；不改用户源文件。

### 2.3 证据与验收层（M3 已实现，`evidence.py` + `_evidence_child.py`）

| 文件/入口 | 职责 |
|---|---|
| `evidence.py` 测试保护 | `snapshot_tests`（递归 sha256 非缓存文件，相对 posix 路径）、`write_test_manifest`/`load_test_manifest`（schema `keel.m3.test-manifest.v1`）、`check_protection`（modified/missing/added；修改或缺失即 `protected=false`）；`keel manifest TESTS_DIR [--out FILE]` |
| `evidence.py` 测试运行 | `discover_test_files`；`wants_pytest`/`pytest_available`/`choose_runner`（有 pytest 标记且已安装才用 pytest，否则 unittest）；`parse_unittest_output`/`parse_pytest_output`；`run_test_suite` 在沙箱子进程运行（禁 pyc、仅临时目录可写、超时杀进程组）；清单被改/删时直接 `rejected` 不运行；新增测试记 `added_tests` |
| `evidence.py` 评估编排 | `run_kernel_evaluation`/`run_patch_evaluation` 通过 `_run_eval_child` 在沙箱内启动 `_evidence_child.py`（JSON 配置/结果传入传出，父进程不加载用户代码）；子进程出错记 `error` 证据（判 `insufficient_evidence` 而非误判 `fail`） |
| `_evidence_child.py` | `runpy` 加载基线/候选函数并校验定义文件与起始行；`kernel`：3 组确定性随机差分（解释路径 vs 内核）+ 12 组 fuzz（长度 0/1/2/3/7/31 + 6 种值模式）+ 5 组守卫正反例（float64 合法；float32/形状/非连续/list 拒绝并记原因）+ 同机 7 次交替中位基准（内核 4 次批量计时，阈值 1.2x）+ 独立手动基准（新数组、9 次、内核 8 次批量，相对误差 ≤15%）；主/手动两通道按轮交错采样（D021/F015），避免共享机器负载漂移造成误判；`patch`：基线 vs 候选同样差分/fuzz，基准 `not_applicable` |
| `evidence.py` 判决与渲染 | `compute_verdict`（硬失败 → `fail`；否则缺失/未完成 → `insufficient_evidence`；全通过 → `pass`）、`make_bundle`（`keel.m3.evidence.v1`，确定性 `bundle_id`）、`render_markdown`（摘要表 + Tests/Differential/Fuzz/Benchmark/Fallback/Reasons） |
| `evidence.build_evidence` + CLI | `keel evidence SCRIPT [--out DIR] [--tests DIR] [--test-manifest FILE] [--kernel FILE | --candidate FILE] [--function NAME] [--line N] [--shapes JSON] [--cache-dir DIR] [--bench-reps N] [--manual-reps N] [--threshold X] [--seed N]`；未给候选时按 code hash + 硬件/平台从缓存取已验证内核计划；写出 `evidence.json` + `evidence.md` 并打印 markdown；退出码 `pass=0 / fail=1 / 用法或输入错误=2 / insufficient_evidence=3` |

证据语义：测试保护清单中文件被修改或删除 → 测试检查 `rejected`、`protected=false`、不计入通过数且文件名进入 reasons（不参与判定）；只有全部硬检查通过才 `pass`。证据层不修改用户源码、不进入热路径、不调用 LLM。

### 2.4 Agent 层（M4 已实现，`agent.py`）

| 阶段/函数 | 职责 |
|---|---|
| `diagnose(record, bundle=, source_text=, agent_notes=)` | RunRecord（+ 可选 EvidenceBundle）→ 可读 markdown：基线运行状态/退出/耗时、异常、热点函数与文件:行号/占比、优化状态/后端/reason/加速比/阈值、运行时 `kernel_calls`/`fallback_calls` 与逐原因计数、证据 verdict/bundle_id/各检查状态、相关代码片段（从热点函数起始处取，不修改代码）、可选 Agent notes |
| `validate_proposal(proposal, workspace=, tests_dir=, entry=)` | 校验 schema `keel.m4.proposal.v1`（`summary`/`transform`/`changes[].{path,content}` 完整文件内容；可选 `diagnosis`/`evaluation.{function,line,shapes}`）；拒绝路径逃逸/绝对路径/反斜杠、`.git`/`.keel`、`policy.py`/`docs/PLAN.md`/`docs/DECISIONS.md`、测试清单文件、修改/删除已有测试（`protected test file cannot be modified or deleted: <path>`）、在 tests 目录外新增测试命名文件、空改动/无改动；允许在 tests 目录新增测试（`existed=false`）；返回规范化提案（`changes[].existed`） |
| `check_whitelist(transform, before, after)` | 按实际前后文件内容验证，不信任标签；`WHITELIST_TRANSFORMS=("local-annotation","loop-invariant-hoist","pure-specialization-marker")`；`local-annotation`：仅给局部变量增加注解（AST 去注解后与基线等价且注解数增加；参数/返回注解或语义变化拒绝）；`pure-specialization-marker`：只在顶层 `def` 正上方增加 `# keel: specialize` 行且其他文本不变；`loop-invariant-hoist`：`var = <纯不变量表达式>` 紧跟 `for` 循环，提升后把循环体内该变量替换回表达式可与基线 AST 等价还原且确新增提升；未知变换拒绝 |
| `run_agent(script, mode=, proposal=, out=, tests=)` | 工作流编排：基线运行（`runner.run_script`）→ 诊断；校验提案；`advisory` 不应用；`pr`/`auto` 检查 git 仓库/干净工作区/分支 → 从缓存计划或 `evaluation` 推导 function/line/shapes → 快照测试清单 → `git worktree add -b keel/agent-<ts>-<token>` 隔离应用完整文件 → `evidence.build_evidence` 补丁候选（基线 vs 候选差分/fuzz + 测试保护）→ verdict `pass` 才在 worktree 提交，写 `pr.json`/`pr.md`；`auto` 仅单个入口脚本改动 + 白名单通过 + 干净工作区 head 未变才 `--no-ff` 合并并记录 `git revert -m 1 <merge>` 回滚；否则 `fallback_pr`；证据非 `pass` → 删除 worktree/分支、`blocked` 无 PR；拒绝 → `rejected`；所有事件写 `audit.jsonl` |
| `load_proposal` / `ProposalRejected` / `render_summary` | 读取提案 JSON（非法 JSON/缺失 → `ProposalRejected`）；拒绝异常；单行终端摘要 |

权限三档（`--mode`）：
- `advisory`：只运行基线并产出诊断；有提案时校验并记录 `proposal_validated`/`proposal_not_applied`（被保护提案仍拒绝），不应用、不建分支、不写证据/PR；
- `pr`（默认）：仅在隔离分支/worktree 应用并评估；证据通过才提交并产出带证据包的本地 PR 记录，等人审；不合并主分支；
- `auto`（显式授权）：在 `pr` 基础上，只对“单个入口脚本改动 + 实际内容通过白名单 + 证据 pass + 工作区仍干净且未移动”执行真实 merge 并记录回滚；任何不满足回退 `fallback_pr`（保留 PR 分支与证据，不合并）。

禁止：修改测试/期望值/策略来让结果变绿；改动工作区未提交内容；绕过证据直接合入；LLM 进入热路径。外部编码 Agent 只读诊断、写提案 JSON，不直接编辑用户源码。

### 2.5 Skill（`skills/keel/SKILL.md`，M4 已实现）

给编码 Agent（Claude Code / Trae 等）的说明书：怎么运行 `keel run`、怎么读报告、哪些改动可以提、怎么跑证据、什么时候必须找人。**Skill 只是入口，不是产品本体**。

## 3. 关键数据对象

### 3.1 `RunRecord`（M1 已实现，M2 增加 `optimization`）

每次运行追加一行 JSON 到 `runs.jsonl`：

```json
{
  "run_id": "r_20261224_103325_c0b6d4",
  "created_at": "2026-12-24T10:33:25Z",
  "entry": "examples/hello_hotloop.py",
  "code_hash": "sha256:...",
  "policy_version": "default-v1",
  "workspace": "/abs/path/to/workspace",
  "backend": {"python": "3.13.15", "executable": "...", "os": "darwin", "arch": "arm64"},
  "sandbox": {"strength": "partial", "kind": "macos-sandbox-exec", "network": "deny", "workspace": "ro"},
  "quota": {"wall_ms": 30000, "cpu_ms": 10000, "mem_mb": 512},
  "quota_used": {"wall_ms": 46.12, "cpu_ms": 40.43, "peak_mem_mb": 20.39},
  "exit": {
    "code": 0, "signal": null, "timeout": false,
    "cpu_limit": false, "memory_limit": false, "reason": null
  },
  "status": "ok",
  "profile": {
    "available": true,
    "total_ms": 3.88,
    "top": [
      {"func": "dot", "file": "examples/hello_hotloop.py", "line": 15,
       "calls": 1, "self_ms": 2.765, "cum_ms": 2.765, "share": 0.712}
    ]
  },
  "trace_digest": "sha256:...",
  "exception": null,
  "artifacts": ["/abs/out/report.md", "/abs/out/profile.json"],
  "warnings": [],
  "optimization": {
    "status": "prepared",
    "function": "dot",
    "line": 19,
    "backend": "clang-llvm",
    "reason": null,
    "pattern": {"function": "dot", "args": ["a", "b"], "accumulator": "total", "loop_kind": "zip", "expression": "x * y"},
    "cache": {"hit": false, "key": "8353f32d6569de4431f2f94f78f96336", "path": "/abs/.keel/cache/8353..."},
    "benchmark": {"same_machine": true, "speedup": 102.75, "baseline_median_ms": 13.21, "kernel_median_ms": 0.117, "threshold": 1.2, "accepted": true, "reps": 5},
    "verification": {"cases": 3, "outputs_equal": true, "kind": "verified", "reason": null},
    "runtime": null
  }
}
```

语义约定：
- `status`：`ok` | `error` | `signaled` | `timeout` | `cpu_limit` | `memory_limit`；
- `optimization.status`：`prepared`（冷运行已验证并写入缓存）| `applied`（热运行命中内核）| `fallback`（热运行守卫拒绝，已回退 Python）| `discarded`（验证输出不一致或收益 <1.2x，未缓存）| `not_supported` | `no_hotspot` | `skipped`（基线失败）| `error`（优化流程异常，不影响用户运行）；
- `optimization.runtime` 仅热运行有值：`calls/kernel_calls/fallback_calls/guard_checks/guard_passed/guard_failed/kernel_errors/reasons`；`benchmark`/`verification` 热运行复用缓存元数据；
- `exit.reason` 仅在配额终止时设置；`timeout`/`cpu_limit`/`memory_limit` 为布尔标记；
- 被信号终止时 `exit.code = 128 + signal`，`keel run` 返回同一退出码（如 `SIGKILL` → 137，`SIGXCPU` → 152）；
- `exception` 为 `{"type","message","traceback"}` 或 `null`；`SystemExit` 只影响退出码，不算异常；
- `profile.available=false` 表示进程在写出 profile 前已结束（如被配额杀死）；`trace_digest` 是原始 profile 字节的 sha256，不可用时为 `null`；
- `profile.json` 复制自本次 cProfile 原始数据，`report.md` 为最近一次报告（均覆盖）；`runs.jsonl` 只追加；
- `sandbox.strength` 必填：`full` | `partial` | `none`；为 `none` 时 `warnings` 写明降级原因。

### 3.2 `EvidenceBundle`（M3 已实现，`keel.m3.evidence.v1`；M2 验证结果暂存于 `optimization.verification`）

`keel evidence` 写出 `evidence.json` 与此结构的 markdown 渲染 `evidence.md`：

```json
{
  "schema": "keel.m3.evidence.v1",
  "bundle_id": "e_83193e46fce3",
  "created_at": "2026-12-25T...Z",
  "candidate": {
    "kind": "kernel",
    "kernel_path": "/abs/.keel/cache/<key>/kernel.dylib",
    "kernel_sha": "sha256:...",
    "patch_sha": null,
    "function": "dot",
    "line": 19,
    "shapes": [[200000], [200000]]
  },
  "baseline": {"entry": "examples/hello_hotloop.py", "code_hash": "sha256:...", "run_id": null},
  "checks": {
    "tests": {
      "runner": "unittest", "source": "existing", "status": "pass",
      "total": 2, "passed": 2, "failed": 0, "errors": 0, "skipped": 0,
      "protected": true, "modified_tests": [], "missing_tests": [], "added_tests": [],
      "detail": "OK", "sandbox_strength": "partial"
    },
    "differential": {
      "oracle": "interpreted_python_vs_kernel", "cases": 3, "mismatches": 0,
      "status": "pass", "details": []
    },
    "fuzz": {
      "cases": 12, "mismatches": 0, "crashes": 0,
      "guard_cases": 5, "guard_rejections": 4, "guard_failures": 0,
      "status": "pass", "details": []
    },
    "bench": {
      "unit": "median_ms", "same_machine": true, "reps": 7,
      "baseline": 13.33125, "candidate": 0.119386, "speedup": 111.6656,
      "threshold": 1.2, "accepted": true, "status": "pass",
      "manual": {
        "reps": 9, "baseline": 13.257541, "candidate": 0.11351,
        "speedup": 116.7959, "relative_error_pct": 4.393,
        "tolerance_pct": 15.0, "within_tolerance": true
      }
    }
  },
  "fallback": {
    "triggered": 4,
    "reasons": {
      "arg0: dtype float32 != float64": 1,
      "arg0: shape (199999,) != (200000,)": 1,
      "arg0: not contiguous": 1,
      "arg0: type list != numpy.ndarray": 1
    }
  },
  "verdict": "pass",
  "reasons": []
}
```

语义约定：
- `candidate.kind`：`kernel`（`kernel_path`/`kernel_sha`，基准必填）或 `patch`（`candidate_path`/`patch_sha`，`bench.status="not_applicable"`）；
- 测试 `status`：`pass` | `fail` | `error` | `no_tests` | `rejected`（保护拒绝，`protected=false`，不计入通过数）；`protected` 在未提供清单时为 `null`；
- 差分 `oracle`：内核 `interpreted_python_vs_kernel`，补丁 `baseline_vs_candidate`；`status`：`pass` | `fail` | `error`；
- fuzz 的 `mismatches`/`crashes`/`guard_failures` 任一非零即 `fail`；`guard_rejections` 计入 `fallback.triggered` 与 `fallback.reasons`；
- `bench.accepted` 为 `speedup >= threshold`；`manual.within_tolerance` 为相对误差 ≤ `tolerance_pct`（默认 15%）；二者与 `bench.status=pass` 同时满足才算基准通过；
- `verdict`：`pass`（全部通过）| `fail`（任一硬失败）| `insufficient_evidence`（无硬失败但证据缺失/未完成，如 `no_tests`、评估出错、基准缺失）；`reasons` 列出失败/缺失原因（pass 时为空）；
- `bundle_id` 由 `schema + candidate + baseline` 规范 JSON 的 sha256 前 12 位加 `e_` 构成（候选与基线不变则稳定）。

测试保护清单 `keel.m3.test-manifest.v1`（`keel manifest TESTS_DIR --out FILE` 写出）：

```json
{
  "schema": "keel.m3.test-manifest.v1",
  "files": {"test_app.py": "sha256:...", "fixtures/case.py": "sha256:..."}
}
```

`schema` 不符、字段缺失或哈希非 `sha256:` 前缀均视为非法清单（CLI 退出 2 / `run_test_suite` 返回 `rejected`）。

### 3.3 `Policy`（M1 已实现）

```json
{
  "version": "default-v1",
  "network": "deny",
  "fs": {"workspace": "ro", "tmp": "rw"},
  "quota": {"wall_ms": 30000, "cpu_ms": 10000, "mem_mb": 512}
}
```

- `Policy` 是**平台/管理员配置**，不是开发者写在代码里的合同；
- M1 仅支持 `network=deny`、`workspace=ro`；非法值构造时即报错；
- CLI 的 `--wall-ms/--cpu-ms/--mem-mb` 是管理员/平台配额覆盖；覆盖值仍须为正整数；没有网络/只读升级 UI（M1 不做）；
- 默认配额来自 `Policy()`，记录在 `RunRecord.quota`，实际用量在 `quota_used`。

### 3.4 Agent 产物（M4 已实现，`keel.m4.agent.v1` / `keel.m4.pr.v1` / `keel.m4.proposal.v1`）

`keel agent <script>` 在 `--out DIR` 写出（先清理上次同名产物再写入本次）：

- `agent.json`（schema `keel.m4.agent.v1`）：`status`（`report_only` | `pr_ready` | `merged` | `fallback_pr` | `blocked` | `rejected`）、`mode` 与 `mode_effective`（`advisory`/`pr`/`auto`）、`script`/`workspace`/`out`、`exit_code`、`reasons`、`diagnosis_path`、`audit_log`、`run`（基线 run_id/out/record/report 路径）、`evidence`（`bundle_id`/`verdict`/`path`/`markdown_path`/`reasons` 或 null）、`branch`/`base_branch`/`base_commit`/`head_commit`/`merge_commit`、`pr`（`json`/`markdown` 路径或 null）、`changed_files`、`transform`、`summary`、`whitelist`（`eligible`/`transform`/`reason`）、`rollback`（`strategy`/`command`/`base_commit`/`merge_commit`）。
- `diagnosis.md`：可读诊断（含证据摘要与相关代码片段；有提案时含 Agent notes）。
- `evidence.json` / `evidence.md`（`keel.m3.evidence.v1`）：补丁候选的证据包；`baseline.entry` 保持仓库相对入口名（通过 `build_evidence(baseline_entry=...)`），`candidate.kind="patch"`、`patch_sha` 为候选文件哈希、`checks.bench.status="not_applicable"`；仅证据评估后（或评估失败）存在。
- `pr.json` / `pr.md`（schema `keel.m4.pr.v1`）：`title`、`status`、`summary`、`branch`/`base_branch`/`base_commit`/`head_commit`/`merge_commit`、`merged`、`changed_files`、`transform`、`whitelist`、`diagnosis_path`、`evidence`、`audit_log`、`rollback`、`reasons`；`pr.md` 引用证据包 markdown、诊断与回滚命令。仅在证据 `pass` 时生成。
- `test-manifest.json`（`keel.m3.test-manifest.v1`）：校验通过后、建分支前对 `--tests`（默认 `<script_dir>/tests`）拍的测试哈希清单；用于证据评估时保护已有测试。
- `audit.jsonl`：每行带 `ts`（UTC ISO）、`event`；事件序列覆盖 `agent_started`、`baseline_run`、`proposal_validated` / `proposal_rejected`、`proposal_not_applied`、`whitelist_checked`、`branch_created`、`changes_applied`、`evidence_built` / `evidence_error`、`proposal_blocked` / `commit_created`、`auto_merged` / `auto_fallback`、`pr_created`、`agent_finished`、`report_only`、`baseline_failed` 等，拒绝/阻断均写入原因。
- `run/`：基线运行的 `runs.jsonl`、`report.md`、`profile.json`。

`keel.m4.proposal.v1` 提案 JSON：`{"schema","summary","transform","diagnosis"?: str,"changes":[{"path","content"}],"evaluation"?: {"function","line","shapes"}}`；`changes[].content` 是完整文件内容（非 diff）。`auto` 白名单校验用实际 before/after 文本做 AST/行级等价验证，不信任 `transform` 标签。

## 4. 运行时序（M1 + M2 + M3 + M4 实际）

```text
keel run examples/hello_hotloop.py --out DIR
  │
  ├─ CLI：Policy() + 管理员配额覆盖 → 校验（非法即退出 2，不启动子进程）
  ├─ runner：workspace=cwd；code_hash；hardware/platform；KEEL_CACHE_DIR（默认 workspace/.keel/cache）
  │    查缓存计划（code_hash + hardware + platform 全部匹配且 kernel 存在）→ warm_plans
  ├─ runner：分配本次运行临时目录（唯一可写）；构造沙箱命令：
  │    macOS: sandbox-exec + SBPL（deny default / deny network / 只写 run tmp）
  │    Linux: bwrap（--unshare-net / ro-bind / bind run tmp / chdir）
  │    warm_plans 非空 → 写 opt_config.json 并设 KEEL_OPT_CONFIG
  ├─ 启动子进程（新会话/进程组，preexec 设 RLIMIT_CPU）：
  │    python -B -m keel._bootstrap <entry>
  │    环境：KEEL_PROFILE_OUT=<run tmp>/profile.json, TMPDIR=<run tmp>, 禁 pyc；（热运行再加 KEEL_OPT_CONFIG）
  ├─ 父进程监控：wait4(WNOHANG) 墙钟超限 SIGKILL 进程组；每 ~20ms ps 采样 RSS，超限 SIGKILL 标 memory_limit
  ├─ 子进程：AST 解析入口（不改源文件）；冷运行给数值归约候选注入 observe；热运行按缓存计划注入 instrument 守卫
  │    exec 编译后的 AST（与 runpy 相同 globals）+ cProfile；写 profile JSON（含 observation / optimization_runtime）
  ├─ 父进程：回收子进程与 rusage；归因退出/配额；构建 RunRecord
  │    status == ok 时：
  │      - 热运行：optflow.warm_optimization → applied / fallback（统计 kernel/fallback 次数与守卫原因）
  │      - 冷运行：optimizer.analyze_record → codegen 生成/编译 C 内核 → 暂存缓存 pending
  │                 → _verify 在独立沙箱子进程跑 3 组输入比对 + 同机 5 次中位基准
  │                 → 通过则更新 verified（prepared），否则删除/标记 discarded
  │      - 其他情况：状态 not_supported/no_hotspot/skipped（优化异常则 error，不拖垮用户运行）
  ├─ 写 report.md（覆盖，含 ## Optimization）、runs.jsonl（追加）、profile.json；打印终端摘要（含 optimization 行）
  └─ 返回退出码（正常码或 128+signal）；删运行临时目录
```

### 4.1 `keel evidence` 时序（M3 实际）

```text
keel evidence examples/hello_hotloop.py --tests DIR [--test-manifest FILE]
               [--kernel FILE | --candidate FILE] [--out DIR]
  │
  ├─ CLI：解析参数/--shapes JSON；非法即 stderr + 退出 2；校验 bench/manual reps、threshold
  ├─ evidence.build_evidence（父进程，不执行用户代码）：
  │    - 解析脚本绝对路径与 code_hash；未给候选时按 code_hash+hardware+platform
  │      从 KEEL_CACHE_DIR/缓存取已验证内核计划（无则报 "no cached kernel" → 退出 2）
  │    - 候选内核：--kernel 文件 + --function/--line/--shapes（缺省可由缓存计划补全）
  │      候选补丁：--candidate Python 文件 + --function/--shapes（--line 校验基线函数）
  │    - 加载保护清单（若给）并校验 schema
  ├─ run_test_suite：
  │    - 有清单：check_protection(测试目录, 清单)；modified/missing 非空 → tests.status=rejected
  │      （protected=false，不启动测试）；新增文件只记 added_tests
  │    - 无拒绝：choose_runner（pytest 标记且可导入 → pytest；否则 unittest）
  │      → 沙箱子进程 python -B -m unittest discover -s DIR / -m pytest -q DIR
  │      → 仅运行临时目录可写、禁 pyc、超时杀进程组 → 解析输出计数（pass/fail/error/no_tests）
  ├─ _run_eval_child → 沙箱子进程 python -B -m keel._evidence_child config.json result.json：
  │    - 子进程 runpy 加载基线函数（校验文件与起始行）与内核/候选函数
  │    - 内核：3 组差分 + 12 组 fuzz + 5 组守卫正反例
  │            + 7 次交替中位基准（4 次批量）+ 9 次独立手动基准（误差 ≤15%）
  │      差分或 fuzz 失败 → 跳过基准并记 bench.status=fail
  │    - 补丁：基线 vs 候选 3 组差分 + 12 组 fuzz，bench.status=not_applicable
  │    - 子进程异常/超时/无结果 → 父进程记 error 证据（verdict 将为 insufficient_evidence）
  ├─ make_bundle：组装 candidate/baseline/checks/fallback → compute_verdict → bundle_id
  │    判决：任一硬失败 → fail；否则缺失/error/no_tests → insufficient_evidence；全通过 → pass
  ├─ 写 evidence.json + evidence.md（若 --out）；stdout 打印 markdown
  └─ 退出码：0 pass / 1 fail / 2 用法或输入错误 / 3 insufficient_evidence
```

### 4.2 `keel agent` 时序（M4 实际）

```text
keel agent SCRIPT [--mode advisory|pr|auto] [--proposal FILE] [--out DIR] [--tests DIR]
  │
  ├─ CLI：脚本不存在 / 非法 mode → stderr + 退出 2；默认 mode=pr、tests=<script_dir>/tests
  ├─ run_agent（workspace=cwd）：
  │    - 清理 out 下旧产物，写 audit.jsonl 首事件 agent_started
  │    - runner.run_script 基线运行（沙箱+配额+优化）→ run/；record.status != ok → blocked/report_only（退出 1）
  │    - 诊断 = diagnose(record, source_text=基线脚本)
  │    - 无提案 → report_only（退出 0，reasons 含 no proposal）
  │    - 有提案：load_proposal → validate_proposal（保护测试/策略/路径/空改动）
  │        ├─ 拒绝 → 审计 proposal_rejected + agent.json status=rejected（退出 1），工作区不动
  │        ├─ advisory → proposal_not_applied + status=report_only，不应用/不建分支/无证据
  │        └─ pr/auto：要求 git 仓库、干净已跟踪工作区、非 detached HEAD；
  │           推导 evaluation（提案字段或缓存计划，缺则拒绝）→ check_whitelist 记录 whitelist_checked
  │           → 快照 tests 写 test-manifest.json
  │           → 临时目录 git worktree add -b keel/agent-<ts>-<token> <base_commit>
  │           → 在 worktree 写入完整文件（原工作区不动）
  │           → evidence.build_evidence(候选=worktree 脚本, tests=worktree tests, manifest)
  │              写出 evidence.json/evidence.md；verdict != pass → 删除 worktree+分支
  │              审计 proposal_blocked，status=blocked（退出 1），无 PR
  │           → 证据 pass：worktree 内 git add -A + commit（分支 head）
  │              · pr：status=pr_ready，保留分支，写 pr.json/pr.md，退出 0
  │              · auto：仅单个入口脚本改动且白名单通过且主工作区仍干净/未移动 HEAD
  │                      → git merge --no-ff（真实 merge commit），记录 git revert -m 1 回滚
  │                      → status=merged / mode_effective=auto
  │                      否则 → status=fallback_pr / mode_effective=pr（保留分支与 PR，不合并）
  │           → 审计 pr_created、agent_finished；移除临时 worktree；stdout 打印 diagnosis + 摘要
  └─ 退出码：0 report_only/pr_ready/merged/fallback_pr；1 rejected/blocked；2 用法/输入错误
```

离线可完整运行：无网络依赖、无 LLM 调用、无租户/云端请求；准备阶段仅调用本机 C 编译器（失败自动降级为只报告 + 解释执行）。证据评估只读脚本、测试与缓存，不修改用户源码。Agent 层只在隔离 worktree 写提案文件，主工作区仅在 `auto` 白名单且证据通过后由 `git merge` 改变并留下回滚命令；不依赖网络 PR 服务。

## 5. 仓库结构（M1 + M2 + M3 + M4 实际）

```text
keel/
├── README.md
├── docs/                     # VISION / ARCHITECTURE / PLAN / DECISIONS
├── python/
│   ├── pyproject.toml        # 核心仅标准库；optimize 可选依赖 numpy
│   └── src/keel/
│       ├── cli.py            # status / plan / run / evidence / manifest / agent
│       ├── policy.py         # Policy 默认值与管理员配额覆盖
│       ├── sandbox.py        # macOS sandbox-exec / Linux bwrap / none
│       ├── runner.py         # 启动、监控、配额、缓存查询、优化编排、记录、报告
│       ├── _bootstrap.py     # 子进程侧 AST 注入 + cProfile + 异常捕获 + profile/观察输出
│       ├── record.py         # hashing / id / JSONL
│       ├── report.py         # report.md（含 Optimization）与终端摘要
│       ├── optimizer.py      # 热点选择与受限数值归约模式分析
│       ├── codegen.py        # C 内核生成 / cc 编译 / ctypes 加载
│       ├── runtime_opt.py    # 守卫、回退统计、observe/instrument
│       ├── cache.py          # 缓存 key / 原子落盘 / 加载与失效校验
│       ├── _verify.py        # 沙箱子进程输出比对 + 同机基准
│       ├── optflow.py        # 冷/热运行优化编排（父进程不执行用户代码）
│       ├── evidence.py       # M3：测试保护/运行、评估编排、判决、EvidenceBundle/markdown
│       ├── _evidence_child.py# M3：沙箱评估子进程（差分/fuzz/守卫/基准/手动校验）
│       ├── agent.py          # M4：诊断、提案校验、白名单验证、隔离 worktree PR/auto 工作流、审计
│       ├── fixer.py          # M5-P2：`build --fix` 提示词 + 外部 Agent 命令 + 结果并入报告（keel.m5.fix.v1）
│       ├── optimize.py       # M7-S6：`keel optimize` 多轮 AI 闭环、staging 缓存择优与回滚报告（keel.m7.optimize.v1）
│       ├── aot.py            # M7-S7：AOT 预编译内核导出/校验/加载（keel.m7.aot.v1）
│       ├── doctor.py         # M7-S8：`keel doctor` 平台自诊断（keel.m7.doctor.v1）
│       ├── platform_support.py # M7-S8：macOS/Linux 共享库扩展名与编译命令选择
│       └── __main__.py
├── tests/                    # 标准库 unittest（131 条）+ fixtures；agent_helpers.py 临时 git 仓库夹具
├── examples/                 # hello_hotloop.py（热点/加速验收，numpy float64）、infinite_loop.py（配额验收）
├── runtime/                  # Go daemon 占位（D016：M2 评估后不抽离）
├── skills/                   # keel/SKILL.md（M4 编码 Agent 入口说明书）+ README.md
├── task_plan.md / findings.md / progress.md   # 执行工作记忆与实测证据
└── .venv/                    # 本地开发 venv（gitignore）
```

## 6. 平台与约束

- 目标平台：先做 macOS（开发机）+ Linux（部署），Windows 后评估；当前实测环境为 macOS 27 / Python 3.13 / sandbox-exec 可用；Linux bwrap 路径仅单测。
- 沙箱强度分级：`full`（Linux bwrap）> `partial`（macOS sandbox-exec）> `none`（仅观察，报告必须警告）。
- 核心 runner 只用 Python 标准库；M2 优化需要 C 编译器（`cc`/clang/`KEEL_CC`）与可选 `numpy`（`optimize` extra），缺失时自动降级为“只报告 + 解释执行”并记录原因（D014）。
- macOS 27 上不能调低 `RLIMIT_AS`/`RLIMIT_DATA`（F002），内存配额用父进程 RSS 轮询；CPU 用 `RLIMIT_CPU`；墙钟用父进程计时 + 进程组 `SIGKILL`。
- 原生后端只覆盖受限数值归约 MVP；缓存 key 含 `code_hash/shape/pattern/hardware/platform`，删除条目或环境变化自动重建（D017）。
- M3 证据层：测试/评估均在独立沙箱子进程执行；测试保护以 `keel manifest` 哈希清单为准；差分/fuzz 当前仅 1-D 形状、固定 12 组 fuzz + 5 组守卫；基准用交替重复中位数（离群处理）并另跑同窗口交错的手动通道，误差超 15% 即失败；未安装 pytest 时自动用 unittest；pytest 与 Linux bwrap 路径待实机验证（D018/F012/D021）。
- 核心 runner 与 M3/M4 层不引入新第三方依赖；pytest 仅作为已安装时的可选运行器；Agent 层只用标准库 + `git` 命令，不调用网络/LLM。
- M4 Agent 层：“PR”是本地隔离分支 + `pr.json`/`pr.md` + 证据包/审计日志，不接网络托管平台；提案只能替换完整文件内容且必须改动入口脚本才可被差分评估；`auto` 白名单按实际内容做 AST/行级等价校验（`local-annotation`、`loop-invariant-hoist`、`pure-specialization-marker`），其余变换回退 PR；已有测试/测试清单/策略/越界路径/空改动/脏工作区拒绝；证据非 `pass` 阻断不建 PR（D020/F014）。
- M7-S8 平台化：`keel doctor [--aot DIR]` 由 `doctor.run_doctor` 输出 `keel.m7.doctor.v1` JSON（python_version/platform/compiler/cache_dir/sandbox/aot_dir/bytecode_schema）；`compiler` 缺失/`cache_dir` 不可写为关键失败（退出 1，中文 hint），沙箱 `none`/AOT 目录异常为 `warn` 不阻塞；`platform_support.py` 统一生成 macOS `-dynamiclib`+`.dylib` 与 Linux `-shared`+`.so` 编译命令（字节码内核 macOS 追加 `-undefined dynamic_lookup`、Linux 追加 `-ldl`），`codegen.compile_kernel`/`bytecode_codegen.compile_c_source` 共用；`.github/workflows/ci.yml` 为 macOS/Ubuntu × Python 3.12/3.13/3.14 矩阵，运行全量 `unittest discover -s tests` 与 `bench/run_ci.sh`；版本 0.15.0。
- M7-S7 启动剖析与 AOT：`_bootstrap.py` 记录模块导入与脚本前后单调时间；`runner.run_script(profile_startup=True)`（或 `KEEL_PROFILE_STARTUP=1`）汇总 `keel.m7.startup.v1`（`python_boot/import/sandbox/profile_or_cache/compile/script/total/warm_cache/aot_hit/profile_skipped`）写 `<out>/startup_profile.json`；`keel build --aot DIR` 由 `aot.export_aot` 导出 `keel.m7.aot.v1` manifest 与 `kernel-*` 文件（不含源码缓存路径）；`keel run --aot DIR`/`KEEL_AOT_DIR` 经 `aot.load_plans` 校验 schema/hardware/platform/code_hash/kernel sha256/plan 合法性后优先使用 AOT 内核，失败返回具体 reason 并安全回退正常缓存/冷编译，不执行未校验产物；AOT 命中时热路径不调用编译器。
- M8-S6 AOT 自动发现与冷启动：`runner._discover_aot_dir(workspace, entry_abs)` 按“脚本目录 → 工作区根”顺序查找 `.keel-aot/manifest.json`、`keel.aot/manifest.json`；优先级为显式 `--aot` > `KEEL_AOT_DIR` > 自动发现，`run --no-aot` 仅关闭自动发现；命中时直接使用 `aot.load_plans` 校验通过的内核并记 `aot.hit=true`，拒绝原因写 `aot.reason` 并安全回退正常缓存/冷编译；`cli.py` 顶层仅保留轻量导入（Policy/runner/report 在命令函数内懒加载），`runner.RunResult`/`policy.Policy`/`sandbox.SandboxPlan` 改为 `__slots__` 普通类避免 dataclasses/inspect 导入开销，`runner._wait_with_limits` 轮询 2ms（RSS/CPU 探针仍 100ms/20ms），`record` 用 `os.urandom` 生成 run_id，`advice` 懒加载 optimizer，`_bootstrap.py` 懒加载 traceback/pathlib 并用内置 open 读写 profile/config。
- M8-S7 `keel optimize` 一键化：`optimize.resolve_agent_cmd` 按显式 `--agent-cmd` > `KEEL_AGENT_CMD` > `.keel/optimize.json` 的 `agent_cmd`（字符串或数组）解析外部 Agent 命令；全部缺失时 `status=prompt_ready`、单行 `next_step` 指引且零缓存/零工作区改动，报告新增 `agent_config`/`next_step`；`bytecode_ai.prepare_context` 透传 `advice`（不可编译类别/原因/改前改后），`render_prompt` 增加中文改写建议段，source 候选缺 `evaluation` 时从 context 注入 function/line/arg_spec 后复用 M4 证据管线；`optimize` 正确接受 source 候选的 `merged`/`fallback_pr`/`pr_ready` 状态；`report.py` 的 build/run 摘要与报告 md 增加“下一步”。
- M7-S6 `keel optimize`：`optimize.py` 在隔离缓存做 baseline build，经 `bytecode_ai.prepare_context` 打包提示词/context JSON，按 `KEEL_OPTIMIZE_CONTEXT/ROUND/OUT` 调用外部命令最多 `--rounds`（默认 2、最大 5）轮；每轮候选复用 `bytecode_ai.run_bundle` 的 M6 白名单 + 测试保护 + 差分/fuzz + 基准证据门禁；跨轮按实测加速严格择优，每轮胜者快照保存在 staging，最终只把最佳内核 `cache.store_entry` 安装到真实缓存并清理同函数旧字节码条目；`optimize.json`/`optimize.md` 记录 `rounds/adopted/rejected/evidence/rollback`，每轮证据位于 `optimize/round-N/`；无 Agent 时 `status=prompt_ready` 且零缓存/零工作区改动；不内置模型、不联网。
- M5-P2 AI 闭环：`keel build <script> --fix [--agent-cmd "<命令>"] [--auto] [--tests DIR]`；`fixer.py` 写 `<out>/agent/prompt.md`（诊断+建议+`keel.m4.proposal.v1` 说明）并经 `KEEL_FIX_*` 环境变量交给外部命令；提案（`KEEL_FIX_OUT` 文件或 stdout JSON）直接交给 `agent.run_agent(mode="pr"|"auto")`，沿用全部 M4 安全门与审计；结果落 `<out>/fix.json` 并在 `report.md` 追加 `## AI 建议（未执行 / 已通过证据 / 被拒绝：原因）`；Keel 零网络、无内嵌 LLM。
- M5-P1 加速层：`optimizer.py` 的 pattern v2（`accumulators`/`returns`/`loop_kind=index`，兼容旧字段）；`codegen.py` 自描述 v2 ABI（导出 `keel_abi()`，`void keel_kernel(const T* a..., T* out..., int64_t* status, int64_t n)`，T=double/int64，`status!=0` 表示 int64 溢出回退）与旧单 float ABI 并存；`runtime_opt.py` 按 pattern 选 float64/int64 守卫；`_verify.py` 按 pattern 生成用例并比较整数/元组；命中缓存计划时 `keel run` 设 `KEEL_PROFILE_SKIP=1` 跳过 cProfile（`keel build` 仍 profile）；记录 `hotspot_source`。
- M5-P0 体验层：用户主命令为 `keel run`（4 行摘要，`--verbose` 看细节）、`keel build`（基线运行 + 优化 + 报告）与 `keel optimize`（多轮 AI 闭环）；`advice.py` 从 profile 过滤 `<module>`/内置/框架帧后选真实 `def` 热点，输出 `keel.m5.advice.v1`（`accelerated` / `not_accelerated`：中文原因 + 改前/改后代码 + 预计收益），`report.py` 置顶渲染「已加速 / 没加速」；`manifest/evidence/agent` 收进 `keel internal`（顶层旧名保留为隐藏兼容别名）。
- 网络与安装：PyPI 发行名 `keel-rt`（`keel`/`keel-runtime`/`keelpy`/`keelrun` 已被占用，D022/D023；0.4.0 及以前为 `keel-runtime-py`），导入包与 CLI 仍为 `keel`；仓库 `https://github.com/Glittering/keel`；许可证 MIT；本地开发 `pip install -e python`。


## Core-1 有限核心语言与原生后端（M9，v0.19.0）

Core-1 是普通 Python 之外的第二条确定性加速路径：源码仍是 Python 语法子集，但要求显式类型与受限结构，经四道门禁后直接产出本机机器码：

1. **语法门禁**（`corelang/syntax.py`）：只允许顶层函数、固定字段 record 与标签联合 enum；拒绝 import/动态容器/字符串/闭包/异常/生成器/任意属性调用；`match` 仅用于 enum/Result/Option 位置模式。
2. **类型/别名/效应门禁**（`corelang/typecheck.py`）：强制标量/数组/record/enum/`Result[T, E]`/`Option[T]` 标注、静态穷尽 match、只读数组参数、纯函数禁止 I/O、`main` 边界 extern（`print_int/input_int` 等）。
3. **IR 与解释器**（`corelang/ir_build.py`、`interp.py`）：typed CFG IR `keel.m9.coreir.v1`（record/enum 声明、值语义 copy、variant tag/get、extern/fail 终止符）；参考解释器与原生执行三方对照。
4. **C 后端与缓存**（`corelang/codegen_c.py`、`native.py`、`native_cache.py`）：`core1-native` 后端生成固定字段 struct、`int32_t tag` + payload union、Result/Option 专用 typedef，零 Python.h/零堆分配；`keel build/run` 命中内容寻址缓存跳过 Python 热点追踪。

Agent 工作流通过 `keel.corelang.agent_gate`：提示词只要求输出 Core-1，`validate_agent_output` 纯函数执行 `keel core check` + IR 构建并返回中文诊断；任何候选不得绕过 `keel core check`。旧 Python 热函数可由 `keel core migrate --function ...` 生成候选（默认不改源文件，`--apply` 走 git 干净 + 提案校验 + 备份/diff + 原子写回）。语料与基准分别在 `bench/core/corpus` 与 `bench/core/run_core_bench.py`。


## 普通 Python 显式权限与长驻模式（M10-S1，v0.19.0 后）

`Policy` 增加 `long_running` 与显式 `network in {deny, allow}`、`workspace in {ro, rw}`；`wall_ms`/`cpu_ms` 可为 `None` 表示不限，显式 `0` 或负数仍非法（保持旧 `--wall-ms 0` 拒绝契约）。
- CLI：`run/build/optimize` 共用 `--network`、`--workspace`、`--long-running`。
- 沙箱：macOS `macos_profile(writable_dir, allow_network=..., extra_writable=...)` 生成 `(allow network*)` 或 `(deny network*)`，并在 `(allow file-write*)` 中加入工作区 subpath；Linux bwrap 在 `allow_network` 时去掉 `--unshare-net`，在 `allow_workspace_write` 时追加 `--bind workspace workspace`。默认 profile 不变。
- 运行器：`wall_ms is None` / `cpu_ms is None` 时分别跳过墙钟与 CPU 配额检查及 `RLIMIT_CPU`；记录口径为 `quota.wall_ms=0 / cpu_ms=0 / mem_mb`（内存配额仍生效）。
- 记录/报告：`runs.jsonl`、终端摘要、`report.md` 展示非默认权限（`network=allow`、`workspace=rw`）和长驻模式。
