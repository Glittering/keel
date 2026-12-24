# Keel 架构

> 状态（2026-12-24）：**M1 与 M2 已实现**。运行时采用 Python 标准库 runner（`python/src/keel/`，见 D011/D016）；M2 增加了自适应原生加速（热点分析 → clang/LLVM AOT C 内核 → 守卫/回退 → 沙箱验证/基准 → 缓存 → 报告），M3 证据包待实现。Go daemon 仍为规划中的抽离形态（D016）。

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
                           │ evidence bundle + verdict (M3)
┌──────────────────────────▼──────────────────────────────────┐
│ ③ Agent 层（可选、异步、可关闭，M4 起）                       │
│   诊断 · 写补丁 · 补测试 · 开 PR · 按权限合入                 │
└─────────────────────────────────────────────────────────────┘
```

核心边界：**LLM 永远不在执行路径上**。关掉第 ③ 层，①② 仍然完整可用。

## 2. 组件职责

### 2.1 执行运行时

#### M1 已实现（`python/src/keel/`，纯标准库，D011）

| 文件 | 职责 |
|---|---|
| `cli.py` | `keel run <script> [--out DIR] [--wall-ms N] [--cpu-ms N] [--mem-mb N]`；`status` / `plan`；退出码透传（信号退出为 128+signal） |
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

### 2.3 Agent 层（M4，可选，规划）

- 输入：优化报告、verdict、失败样例、代码差异；
- 输出：诊断说明、补丁分支、PR、补充测试、基准结果；
- 权限三档：
  - `advisory`：只写报告，不改任何文件；
  - `pr`（默认）：在隔离分支/沙箱改，开 PR 待人审；
  - `auto`（显式授权）：仅白名单低风险变换自动合入，走灰度与一键回滚。
- 禁止：修改测试/期望值/策略来让结果变绿；改动工作区未提交内容；绕过证据直接合入。

### 2.4 Skill（`skills/`，M4 起）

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

### 3.2 `EvidenceBundle`（M3 起；M2 验证结果暂存于 `optimization.verification`）

```json
{
  "bundle_id": "e_...",
  "candidate": {"patch_sha": "...", "kernel_id": "k_..."},
  "baseline": {"code_hash": "...", "run_id": "r_..."},
  "checks": {
    "tests": {"source": "existing", "passed": 42, "failed": 0},
    "differential": {"cases": 10000, "mismatches": 0, "oracle": "old_version"},
    "fuzz": {"cases": 5000, "crashes": 0},
    "bench": {"unit": "median_ms", "baseline": 12.4, "candidate": 3.1, "speedup": 4.0, "same_machine": true}
  },
  "fallback": {"triggered": 0, "reasons": {}},
  "verdict": "pass"
}
```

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

## 4. 运行时序（M1 + M2 实际）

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

离线可完整运行：无网络依赖、无 LLM 调用、无租户/云端请求；准备阶段仅调用本机 C 编译器（失败自动降级为只报告 + 解释执行）。

## 5. 仓库结构（M1 + M2 实际）

```text
keel/
├── README.md
├── docs/                     # VISION / ARCHITECTURE / PLAN / DECISIONS
├── python/
│   ├── pyproject.toml        # 核心仅标准库；optimize 可选依赖 numpy
│   └── src/keel/
│       ├── cli.py            # status / plan / run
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
│       └── __main__.py
├── tests/                    # 标准库 unittest（49 条）+ fixtures
├── examples/                 # hello_hotloop.py（热点/加速验收，numpy float64）、infinite_loop.py（配额验收）
├── runtime/                  # Go daemon 占位（D016：M2 评估后不抽离）
├── skills/                   # Agent Skill 占位（M4）
├── task_plan.md / findings.md / progress.md   # 执行工作记忆与实测证据
└── .venv/                    # 本地开发 venv（gitignore）
```

## 6. 平台与约束

- 目标平台：先做 macOS（开发机）+ Linux（部署），Windows 后评估；当前实测环境为 macOS 27 / Python 3.13 / sandbox-exec 可用；Linux bwrap 路径仅单测。
- 沙箱强度分级：`full`（Linux bwrap）> `partial`（macOS sandbox-exec）> `none`（仅观察，报告必须警告）。
- 核心 runner 只用 Python 标准库；M2 优化需要 C 编译器（`cc`/clang/`KEEL_CC`）与可选 `numpy`（`optimize` extra），缺失时自动降级为“只报告 + 解释执行”并记录原因（D014）。
- macOS 27 上不能调低 `RLIMIT_AS`/`RLIMIT_DATA`（F002），内存配额用父进程 RSS 轮询；CPU 用 `RLIMIT_CPU`；墙钟用父进程计时 + 进程组 `SIGKILL`。
- 原生后端只覆盖受限数值归约 MVP；缓存 key 含 `code_hash/shape/pattern/hardware/platform`，删除条目或环境变化自动重建（D017）。
- 网络与安装：PyPI 包名暂定 `keel-runtime`（发布前确认是否冲突），本地开发 `pip install -e python`。
