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
