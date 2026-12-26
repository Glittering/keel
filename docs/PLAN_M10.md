# Keel M10 计划：普通 Python 项目可用性与真实开源项目验证

> 状态：**M10 完成并验收**：S1 已验收（本地全量 + CI run `51991154871` attempt 3 六矩阵 success）；S2 基准脚本与实测已完成，本地全量 463 tests OK (skipped=2)，提交 `d2b5ff8`/`3499f16` 推送后 CI run `51996443062` 六矩阵全部 success。
> 目标：解决 v0.19.0 “只能做离线纯计算，爬虫/Web 服务等真实 Python 项目跑不起来”的直接缺口；保持默认安全策略不变，任何权限提升必须显式开启并记录在报告/记录中。

## 背景

v0.19.0 的普通 Python 路径已经支持 import 与第三方库，但 `keel run/build` 的沙箱默认：
- `network=deny`（macOS SBPL `(deny network*)` / Linux bwrap `--unshare-net`）；
- `workspace=ro`（工作区只读，仅临时目录可写）；
- `wall_ms=30000`、`cpu_ms=10000`（长驻 Web 服务会被墙钟配额杀掉）。

因此联网爬虫、写项目文件、监听端口的 Web 服务都无法通过 Keel 运行/分析，Core-1 也无 import/字符串/多文件，导致“实际能干什么”非常受限。

## S1：普通 Python 项目的显式权限档位与长驻模式（本次先做）

### S1.1 契约

- 新增 CLI 参数（`run`/`build`/`optimize` 通过共用 quota 参数接入）：
  - `--network {deny,allow}`：默认 `deny`；`allow` 允许联网（macOS 移除 `(deny network*)` 并显式 `(allow network*)`；Linux 不加 `--unshare-net`）。
  - `--workspace {ro,rw}`：默认 `ro`；`rw` 允许写当前工作区（macOS 在 `file-write*` 增加 workspace subpath；Linux 增加 `--bind workspace workspace`）。
  - `--long-running`：长驻/服务模式，取消墙钟与 CPU 配额（`Policy.wall_ms=None`、`Policy.cpu_ms=None`，记录中 quota 写 `0` 表示不限），内存配额仍生效；显式 `--wall-ms`/`--cpu-ms` 仍可叠加限制。
- 默认行为完全不变：不传参数时仍 `network=deny, workspace=ro, wall_ms=30000, cpu_ms=10000`；现有隔离测试必须继续通过。
- `Policy` 允许 `network in {"deny","allow"}`、`workspace in {"ro","rw"}`；`wall_ms`/`cpu_ms` 允许 `None` 表示不限，但显式 `0`/负数仍报参数错误（保持现有 `--wall-ms 0` 用例）。
- 记录与报告：`runs.jsonl.sandbox.network/workspace`、`quota.wall_ms/cpu_ms` 如实反映权限；终端摘要与 `report.md` 在非默认权限时明确显示 `network=allow`、`workspace=rw`、长驻模式（无墙钟/CPU 限制）。

### S1.2 测试先行（红测 `tests/test_m10_permissions.py`）

1. `Policy` 接受 allow/rw，默认不变；`to_dict` 正确；非法值拒绝；`long-running` 时 wall/cpu 为不限且 `wall_ms=0/cpu_ms=0` 记录口径明确。
2. macOS profile：默认输出与现有测试一致；allow network 含 `(allow network*)` 不含 `(deny network*)`；rw workspace 的 `file-write*` 包含 workspace subpath；特殊字符转义。
3. Linux bwrap：默认保留 `--unshare-net` 且只 bind 临时目录；allow network 去掉 `--unshare-net`；rw workspace 增加 `--bind workspace workspace`。
4. 端到端爬虫式脚本（stdlib `urllib.request` 访问本地 HTTP 服务并写工作区文件）：
   - 默认权限仍拒绝；
   - `--network allow --workspace rw` 成功，输出/文件内容正确，记录与报告显示权限；
   - `keel build` 使用相同权限参数也可运行并产出报告。
5. 端到端 Web 服务脚本（stdlib `http.server` 监听本地端口、写 ready 文件、响应一个请求后退出）：
   - 使用 `--network allow --workspace rw --long-running` 成功，端口可访问，记录 quota 为不限且报告显示长驻模式。
6. 非法权限参数（`--network maybe`、`--workspace xx`）退出码 2 且不产生运行记录。

### S1.3 验收标准

- 新增测试全绿；原有 `test_policy_sandbox`、`test_isolation`、`test_quotas` 等回归通过（更新旧断言以体现 allow/rw 新契约，不放宽默认安全断言）。
- 全量回归通过（允许既有高负载计时用例冷却复跑，不改阈值）。
- 文档同步：README 权限说明、ARCHITECTURE、DECISIONS D066、findings F056、progress/task_plan/PLAN_M10。
- 提交推送，CI 六矩阵 success。

### S1 执行记录

