# Keel v0.20.0 发布记录

发布日期：2026-12-27（Asia/Shanghai）
对应主题：**M13 Host + Core-1 双层应用架构（P0–P6.2）**
发布分支：`main`（本地提交；远程 CI / PyPI / GitHub Release 状态见文末“远程发布状态”）

## 版本

- 版本号：`0.20.0`（`python/pyproject.toml`、`keel.__init__.__version__`、`keel.cli.STAGE` 三处一致）
- PyPI 发行名：`keel-rt`（导入名与 CLI 仍为 `keel`；旧名 `keel-runtime-py` 止于 0.4.0）
- 入口点：`keel = keel.cli:main`
- 本版本主题：Host（Python 应用）+ Core-1（原生内核）双层项目结构、`keel project build/test/run`、Service Runtime 生命周期与能力权限、三个真实任务（爬虫 / 长期 Web API / 混合 Web 应用）验收、Host/混合应用性能报告与 AI 项目工作流/fixture 评测 harness。

## M13 主要交付

- **项目与运行**：`keel project build/test/run`，项目清单/依赖发现、Host 与混合构建图、Core ABI 绑定与类型预检；沿用沙箱/配额，默认无网络、工作区只读，显式 `--network allow --network-target ...`、`--workspace rw`、`--long-running`。
- **Service Runtime**：`keel service start/status/logs/stop`，自动分配端口并注入 `KEEL_SERVICE_PORT`、健康检查、状态/日志、优雅停止与进程清理。
- **真实任务与示例**：`examples/m13_crawler`、`examples/m13_web_api`、`examples/m13_mixed_analytics`；修复混合 Web Host 在未显式传 `--port` 时读取 `KEEL_SERVICE_PORT`（否则自动端口下监听 8090 导致 `service start` 超时）。
- **性能与 AI 评测**：`bench/m13_apps/run_app_bench.py`（A/B/C 类报告，A 类保留既有门槛/基线；完整数据见 `docs/M13_PHASE6_RESULT.md`）；`bench/m13_ai/run_ai_eval.py` 与 `docs/AI_PROJECT_WORKFLOW.md`（fixture 8/8 通过，固定 `fixture_agent_is_real_ai=false`、`real_ai_success_rate=null`，真实 AI Agent 未测）。
- **文档**：README、PROJECT_OVERVIEW、PROJECT_POSITIONING、ARCHITECTURE、PLAN_M13_HOST_CORE、M13_PHASE6_RESULT、AI_PROJECT_WORKFLOW 已同步已实现/限制。

## 发布产物与校验

- 构建：`.venv/bin/python -m build python --outdir /tmp/keel_dist_020` 成功生成 `keel_rt-0.20.0-py3-none-any.whl` 与 `keel_rt-0.20.0.tar.gz`（METADATA `Name: keel-rt`, `Version: 0.20.0`）。
- `twine check`：wheel 与 sdist 均 `PASSED`。
- SHA-256：
  - `keel_rt-0.20.0-py3-none-any.whl`：`8314af4376a68b89bdb20bf153659700962eb0b01599bfb36dbd842aab05dad1`
  - `keel_rt-0.20.0.tar.gz`：`814b6276b6f866387e812dbed7876a2e121bb495dbdf55bfafbc414f8e22e4a3`
- 本地全新 venv 安装矩阵（`/tmp/m13_p62_matrix2.log`）：
  - macOS arm64 + Python 3.12.13、3.13.15、3.14.7 各创建全新 venv，`pip install --no-index` 安装 wheel；
  - 三轮均通过：`keel --version` → `keel 0.20.0`；`keel doctor` → `keel.m7.doctor.v1`, `ok=true`, `failed=[]`；复制 `examples/m13_mixed_analytics` 后 `keel project build` 编译 1 个 `summarize` 内核；`keel project test` → `tests=3 failures=0 errors=0`；`keel project run -- --help` 正常；`importlib.metadata.version("keel-rt") == "0.20.0"` 且 `keel.__version__ == "0.20.0"`。
- 旧包名残留清理：移除项目 venv/源码目录中 `keel-py`、`keel-runtime`、`keel-runtime-py` 旧元数据后重装当前源码 editable；验证 `keel-rt 0.20.0` 可查询，三个旧发行名均 `NOT_INSTALLED`。
- 本地覆盖范围限制：Linux `bwrap`/Ubuntu 安装未在本机执行；六矩阵 CI 目标保持在 `.github/workflows/ci.yml`（macOS/Ubuntu × Python 3.12/3.13/3.14），远程结果见下文。

## 本地验证

- 真实任务验收：`PYTHONPATH=python/src .venv/bin/python -m unittest tests.test_m13_acceptance.FinalTaskAcceptanceTests -v` → 3 tests OK（8.918s，`/tmp/m13_p62_tasks.log`）：爬虫真实子进程 + 外部 HTTP 3 页；Web API 1.2s+ 持续健康检查、写入读回、PID 稳定、优雅停止；混合 Web 自动端口 `/analyze` Core-1/Python 与参考计算一致、非法输入 400、停止无残留。
- 验收全套：`PYTHONPATH=python/src .venv/bin/python -m unittest tests.test_m13_acceptance -v` → 5 tests OK（`/tmp/m13_p62_accept.log`）。
- 全量回归：`PYTHONPATH=python/src .venv/bin/python -m unittest discover -s tests -v` → **614 tests OK (skipped=2)**，510.446s（`/tmp/m13_p62_full2.log`）。首轮全量曾暴露 12 项旧 warm-cache/AOT 用例 `dlopen ... blocked by sandbox`（`/tmp/m13_p62_full.log`），已通过 `runner._sandbox_read_paths` 仅追加 Keel 已验证缓存/AOT 目录只读根修复；定向复跑 65 tests OK（`/tmp/m13_p62_rerun12.log`），隔离权限未放宽。
- 性能报告：`bench/m13_apps/run_app_bench.py --profile full` 详见 `docs/M13_PHASE6_RESULT.md`（A 类四门槛首次通过、B 类五项 0 错误、C 类 size=200000 compute 2.26x 且 `max_abs_diff=0.0`）。

## 远程发布状态

- GitHub Actions 六矩阵：待推送 GitHub 后回填实际 run id 与结论（本地可跑安装矩阵已通过）
- PyPI / GitHub Release：待代码推送并完成 CI 后执行/记录；未完成前不宣称已发布
- 不伪造未执行的远程结果；若远程上传/标签失败，wheel/sdist 与本地矩阵验证仍可按上述路径复现。

## 边界说明

- macOS 沙箱为 `sandbox-exec` partial（非完整文件系统白名单）；Linux `bwrap` 隔离尚未在本轮 M13 修订上实机验证。
- 三个真实任务验收和 Host/混合基准均为单机本地回环/单进程规模，不等同生产压力或长期稳定性 SLA。
- 共享主机上 A 类基准计时存在噪声；`bench/m13_apps` 仅按同一基线/同一门槛有限重试并记录 attempts，未修改门槛/基线。
- AI 评测 fixture 不是真实 AI，真实 AI Agent 未接入/未测；不宣称真实 AI 成功率。
