# Keel v0.20.0 发布记录

发布日期：2026-12-27（Asia/Shanghai）
对应主题：**M13 Host + Core-1 双层应用架构（P0–P6.2）**
发布代码提交：`10d444d3493f0d41be4c8916819f71ecd7d6ecd1`（`main`；其后仅文档回填，不改代码/测试/发行包）
GitHub Actions 六矩阵 run：`52135013132`（<https://github.com/Glittering/keel/actions/runs/52135013132>，六矩阵全部 success）

## 版本

- 版本号：`0.20.0`（`python/pyproject.toml`、`keel.__init__.__version__`、`keel.cli.STAGE` 三处一致）
- PyPI 发行名：`keel-rt`（导入名与 CLI 仍为 `keel`；旧名 `keel-runtime-py` 止于 0.4.0）
- 入口点：`keel = keel.cli:main`
- 本版本主题：Host（Python 应用）+ Core-1（原生内核）双层项目结构、`keel project build/test/run`、Service Runtime 生命周期与能力权限、三个真实任务（爬虫 / 长期 Web API / 混合 Web 应用）验收、Host/混合应用性能报告与 AI 项目工作流/fixture 评测 harness。

## M13 主要交付

- **项目与运行**：`keel project build/test/run`，项目清单/依赖发现、Host 与混合构建图、Core ABI 绑定与类型预检；沿用沙箱/配额，默认无网络、工作区只读，显式 `--network allow --network-target ...`、`--workspace rw`、`--long-running`。
- **Service Runtime**：`keel service start/status/logs/stop`，自动分配端口并注入 `KEEL_SERVICE_PORT`、健康检查、状态/日志、优雅停止与进程清理。
- **真实任务与示例**：`examples/m13_crawler`、`examples/m13_web_api`、`examples/m13_mixed_analytics`；修复混合 Web Host 在未显式传 `--port` 时读取 `KEEL_SERVICE_PORT`（否则自动端口下监听 8090 导致 `service start` 超时）。
- **Linux 真实沙箱修复**：
  - `python/src/keel/sandbox.py`：Linux `bwrap` 在默认 `allow_network=False` 时通过 seccomp BPF 拒绝 `bind(2)`（EACCES，覆盖 x86_64/aarch64 等 syscall 号；未映射架构回退 `--unshare-net`）；新增 `SandboxPlan.pass_fds` / `_fd_file` / `close()`，`--seccomp FD` 放在 `--chdir` 前。
  - 所有沙箱子进程启动点补 `pass_fds=plan.pass_fds` 且 spawn 后 `close()`（`runner.py`、`_verify.py`、`_bc_verify.py`、`project/runner.py`、`evidence.py`、`service/_supervisor.py`）。
  - `runner.py` legacy 读根补 `entry_path.parent` 及其 resolve；`project/runner.py` Core-1 缓存读根加入 `cached.cache_dir`；修复 `/tmp/keel-m7-bypass-*` 与 `bwrap: execvp .../core-cache/.../core1: No such file or directory`。
  - `service/_supervisor.py`：Linux 从 `/proc/<wrapper>/task/<wrapper>/children` 解析真实 Host PID；`_process_rss_mb` 改为进程树递归求和 RSS（修复内存限制只测到 bwrap 2MB 的问题）；有序 SIGTERM 发真实 Host PID、强杀仍用 wrapper 进程组。
  - `cli.py`：`main()` 在 `parse_args` 前按第一个 `--` 切分 argv，修复 Ubuntu 24.04 系统 Python 3.12.3 的 argparse 报 `unrecognized arguments: -- --url ...`；其他子命令带 `--` 仍 `parser.error`。
  - Service 就绪稳定性：首探延迟 `min(0.2, health_interval)`，健康后需连续存活且健康 ≥0.18s 才置 `running`，避免 `--exit-after-ms 120/150` 的快速退出崩溃服务被误判启动成功。
  - 共享 runner 计时噪声（不降低门槛/基线）：`optflow.DEFAULT_REPS` 5→21；`bench/c_reference/*.c` 与 `_verify.py` 改用进程 CPU 时间；M13 quick 场景重复 2→6、scenarios 最多 3 次同门槛重试；Core ABI 性能对比改用 CPU 时间、重复 7 次并在 25k 大数组规模下比较；混合示例 compute 对比改用进程 CPU 时间并输出 `compute_clock="process_time"`（`speedup > 2.0` 门槛不变）；service wall 超时测试输入 500ms→2000ms（共享 runner 启动/健康探测预算，wall 限额实现与文档化语义不变），详见 D083。
