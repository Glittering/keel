# Keel 架构（规划）

> 状态：M0 规划。本文定义组件边界、数据对象和运行流程；实现从 M1 开始。

## 1. 分层总览

```text
┌─────────────────────────────────────────────────────────────┐
│ 编写面：普通 Python 代码（人 / Agent 照常写）                 │
└──────────────────────────┬──────────────────────────────────┘
                           │ keel run / SDK 装饰器（可选）
┌──────────────────────────▼──────────────────────────────────┐
│ ① 执行运行时（确定性；Go daemon，M1 起）                      │
│   sandbox · policy · quota · tracer · replay · snapshot      │
└──────────────────────────┬──────────────────────────────────┘
                           │ profile / trace / run record
┌──────────────────────────▼──────────────────────────────────┐
│ ② 自适应优化器（Python 编排 + 原生后端，M2 起）               │
│   hotspot → specialize → compile → guard → deopt → cache     │
└──────────────────────────┬──────────────────────────────────┘
                           │ evidence bundle + verdict
┌──────────────────────────▼──────────────────────────────────┐
│ ③ Agent 层（可选、异步、可关闭，M4 起）                       │
│   诊断 · 写补丁 · 补测试 · 开 PR · 按权限合入                 │
└─────────────────────────────────────────────────────────────┘
```

核心边界：**LLM 永远不在执行路径上**。关掉第 ③ 层，①② 仍然完整可用。

## 2. 组件职责

### 2.1 执行运行时（runtime/，Go）

| 模块 | 职责 | 不负责 |
|---|---|---|
| `sandbox` | 以受限子进程启动用户 Python：默认无网络、只读挂载、独立临时目录 | 模拟完整容器；强隔离依赖平台能力（macOS `sandbox-exec`、Linux namespace/seccomp） |
| `policy` | 平台默认策略 + 管理员授予的升级权限；默认拒绝 | 理解业务代码语义 |
| `quota` | CPU 时间、墙钟、内存、IO、子进程数上限；超限终止并记录 | 自动调参放宽配额 |
| `runner` | 启动 `python -m keel._bootstrap <entry>`，收集退出码、stdout/stderr 摘要、耗时 | 替代 CPython |
| `tracer` | 通过轻量开关（`sys.setprofile`、`cProfile`/`py-spy` 占位）记录函数级耗时、调用次数、异常、类型/形状采样 | 逐条指令插桩 |
| `record` | 每次运行写一条不可变运行记录（JSONL），含代码指纹、策略版本、结果、配额使用 | 存业务数据本身 |
| `replay` | 对记录中的纯函数调用重放（输入来自 trace 采样），供差分验证 | 重放带副作用/网络的调用 |
| `snapshot` | 文件系统与进程状态的最小快照/恢复（MVP：工作目录 + 临时目录） | 通用进程检查点（CRIU） |

**为何用 Go**：单二进制分发、启动快、并发与 OS 调用直接；协议用 JSON over Unix socket / stdio，语言无关，将来可替换。

### 2.2 自适应优化器（M2）

| 模块 | 职责 |
|---|---|
| `profiler` | 读取 tracer 数据，给出热点排名与“为什么没快起来”（动态类型、属性查找、对象分配、GIL、I/O 等待） |
| `specializer` | 对热点循环/函数记录观察到的类型与形状，生成特化候选 |
| `backend`（插件） | 把候选编译成原生内核；MVP 只接 Numba/LLVM；后续 C/Rust、Triton/GPU |
| `guard` | 特化版本入口的运行时检查（类型、形状、无猴子补丁、无逃逸修改）；失败即回退解释执行并计数 |
| `cache` | 按 `代码哈希 + 运行时版本 + 类型/形状 + 硬件指纹` 缓存内核与编译产物；失效即重建 |
| `bench` | 同机、同输入、同输出比对新旧版本；收益不足阈值不启用 |
| `verdict` | 把测试、差分、基准、回退率合成为人类可读结论：通过 / 失败 / 证据不足 |

特化的硬约束：
- **语义不变**：输出必须与基线一致，否则丢弃内核；
- **可回退**：守卫失败走 Python 原路径，正确性优先于速度；
- **收益可证**：没有实测加速就不启用；
- **失败可观测**：回退次数、原因进运行报告。

### 2.3 Agent 层（M4，可选）

