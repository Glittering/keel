# M13 Phase 4 验收记录

## 审计结论（P4.1 实施前）

现有 Batch 路径（`keel run`、`keel project run --long-running`）由父进程同步前台 `_wait_with_limits` 等待目标进程结束，完成后收集临时目录 stdout/stderr；没有后台状态记录、生命周期管理、健康检查、日志轮转、崩溃重启或服务端口管理能力。因此长驻服务必须由独立 Service Runtime 承载，不能把 Batch 路径硬改成 daemon。P4.1 新增独立 `keel.service` 包与 CLI，保留 Batch 原有路径与兼容行为。

## P4.1 独立 Service Runtime 生命周期管理（已完成）

- **红测**：先提交 `tests/test_m13_service.py`（`c53aa89 test(m13-p4.1): Service Runtime 生命周期管理黑盒红测`），在功能未实现时运行 11 项测试，10 项因 CLI 无 `service` 命令失败（`/tmp/m13_p41_red.log`）；实现后全部通过。
- **新增模块**：
  - `python/src/keel/service/errors.py`：`ServiceError(code, message, hint)`；
  - `python/src/keel/service/state.py`：原子 JSON 写入（临时文件 + fsync + replace）与 UTC 时间；
  - `python/src/keel/service/health.py`：`resolve_health_spec`（`{port}` 占位符解析）、`probe_health`（HTTP 2xx / TCP connect / 可配置命令 exit 0）；
  - `python/src/keel/service/runtime.py`：项目发现/构建、服务名校验、端口自动分配与占用预检、spec/state 持久化、启动/停止/重启/状态/日志/健康入口；
  - `python/src/keel/service/_supervisor.py`：独立会话后台监督进程，启动 Host 子进程（复用 Batch 等价 `build_sandbox`、默认 network deny / workspace ro，可显式 `--network allow` / `--workspace rw` 并在 state/spec 记录）、捕获 stdout/stderr 并做有界大小轮转、周期健康探测、崩溃识别与 on-failure 有界自动重启、SIGTERM 优雅停止（超时 SIGKILL 进程组）；
  - `examples/m13_service_app/`：真实 HTTP 服务 fixture（`/health`、`/echo`、`/log`、`/crash`、`--exit-after-ms/--exit-code`，监听端口读取 `KEEL_SERVICE_PORT`，同名 `keel.json` + 空依赖清单）；
  - `examples/m13_web_api/host/main.py`：`--port` 未指定时默认读取 `KEEL_SERVICE_PORT`（否则保持原 8080），兼容 Service Runtime 注入端口且不破坏原示例测试；
  - `python/src/keel/cli.py`：新增 `keel service start/status/stop/restart/logs/health` 子命令。
- **CLI 契约（红测冻结）**：
  - `keel service start DIR [--name NAME] [--port PORT|0] [--network deny|allow] [--workspace ro|rw] [--health-url URL] [--health-tcp HOST:PORT] [--health-command CMD] [--health-interval-ms] [--start-timeout-ms] [--graceful-timeout-ms] [--restart-policy never|on-failure] [--max-restarts N] [--log-max-bytes N] [--log-backups N] [--json] [-- <host args>]`；
  - `stop DIR [--name] [--timeout-ms] [--json]`（优雅 SIGTERM，监督进程内转发子进程组 SIGTERM 并等待 graceful timeout 后 SIGKILL；CLI 侧还有超时强制清理兜底）；
  - `restart DIR [--name] [--json]`（读取 spec 停止后重新启动，重新分配自动端口并重置 restart_count）；
  - `status`、`logs --lines N`、`health`；
  - 服务状态目录：`<project>/.keel/services/<name>/`，含 `spec.json`、`state.json`、`service.log` 与轮转备份 `service.log.1..N`、子进程临时目录 `tmp/`。
