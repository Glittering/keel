# Keel 架构

> 状态（2026-12-24）：**M1 已实现**。M1 运行时采用 Python 标准库 runner（`python/src/keel/`，见 D011）；Go daemon 是规划中的抽离形态，尚未实现。M2 起在此基础上加自适应优化与证据层。

## 1. 分层总览

```text
┌─────────────────────────────────────────────────────────────┐
│ 编写面：普通 Python 代码（人 / Agent 照常写）                 │
└──────────────────────────┬──────────────────────────────────┘
                           │ keel run（M1 已实现）/ SDK 装饰器（以后）
┌──────────────────────────▼──────────────────────────────────┐
│ ① 执行运行时（确定性；M1 Python runner，Go daemon 规划中）    │
│   sandbox · policy · quota · tracer · record · report        │
└──────────────────────────┬──────────────────────────────────┘
                           │ RunRecord / profile / report
┌──────────────────────────▼──────────────────────────────────┐
│ ② 自适应优化器（Python 编排 + 原生后端，M2 起）               │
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

#### 规划中的 Go daemon（`runtime/`，M2 起评估抽离，D011）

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

### 2.2 自适应优化器（M2，规划）

| 模块 | 职责 |
|---|---|
| `profiler` | 读取 RunRecord/profile 数据，给出热点排名与“为什么没快起来”（动态类型、属性查找、对象分配、GIL、I/O 等待） |
| `specializer` | 对热点循环/函数记录观察到的类型与形状，生成特化候选 |
| `backend`（插件） | 把候选编译成原生内核；MVP 只接 Numba/LLVM；后续 C/Rust、Triton/GPU |
| `guard` | 特化版本入口的运行时检查（类型、形状、无猴子补丁、无逃逸修改）；失败即回退解释执行并计数 |
| `cache` | 按 `代码哈希 + 运行时版本 + 类型/形状 + 硬件指纹` 缓存内核与编译产物；失效即重建 |
| `bench` | 同机、同输入、同输出比对新旧版本；收益不足阈值不启用 |
| `verdict` | 把测试、差分、基准、回退率合成为人类可读结论：通过 / 失败 / 证据不足（M3 完整化） |

特化的硬约束：
- **语义不变**：输出必须与基线一致，否则丢弃内核；
- **可回退**：守卫失败走 Python 原路径，正确性优先于速度；
- **收益可证**：没有实测加速就不启用；
- **失败可观测**：回退次数、原因进运行报告。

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

### 3.1 `RunRecord`（M1 已实现）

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
  "warnings": []
}
```

语义约定：
- `status`：`ok` | `error` | `signaled` | `timeout` | `cpu_limit` | `memory_limit`；
- `exit.reason` 仅在配额终止时设置；`timeout`/`cpu_limit`/`memory_limit` 为布尔标记；
- 被信号终止时 `exit.code = 128 + signal`，`keel run` 返回同一退出码（如 `SIGKILL` → 137，`SIGXCPU` → 152）；
- `exception` 为 `{"type","message","traceback"}` 或 `null`；`SystemExit` 只影响退出码，不算异常；
- `profile.available=false` 表示进程在写出 profile 前已结束（如被配额杀死）；`trace_digest` 是原始 profile 字节的 sha256，不可用时为 `null`；
- `profile.json` 复制自本次 cProfile 原始数据，`report.md` 为最近一次报告（均覆盖）；`runs.jsonl` 只追加；
- `sandbox.strength` 必填：`full` | `partial` | `none`；为 `none` 时 `warnings` 写明降级原因。

### 3.2 `EvidenceBundle`（M2/M3 起）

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

## 4. 运行时序（M1 实际，M2 扩展点）

```text
keel run examples/hello_hotloop.py --out DIR
  │
  ├─ CLI：Policy() + 管理员配额覆盖 → 校验（非法即退出 2，不启动子进程）
  ├─ runner：workspace=cwd；分配本次运行临时目录（唯一可写）；构造沙箱命令
  │    macOS: sandbox-exec + SBPL（deny default / deny network / 只写 run tmp）
  │    Linux: bwrap（--unshare-net / ro-bind / bind run tmp / chdir）
  ├─ 启动子进程（新会话/进程组，preexec 设 RLIMIT_CPU）：
  │    python -B -m keel._bootstrap <entry>
  │    环境：KEEL_PROFILE_OUT=<run tmp>/profile.json, TMPDIR=<run tmp>, 禁 pyc
  ├─ 父进程监控：
  │    wait4(WNOHANG) 检查退出；墙钟超限 → SIGKILL 进程组；
  │    每 ~20ms ps 采样 RSS，超 mem_mb → SIGKILL 并标记 memory_limit
  ├─ 子进程：runpy 执行入口 + cProfile；结束/异常时写 profile JSON（异常同时打印 traceback）
  ├─ 父进程：回收子进程与 rusage；读取 profile（可能缺失）；归因退出/配额；构建 RunRecord
  ├─ 写 report.md（覆盖）、runs.jsonl（追加）、profile.json（如有，覆盖）；打印终端摘要
  └─ 返回退出码（正常码或 128+signal）；删运行临时目录
       │
       └─（M2）优化器读 RunRecord/profile → 热点特化 → 编译 → 守卫/回退 → 实测 → 缓存
```

离线可完整运行：无网络依赖、无 LLM 调用、无租户/云端请求。

## 5. 仓库结构（M1 实际）

```text
keel/
├── README.md
├── docs/                     # VISION / ARCHITECTURE / PLAN / DECISIONS
├── python/
│   ├── pyproject.toml
│   └── src/keel/
│       ├── cli.py            # status / plan / run
│       ├── policy.py         # Policy 默认值与管理员配额覆盖
│       ├── sandbox.py        # macOS sandbox-exec / Linux bwrap / none
│       ├── runner.py         # 启动、监控、配额、记录、报告
│       ├── _bootstrap.py     # 子进程侧 runpy + cProfile + 异常捕获
│       ├── report.py         # report.md 与终端摘要
│       ├── record.py         # hashing / id / JSONL
│       └── __main__.py
├── tests/                    # 标准库 unittest（26 条）+ fixtures
├── examples/                 # hello_hotloop.py（热点验收）、infinite_loop.py（配额验收）
├── runtime/                  # Go daemon 占位（D011：M2 评估抽离）
├── skills/                   # Agent Skill 占位（M4）
├── task_plan.md / findings.md / progress.md   # M1 执行工作记忆与证据
└── .venv/                    # 本地开发 venv（gitignore）
```

## 6. 平台与约束

- 目标平台：先做 macOS（开发机）+ Linux（部署），Windows 后评估；当前实测环境为 macOS 27 / Python 3.13 / sandbox-exec 可用；Linux bwrap 路径仅单测。
- 沙箱强度分级：`full`（Linux bwrap）> `partial`（macOS sandbox-exec）> `none`（仅观察，报告必须警告）。
- M1 只用 Python 标准库；M2 起可选依赖 Numba/LLVM 等编译后端，缺失则自动降级为“只报告”。
- macOS 27 上不能调低 `RLIMIT_AS`/`RLIMIT_DATA`（F002），内存配额用父进程 RSS 轮询；CPU 用 `RLIMIT_CPU`；墙钟用父进程计时 + 进程组 `SIGKILL`。
- 网络与安装：PyPI 包名暂定 `keel-runtime`（发布前确认是否冲突），本地开发 `pip install -e python`。
