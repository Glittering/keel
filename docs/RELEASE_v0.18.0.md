# Keel v0.18.0 发布记录

> 本文档由 v0.18.0 发布流程维护：先记录本地构建与冒烟证据，推送发布提交后再将 GitHub Actions / tag / PyPI / GitHub Release 的实机结果更新为实际值。

## 版本

- 版本号：`0.18.0`（`python/pyproject.toml`、`keel.__init__.__version__`、`keel.cli.STAGE` 三处一致）
- PyPI 发行名：`keel-rt`（导入名与 CLI 仍为 `keel`）
- 入口点：`keel = keel.cli:main`

## 本地发布产物验证

- `python -m build python`：成功生成 `keel_rt-0.18.0-py3-none-any.whl` 与 `keel_rt-0.18.0.tar.gz`
- 元数据：wheel `METADATA` Name=`keel-rt`、Version=`0.18.0`，`entry_points.txt` 含 `keel = keel.cli:main`
- `twine check`：wheel 与 sdist 均通过
- 全新 venv 安装 wheel（`--no-index --no-deps`）：
  - `keel --version` 输出 `keel 0.18.0`
  - `keel doctor` 返回 `keel.m7.doctor.v1`、`ok=true`
  - 纯 Python 冒烟脚本 `keel build` 输出“已加速”，`keel run` 输出与纯 Python 一致（`40000.000`）
- 本地基线门禁（`/tmp/keel_m8_s8_bench_check.log`、`/tmp/keel_m8_s8_workloads_check.log`）：
  - `bench/baseline.json`：5/5 编译，100% 覆盖，`门禁：通过`
  - `bench/workloads/baseline.json`：8/8 编译（100%），热几何 2.96x，内核 25.83x，`门禁：通过`

## GitHub Actions

- 历史基线（S2）：run `51825809597`，macOS/Ubuntu × Python 3.12/3.13/3.14 六矩阵全部 success。
- v0.18.0 发布提交的六矩阵实机 run：结果由推送后的文档提交更新为实际 run id 与六个任务状态。

## PyPI / tag / GitHub Release

- git tag `v0.18.0` 与 GitHub Release：待发布提交推送后创建并记录实际 URL/状态。
- PyPI `keel-rt 0.18.0`：待发布提交推送后上传并记录实际结果。