- **state.json 字段**（schema `keel.m13.service.v1`）：`name`、`status`（starting/running/restarting/stopping/stopped/crashed）、`pid`（服务子进程 PID）、`supervisor_pid`、`port`、`started_at`、`updated_at`、`exit_code`、`restart_count`、`restart_policy`、`max_restarts`、`graceful_timeout_ms`、`log_path`、`log_max_bytes`、`log_backups`、`healthcheck`（解析后的目标）、`health`（最近一次探测结果）、`capabilities`（network/workspace）、`stop_reason`、`version`；
- **错误码**：`service.invalid_name`、`service.invalid_option`、`service.invalid_port`、`service.not_found`、`service.already_running`、`service.port_conflict`、`service.start_failed`、`service.start_timeout`、`service.no_host`、`service.no_healthcheck`、`service.stop_failed`。CLI 错误输出 `code: message` + `改法: ...` 到 stderr，返回 2，无 traceback。
- **实现要点与证据**：
  - 就绪状态门控：配置健康检查时，子进程启动/自动重启后状态先为 `starting`/`restarting`，首次健康探测通过后才写 `running`；初次实现曾出现自动重启刚写入 running、端口尚未监听的竞态（`/tmp/m13_p41_run1.log` 失败），已通过纠正状态语义修复，未修改测试门槛；
  - 信号继承屏蔽：监督进程与 fixture 均在入口 `pthread_sigmask(SIG_UNBLOCK, {SIGTERM, SIGINT})` 并安装处理器，保证在当前代理环境中 SIGTERM 能到达并优雅停止；
  - 日志线程通过管道读取子进程输出，单个文件超限前轮转，备份数有上限，oversize chunk 截断到上限内；`logs` 命令按最旧备份到当前日志顺序合并取尾 `--lines` 行；
  - 端口管理：`--port 0` 自动绑定回环空闲端口并注入 `KEEL_SERVICE_PORT`；显式端口启动前 bind 预检冲突返回 `service.port_conflict`；端口记录在 state；
  - 自动重启：仅 `on-failure` 且非零退出码且 `restart_count < max_restarts` 时重启；达到上限或 `never` 时记录 `crashed` + `exit_code`，监督进程退出；
  - 启动失败返回 `service.start_failed` 并附带日志末尾摘要供定位；崩溃循环启动失败后 state 保留 `crashed`/`exit_code` 且无残留监督进程。
- **测试结果**：
  - `PYTHONPATH=python/src .venv/bin/python -m unittest tests.test_m13_service -v`：**11 tests OK**（11.918s，`/tmp/m13_p41_run2.log`），覆盖：启动/状态/健康/真实 HTTP 多请求/优雅停止/幂等 stop/日志生命周期事件；默认最小权限（network deny）下监听失败且状态为 crashed exit 2；端口冲突明确报错；`/crash` 触发退出码 9 记录+日志；崩溃循环启动失败清理；on-failure 两次自动重启+上限耗尽；日志采集与 1024 字节/2 备份有界轮转；TCP 与命令健康检查及未配置提示；非法服务名/不存在/already_running；手动 restart 新 PID 且健康；Batch `project run` 不创建 service 状态。
  - M13 回归：`tests.test_m13_core_abi tests.test_m13_project tests.test_m13_host_apps tests.test_m13_service`：**76 tests OK**（32.837s，`/tmp/m13_p41_m13_reg.log`）。
  - 旧路径回归 9 模块：**79 tests OK**（38.769s，`/tmp/m13_p41_old_reg.log`）。
  - 示例自身测试：`m13_crawler` 2、`m13_web_api` 3、`m13_mixed_analytics` 3，全部通过。