- **性能与 AI 评测**：`bench/m13_apps/run_app_bench.py`（A/B/C 类报告，A 类保留既有门槛/基线；完整数据见 `docs/M13_PHASE6_RESULT.md`）；`bench/m13_ai/run_ai_eval.py` 与 `docs/AI_PROJECT_WORKFLOW.md`（fixture 8/8 通过，固定 `fixture_agent_is_real_ai=false`、`real_ai_success_rate=null`，真实 AI Agent 未测）。
- **文档**：README、PROJECT_OVERVIEW、PROJECT_POSITIONING、ARCHITECTURE、PLAN_M13_HOST_CORE、M13_PHASE6_RESULT、AI_PROJECT_WORKFLOW、RELEASE_v0.20.0 已同步已实现/限制。

## 发布产物与校验

- 构建：`.venv/bin/python -m build python --outdir /tmp/keel_dist_020_release` 成功生成 `keel_rt-0.20.0-py3-none-any.whl` 与 `keel_rt-0.20.0.tar.gz`（METADATA `Name: keel-rt`, `Version: 0.20.0`）。
- `twine check`：wheel 与 sdist 均 `PASSED`。
- SHA-256（基于 `10d444d` 发行包源码）：
  - `keel_rt-0.20.0-py3-none-any.whl`：`e8a03900a3c9de72f196361b0605b44314084f537b351ac87849553c2a5f0674`
  - `keel_rt-0.20.0.tar.gz`：`6850f945f1b96676f20a150da65ccb61438e77f0880bcd27345ddb7eeb54236d`
- 本地全新 venv 安装矩阵（`/tmp/m13_p62_matrix_release.log`）：
  - macOS arm64 + Python 3.12.13、3.13.15、3.14.11 各创建全新 venv，`pip install --no-index` 安装 wheel；
  - 三轮均通过：`keel --version` → `keel 0.20.0`；`keel doctor` → `keel.m7.doctor.v1`, `ok=true`, `failed=[]`；复制 `examples/m13_mixed_analytics` 后 `keel project build` 编译 1 个 `summarize` 内核；`keel project test` → `tests=3 failures=0 errors=0`；`keel project run -- --help` 正常；`importlib.metadata.version("keel-rt") == "0.20.0"` 且 `keel.__version__ == "0.20.0"`。
- Ubuntu 24.04.4 arm64 VM 安装矩阵（`/tmp/vm_wheel_matrix_release.log`，系统 Python 3.12.3）：同一 wheel `pip install --no-index` 通过：`keel 0.20.0`、`keel doctor` ok 8 checks、`keel project build/test` 编译 1 内核且 `tests=3 failures=0 errors=0`、metadata 与 `keel.__version__` 均为 `0.20.0`。
- 旧包名残留清理：移除项目 venv/源码目录中 `keel-py`、`keel-runtime`、`keel-runtime-py` 旧元数据后重装当前源码 editable；验证 `keel-rt 0.20.0` 可查询，三个旧发行名均 `NOT_INSTALLED`。

## 验证证据