- 红测提交 `013dec7`：`tests/test_m10_permissions.py`（12 tests）实现前失败 4 failures + 7 errors；`tests/test_policy_sandbox.py` 将旧 `allow/rw` 拒绝断言改为非法值 `maybe/rx`。
- 实现：`policy.py`（`long_running`、allow/rw、`with_permissions`、`to_dict` 不限额写 0）、`sandbox.py`（macOS/Linux 权限透传，默认不变）、`cli.py`（`--network/--workspace/--long-running`）、`runner.py`（不限配额跳过检查与 RLIMIT_CPU）、`report.py`（权限/长驻提示）。
- 验证：M10+policy/sandbox 24/24；相关回归 40 tests OK skipped=1；全量 459 tests 中仅既有高负载计时用例 `test_whole_process_hot_startup_is_15_percent_below_v015_baseline` 失败（whole-process hot median 467.1ms >= 449.5ms，整轮 590s 高负载），冷却后定向复跑通过（skipped=2，未改阈值与用例）。
- CI 验收：run `51991154871`（head `13b0e3e`）经 `gh run rerun --failed` 补跑排队超时的 macOS 任务（attempt 3，未改测试/阈值），最终 macOS/Ubuntu × Python 3.12/3.13/3.14 六矩阵全部 **success**。

## S2：挑一个重要的 Python 开源项目做真实优化验证（S1 验收后开始）

### S2.1 选择标准

- 真实使用较广、纯 Python / CPU 密集热点可复现、有完整测试、依赖轻、可在本地 reproducible benchmark；
- 优先选择“CPU 计算/解析/数据处理”类而非网络 IO 类（网络类无法体现编译加速）；
- 记录候选与最终选择理由。

### S2.2 验证方法

- 固定版本（git commit）与独立工作副本（不污染项目仓库/不改上游源码，除非走 keel 证据管线）；
- 基准协议：至少预热 + 多轮重复，CPU 时间/墙钟都记录，对比 `python` 原版 vs `keel build`/`keel run`（命中 AOT/缓存内核）；
- 输出正确性：对比原版与加速后的结果/测试通过；
- 记录真实提升倍数、热点、未加速原因与建议；若提升有限或无法加速，诚实分析原因，不包装。
- 交付：`docs/OSS_BENCHMARK_M10.md`（项目、版本、命令、数据、结论、限制）+ 可复现脚本/命令；必要的文档更新与提交。

### S2 执行记录

- 选型：固定 `TheAlgorithms/Python` commit `9059f70e80e3be3c987b9e7c20d63f5053b0d440`（MIT，227,020 stars / 51,406 forks），目标 `maths/next_prime_number.py::is_prime`（第 17 行）；只移除上游交互式 `__main__` 块并追加计时 driver，目标函数 AST 哈希前后一致。
- 红测：`tests/test_m10_oss_benchmark.py`（4 tests：固定项目/commit/函数、harness 不改函数 AST 且移除交互 main、拒绝缺失函数/非末尾 main、输出解析校验）先失败后实现。
- 实现：新增 `bench/oss_m10/run_oss_benchmark.py`（schema `keel.m10.ossbench.v1`；校验 pinned commit、AST 不变、采样/中位/CPU/墙钟/输出一致性、隔离缓存；支持离线 `--upstream-dir` 与自动浅克隆）与 `docs/OSS_BENCHMARK_M10.md`。
- 实测（macOS arm64 / Python 3.13.15 / 1 预热 + 5 次中位）：原版脚本内计时 1.258002 s vs Keel 热运行 0.025928 s（**48.52x**）；整进程墙钟 1.340879 s vs 0.127935 s（**10.48x**）；整进程 CPU 1.333702 s vs 0.133400 s（**10.00x**）；`keel build` 微基准 12.1455 ms → 0.268292 ms/次（**45.27x**，accepted）；输出 `RESULT 100 EXPECTED 100` 一致，`calls=kernel_calls=105`、`fallback_calls=0`、`kernel_errors=0`、`cache_hit=true`。
- 边界：当前自动观测只覆盖入口脚本顶层函数，字节码 IR 不覆盖列表写入/通用方法调用等；pylev `wfi_levenshtein` 的 trace 报 unsupported ops，trailing_zeroes 微基准 0.283x 被丢弃且报告丢失真实原因；详见 `docs/OSS_BENCHMARK_M10.md` 第 5 节、D067/F057。
- 测试：`tests.test_m10_oss_benchmark` 4/4；全量回归 463 tests OK (skipped=2，377.902s)；提交 `d2b5ff8`（红测）与 `3499f16`（脚本/报告/文档）推送后 CI run `51996443062` 六矩阵（macOS/Ubuntu × Python 3.12/3.13/3.14）全部 success。

## 偏离规则

任何偏离必须记录在 `docs/DECISIONS.md` 与 `findings.md`；不得放宽安全/正确性/性能阈值；每步测试先行并全量回归。