- **限制/待办**：
  - 健康命令在监督进程环境直接执行（非沙箱内），且监督进程自身不受 Batch 沙箱限制；P4.2 能力权限模型需明确其权限边界并补充平台隔离测试；
  - `keel run --long-running` / `keel project run --long-running` 为兼容 M10 旧测试仍保留，不具备 Service Runtime 的 state/日志/健康/重启管理；测试确认 Batch 路径不会创建 `.keel/services` 状态；Service Runtime 是受管长驻服务的唯一生命周期入口；
  - 服务无 TLS/鉴权/持久化（示例与 Runtime 基础能力范围）；Linux `.so`/`bwrap` 尚未实机验证；
  - 长稳、重启循环、孤儿进程清理、内存限制、端口占用后重启等留待 P4.3 专项覆盖；能力白名单（读写路径/网络目标/监听端口/子进程）留待 P4.2。

## P4.2 能力权限模型与平台隔离测试（已完成）

- **红测**：先提交 `tests/test_m13_capabilities.py`（`c60cec1 test(m13-p4.2): 能力权限模型与真实隔离红测`），8 项测试覆盖 Policy 能力默认/校验、macOS/旧 profile 兼容、macOS/Linux `build_sandbox` argv、真实 macOS 路径读写隔离、默认拒绝子进程与显式允许、真实网络 deny/allow、Service 端口白名单/冲突、Service 网络目标准入与能力记录。红测阶段在功能未实现时失败（`/tmp/m13_p42_red.log`）；实现后 8 项全部通过（`/tmp/m13_p42_run4.log`，3.041s）。
- **实现内容**：
  - `python/src/keel/policy.py`：`Policy` 新增 `read_paths`、`write_paths`、`network_targets`、`ports`、`subprocess`、`dependency_sources` 字段与校验；默认 `read_paths=()`、`write_paths=()`、`network_targets=()`、`ports=()`、`subprocess=deny`、`dependency_sources=("local",)`；保留旧 `to_dict()` 形状兼容既有报告/测试，新增 `capabilities_dict()` 返回完整能力字段；`with_quota()`/`with_permissions()` 保留新字段。
  - `python/src/keel/sandbox.py`：`macos_profile` 新增 `read_paths/write_paths/read_deny_roots/allow_subprocess`，默认参数保持旧 M1 profile 字符串兼容；`build_sandbox` 新增 `read_paths/write_paths/allow_subprocess`，默认参数保持旧 argv 兼容；Linux 新增 restricted `bwrap` argv 构造（`--tmpfs /` + `--ro-bind` 可读根白名单 + `--bind` 可写白名单 + `--proc`/`--dev` + `--unshare-net`）。
  - `python/src/keel/{runner.py,project/runner.py}`：调用 `build_sandbox` 时传入策略能力字段，Batch `keel run`/`keel project run` 默认最小权限生效。
  - `python/src/keel/cli.py`：新增能力参数 `--allow-read`、`--allow-write`、`--subprocess deny|allow`、`--allow-port`、`--network-target`，接入 `run/build/optimize` 配额参数入口、`project run/test`、`service start`；`service start` 额外支持 `--dependency-source`。
  - `python/src/keel/service/runtime.py` 与 `_supervisor.py`：`service start` 校验并记录完整能力字段到 `spec.json`/`state.json`；`--allow-port` 非空时只允许白名单端口（`--port 0` 从白名单选空闲端口；指定非白名单端口报 `service.port_not_allowed`；白名单均占用/指定占用报 `service.port_conflict`）；`--network-target` 必须同时 `--network allow`，健康检查目标 host 不在白名单报 `service.network_target_not_allowed`（回环 `127.0.0.1`/`localhost`/`::1` 互认）；`restart` 沿用 spec 能力字段。