- 输入：优化报告、verdict、失败样例、代码差异；
- 输出：诊断说明、补丁分支、PR、补充测试、基准结果；
- 权限三档：
  - `advisory`：只写报告，不改任何文件；
  - `pr`（默认）：在隔离分支/沙箱改，开 PR 待人审；
  - `auto`（显式授权）：仅白名单低风险变换自动合入，走灰度与一键回滚。
- 禁止：修改测试/期望值/策略来让结果变绿；改动工作区未提交内容；绕过证据直接合入。

### 2.4 Skill（skills/）

给编码 Agent（Claude Code / Trae 等）的说明书：怎么运行 `keel run`、怎么读报告、哪些改动可以提、怎么跑证据、什么时候必须找人。**Skill 只是入口，不是产品本体**，没有运行时也能写，但只有说明书没有执行力。

## 3. 关键数据对象（JSON Schema 草案）

### 3.1 `RunRecord`

```json
{
  "run_id": "r_20261224_0001",
  "created_at": "2026-12-24T16:00:00Z",
  "entry": "examples/hello_hotloop.py",
  "code_hash": "sha256:...",
  "policy_version": "default-v1",
  "backend": {"python": "3.11.x", "os": "darwin", "arch": "arm64", "cpu": "..."},
  "quota": {"wall_ms": 30000, "cpu_ms": 10000, "mem_mb": 512, "network": false},
  "quota_used": {"wall_ms": 1234, "cpu_ms": 1180, "peak_mem_mb": 42},
  "exit": {"code": 0, "signal": null, "timeout": false},
  "profile": {"top": [{"func": "step", "calls": 1000000, "self_ms": 812.0}]},
  "trace_digest": "sha256:...",
  "artifacts": ["out/report.md"]
}
```

### 3.2 `EvidenceBundle`（M2 起）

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

### 3.3 `Policy`（M1 起）

```json
{
  "version": "default-v1",
  "network": "deny",
  "fs": {"workspace": "ro", "tmp": "rw"},
  "quota": {"wall_ms": 30000, "cpu_ms": 10000, "mem_mb": 512},
  "allow_upgrade_by": ["admin"],
  "notes": "开发模式下若平台无强沙箱能力，必须标注 sandbox_strength: none|partial|full"
}
```

`Policy` 是**平台/管理员配置**，不是开发者写在代码里的合同。

## 4. 运行时序（M1 + M2 目标闭环）

```text
keel run examples/hello_hotloop.py
  │
  ├─ CLI 读入口与策略 → 请求 daemon（或 MVP 本地直接启动）
  ├─ daemon 在沙箱+配额下启动 python 入口；bootstrap 开启 profile/异常钩子
  ├─ 运行结束 → 写 RunRecord + profile 摘要 → 返回退出码
  ├─ （M2）优化器读 profile → 挑热点 → 生成特化候选 → 编译内核
  ├─ （M2）守卫接入入口；同输入对比输出；基准达标才替换，否则丢弃
  ├─ 报告：热点、加速比、回退次数、原因、缓存命中
  └─ 退出；无 Agent、无网络也能完成
```

## 5. 仓库目录规划

```text
keel/
├── README.md
├── docs/              # VISION / ARCHITECTURE / PLAN / DECISIONS
├── python/            # keel SDK + CLI（pip 包名 keel-runtime，导入名 keel）
│   ├── pyproject.toml
│   └── src/keel/
├── runtime/           # Go daemon（M1 起）：cmd/keeld, internal/{sandbox,policy,quota,tracer,record}
├── examples/          # 验收样例，如 hello_hotloop.py
├── skills/            # Agent Skill（M4 起）
└── scripts/           # 开发脚本（后续）
```

## 6. 平台与约束

- 目标平台：先做 macOS（开发机）+ Linux（部署），Windows 后评估；
- 沙箱强度分级：`full`（Linux namespace/seccomp）> `partial`（macOS sandbox-exec）> `none`（仅观察）；报告必须写明；
- 不引入强制依赖：M1 只用 Python 标准库 + Go 标准库；
- M2 起可选依赖：Numba/LLVM 等编译后端，缺失则自动降级为“只报告”；
- 网络与安装：PyPI 包名暂定 `keel-runtime`（避免与既有包冲突，发布前确认），本地开发用 `pip install -e python`。