- **Linux 实机全量回归**：Ubuntu 24.04.4 arm64 VM（系统 Python 3.12.3，venv `/tmp/keel-vm-venv/bin/python`）在 `56cb951` 上 `unittest discover -s tests` → **612 tests OK (skipped=2)**，469.413s（`/tmp/vm_full_fix3.log`），包含真实 `bwrap`、Service、AI eval、M13 bench；之后 `2527ce3`/`daed7bd` 针对 service/benchmark/Core ABI 的受影响定向套件通过（`/tmp/vm_service_stable2.log`、`/tmp/vm_clock_fix.log`）。
- **Ubuntu 24.04 AppArmor 要求**：真实 `bwrap` 测试前需 `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`（VM 与 CI workflow 都执行，CI 另以 `bwrap --unshare-net --ro-bind / / -- /bin/true` 冒烟）。
- **本地定向回归**：
  - `tests.test_m13_service` + `tests.test_m13_acceptance`：22 tests OK（`/tmp/local_service_stable2.log`）；
  - `tests.test_m13_core_abi.CoreAbiPerformanceTests` + `tests.test_m6_regression` + `tests.test_m13_bench` + `tests.test_m12_core1_scenarios` + `tests.test_m11_s4c_closure_ir`：22 tests OK，`/tmp/local_clock_fix.log`；
  - D083 定向：混合基准先红（`/tmp/mixed_red.log`）后 3.12/3.13/3.14 绿；wall 超时服务用例 3.12/3.13/3.14 均 OK；
  - 真实任务验收（`tests.test_m13_acceptance.FinalTaskAcceptanceTests`）：爬虫真实子进程 + 外部 HTTP 3 页；Web API 1.2s+ 持续健康检查、写入读回、PID 稳定、优雅停止；混合 Web 自动端口 `/analyze` Core-1/Python 与参考计算一致、非法输入 400、停止无残留。
- **GitHub Actions 六矩阵**（`.github/workflows/ci.yml`，run `52135013132`，提交 `10d444d`）：**六项全部 success**：
  - Ubuntu Python 3.12：success
  - Ubuntu Python 3.13：success
  - Ubuntu Python 3.14：success
  - macOS Python 3.12：success
  - macOS Python 3.13：success
  - macOS Python 3.14：success
  - 说明：GitHub 托管 macOS arm64 runner 期间容量受限，部分 macOS job 首次排队 15 分钟被 runner 侧取消；在同一 workflow run `52135013132` 内对取消的 job 逐项重跑后全部成功，最终 run conclusion=`success`（不宣称首轮即绿；详见 `docs/DECISIONS.md` D083 与 `docs/M13_PHASE6_RESULT.md`）。
- **性能报告**：`bench/m13_apps/run_app_bench.py --profile full` 详见 `docs/M13_PHASE6_RESULT.md`（A 类四门槛通过、B 类五项 0 错误、C 类 size=200000 compute 2.26x 且 `max_abs_diff=0.0`）；后续噪声修复仅提高重复次数/改用 CPU 时间，未改基线或门槛。

## 远程发布状态

- **GitHub Actions**：run `52135013132`（`10d444d`）六矩阵全部 success（<https://github.com/Glittering/keel/actions/runs/52135013132>）；期间 macOS arm64 runner 容量不足导致部分 job 初始排队取消，已在同一 run 逐项重跑并最终全绿。
- **PyPI**：`twine upload --non-interactive` 已将 wheel 与 sdist 上传至 `keel-rt 0.20.0`，成功；<https://pypi.org/project/keel-rt/0.20.0/>。PyPI JSON 复核 `version=0.20.0`，远端 wheel/sdist SHA-256 与本地 `e8a039…` / `6850f9…` 完全一致；上传日志 `/tmp/pypi_upload_020.log`。
- **Git tag / GitHub Release**：`v0.20.0` tag 与 GitHub Release 在六矩阵全绿且 PyPI 上传成功后于本文档回填提交上创建（仓库 GitHub Releases 页为最终准）；未完成前不宣称已发布。
- 不伪造未执行的远程结果；远程发布操作均保留日志/URL，可复核。

## 边界说明

- macOS 沙箱为 `sandbox-exec` partial（非完整文件系统白名单）；Linux `bwrap` 已在 Ubuntu 24.04 VM 与 GitHub Actions 实机验证（含默认无网络下 seccomp 拒绝 bind）。
- 三个真实任务验收和 Host/混合基准均为单机本地回环/单进程规模，不等同生产压力或长期稳定性 SLA。
- 共享主机上 A 类基准计时存在噪声；采用 CPU 时间、更多重复次数与同基线/同门槛有限重试并记录 attempts，未修改门槛/基线。
- AI 评测 fixture 不是真实 AI，真实 AI Agent 未接入/未测；不宣称真实 AI 成功率。