- **平台实测与实现折中（必须如实看待）**：
  - **macOS `sandbox-exec` 过滤式读规则限制**：本机 Darwin arm64 `/usr/bin/sandbox-exec` 上直接使用过滤式 `(allow file-read* (subpath ...))` 会 SIGABRT（实验见 `(allow file-read* (subpath ...))` 与 `file-read-data` 过滤式 allow 均崩溃），而 `(deny file-read* (subpath "/"))` 会导致 Python/exec 无法启动。因此 restricted `read_paths` 实现为：保留宽泛 `(allow file-read*)` 基础，随后对 workspace 父目录 `(deny file-read* (subpath ...))`，再对精确能力根（运行时根 + Keel 源码包根目录 `python/src`（editable/source 安装运行 `python -m keel...` 必需）+ workspace + writable_dir + 显式读写路径，含 resolve 路径）逐条 `(allow file-read* (subpath ...))`；并为被拒绝祖先目录内的允许根补充 `(allow file-read-metadata (literal <ancestor>))` 仅用于路径穿越。
  - **隔离范围声明**：该 macOS 实现**不是完整文件系统白名单**，不能宣称等同于“仅允许读白名单目录”。真实测试验证的是 workspace 父目录树内 secret sibling 读取/写入被拒、允许的额外读写路径可访问、默认项目运行拒绝额外读路径和写入项目目录；workspace 父目录树之外的其他系统路径仍受宽泛基础读规则影响。该限制源于当前 macOS `sandbox-exec` 平台行为，不是测试门槛降低，已在 `sandbox.py`/`policy.py` 与本文档明确标注。
  - **路径穿越回归修复**：首次实现 restricted read 后旧 9 模块回归中 `tests.test_m5_cli_surface.test_run_summary_is_compact_and_verbose_has_details` 失败（`/tmp/m13_p42_old_reg.log`）：workspace 位于仓库内，被拒绝的仓库父目录同时是 `.venv` 祖先目录，Python 启动时对 `.venv/bin/` 的 realpath/元数据访问报 `Operation not permitted`。修复为对被拒绝祖先目录补充 literal metadata 允许（只允许遍历/元数据，不放开文件内容读取），修复后该回归通过（`/tmp/m13_p42_old_reg2.log`）；未修改旧测试门槛。
  - **子进程限制**：macOS restricted profile 使用 `(deny process-fork)`（保留启动解释器所需的 `(allow process-exec)`）；真实测试验证默认 `subprocess.run` 触发 `PermissionError`，显式 `--subprocess allow` 成功运行子进程。Linux 上 `allow_subprocess=False` 目前仅设置 warning，不宣称内核级强制。
  - **网络与端口**：macOS 真实测试验证默认网络拒绝、`--network allow --network-target 127.0.0.1` 成功请求本地 HTTP；端口白名单与网络目标白名单为 **Service Runtime 运行时准入 + 状态记录**，macOS `sandbox-exec` 无端口/细粒度目标内核过滤，不宣称等价隔离。
  - **Linux `bwrap`**：本机 macOS 无 `bwrap`，Linux restricted `bwrap` argv 仅通过单元测试断言（`--unshare-net`、`--tmpfs /`、不含 `--ro-bind / /`、包含 workspace/write pair）；**Linux 实机隔离测试未执行/未验证**，不伪造结果，待有 `bwrap` 的 Linux 环境安装后实测。
  - **依赖来源**：`dependency_sources` 目前仅做 Policy 枚举校验与 Service spec/state 记录（`local` 默认，支持 `pypi/git/url` 枚举）；Keel 自身不下载/安装依赖，未实现来源下载隔离。
- **测试结果**：
  - `PYTHONPATH=python/src .venv/bin/python -m unittest tests.test_m13_capabilities -v`：**8 tests OK**（3.041s，`/tmp/m13_p42_run4.log`）。
  - M13 回归（core_abi/project/host_apps/service/capabilities）：**84 tests OK**（34.969s，`/tmp/m13_p42_m13_reg2.log`）。
  - 旧 9 模块回归（m10_permissions/m12_core_cli/m12_core1_array_boundary/m5_cli_surface/m9_core_cli/m9_core_data/m9_core_ir/m9_core_native/m9_core_types）：**79 tests OK**（37.108s，`/tmp/m13_p42_old_reg2.log`）。
  - `tests.test_policy_sandbox`：**12 tests OK**（`/tmp/m13_p42_policy_reg.log`）。
- **CI 与后续**：现有 `.github/workflows/ci.yml` 的六矩阵（macOS/Ubuntu × Python 3.12/3.13/3.14）`python -m unittest discover -s tests` 已自动发现并运行 `tests.test_m13_capabilities`（macOS runner 执行真实 sandbox 测试；Linux runner 仅执行平台无关断言，macOS 真实分支会 Skip；Linux bwrap 实机能力测试尚未实现，故未新增独立作业以免伪造覆盖）；CI 实际运行结果待推送后由远端流水线验证。P4.3 继续做 Batch 全回归、长稳/崩溃/重启循环/内存限制/孤儿清理与 Phase 4 出口门。

## P4.3 Batch 回归与长稳/崩溃测试（已完成）

- **红测**：先提交 `tests/test_m13_service.py` 新增 6 项（提交 `9f93b3c test(m13-p4.3): 服务长稳、资源限制、端口恢复与孤儿清理红测`），在实现前运行：壁钟限制/内存限制因 CLI 无 `--wall-ms`/`--mem-mb` 失败、supervisor 被 SIGKILL 后子进程仍存活失败（`/tmp/m13_p43_red.log`）；连续请求、重启循环有界、端口占用恢复 3 项作为回归用例通过。端口恢复用例初版在关闭监听 socket 后立即重启，受 macOS 端口短暂不可绑定影响误报冲突，已改为等待端口可绑定后再重启（保留“占用时报 `service.port_conflict` + 释放后恢复”断言，不降低门槛），单测通过（`/tmp/m13_p43_red_port.log`）。
- **实现内容**：
  - `python/src/keel/cli.py` / `python/src/keel/service/runtime.py`：`service start` 新增可选资源限制 `--wall-ms`（壁钟超限停止）与 `--mem-mb`（RSS 超限停止），非法值（<=0）报 `service.invalid_option`；写入 `spec.json`/`state.json`（`wall_ms`、`mem_mb`、`peak_rss_mb`），`restart` 沿用。
  - `python/src/keel/service/_supervisor.py`：循环中检查壁钟上限（SIGTERM 优雅停止，超时 SIGKILL）与内存上限（每 0.1s 用 `ps -o rss=` 采样当前服务进程 RSS，超过即 SIGKILL 进程组）；触发限制后记录 `status=stopped`、`stop_reason=limit_exceeded:wall|mem`、退出码并退出监督进程，不再自动重启；保留 `peak_rss_mb` 最近峰值记录。
  - `python/src/keel/service/_watchdog.py`（新增）：父进程死亡看门狗。supervisor 创建 pipe，把读端 fd 传给独立 watchdog 进程并传入 Host 进程组 pid；正常/终态退出时 supervisor 写 `q` 关闭 pipe，watchdog 退出；supervisor 被 SIGKILL/异常崩溃导致 pipe EOF 时，watchdog 对 Host 进程组发 SIGKILL，避免孤儿服务残留。Host `pid` 语义不变（仍为状态文件内的服务进程 pid）。
  - `python/src/keel/service/runtime.py`：`stop_service` 在 supervisor 与 Host 均不存在但状态仍非终态时恢复写入 `status=stopped`、`exit_code=-9`、`stop_reason=supervisor_lost`，避免 state 永久卡在 running。
  - `examples/m13_service_app/host/main.py`：新增 `GET /allocate?mb=N` 测试端点（分配并触碰驻留 N MiB 并持有，用于内存限制真实测试）。
- **覆盖场景与结果**：
  - 连续请求稳定性：30 次 `/echo`（间隔 40ms）全部 200、pid 不变、健康检查正常、`restart_count=0`，stop 后进程退出。
  - 重启循环有界：`on-failure --max-restarts 3` 且 Host 120ms 后 exit 7，state `crashed/exit_code=7/restart_count=3`，服务日志 `listening` 恰好 4 次（初次+3 重启），supervisor 退出无残留。
  - 壁钟限制：`--wall-ms 500` 启动健康服务，超限后 `status=stopped`、`stop_reason=limit_exceeded:wall`，Host 与 supervisor 均退出；`--wall-ms 0 --mem-mb -1` 清晰报 `service.invalid_option` 无 traceback。
  - 内存限制：`--mem-mb 96` 启动，调用 `/allocate?mb=160` 触发 `status=stopped`、`stop_reason=limit_exceeded:mem`，Host 与 supervisor 均退出。
  - 端口占用后重启：显式端口启动→停止→外部监听占用端口→`restart` 返回 2 且 stderr 含 `service.port_conflict` 无 traceback、state 保持 `stopped`→释放端口后 `restart` 成功、同端口新 pid 健康。
  - 孤儿清理：对 supervisor 发 SIGKILL，watchdog 在 4s 内杀掉 Host 进程组，Host 不存活；随后 `service stop` 返回 `status=stopped`、`stop_reason=supervisor_lost`。
- **测试与回归证据**：
  - `tests.test_m13_service`：**17 tests OK**（20.277s，`/tmp/m13_p43_service1.log`）。
  - M13 全回归（core_abi/project/host_apps/service/capabilities）：**90 tests OK**（42.671s，`/tmp/m13_p43_m13_reg.log`）。
  - 旧 9 模块回归：**79 tests OK**（38.114s，`/tmp/m13_p43_old_reg.log`）。
  - Batch 权限/配额/隔离/run 回归 8 模块（policy_sandbox/quotas/isolation/kernel_guard/m10_permissions/run_basic/m5_cli_surface/m2_integration）：**60 tests OK**（24.460s，`/tmp/m13_p43_batch_reg.log`）。
  - CI 基准门禁：`PYTHON=.venv/bin/python KEEL_BENCH_OUT=/tmp/m13_p43_bench.json bash bench/run_ci.sh` 通过（`/tmp/m13_p43_bench.log`）：5/5 编译覆盖率 100%，回退率 0%，几何平均 vs Python 25.29x、vs C 1.54x，冷启动中位数 152ms→热启动 49ms。
  - 测试后进程检查：无残留 `keel.service._supervisor` / `keel.service._watchdog` / `m13_service_app` 进程。
  - 回归中补充修复：M13 全回归曾出现端口恢复用例偶发 `service.port_conflict`（`/tmp/m13_p51_m13_reg.log`），根因是停止后的服务端口仍有 `TIME_WAIT`，而 `_check_port_available` 未设置 `SO_REUSEADDR`，将已释放端口误判为占用；已为探测/自动分配 socket 设置 `SO_REUSEADDR`（活动监听仍会报冲突，实测 `bind` 仍返回 EADDRINUSE），测试等待端口可绑定时也使用 `SO_REUSEADDR` 并断言成功；修复后 `tests.test_m13_service` 17 tests OK（18.617s，`/tmp/m13_p43_service_fix.log`）。
- **限制说明**：
  - `--mem-mb` 是监督进程周期采样（约 0.1s）后 SIGKILL，不是内核 RLIMIT 硬限制，采样间隙内可能有短暂超调；`--wall-ms` 按当前 Host 进程实例从启动起的壁钟计算，重启后重新计时；触发任一限制直接终态 `stopped`，不触发 on-failure 自动重启。
  - `_watchdog.py` 与 supervisor 同属控制面，运行在 Batch 沙箱之外；若 watchdog 自身被外部强杀则失去父死保护；暂未记录 watchdog pid 到 state。
  - 长稳测试当前为本地约 1.2s/30 次连续请求级别的短时长验证，未做小时/天级浸泡测试；CI 远端真实流水线仍待推送后验证。Phase 4 出口门（P4.1+P4.2+P4.3 验收与回归/基准通过）已满足，可进入 Phase 5。
