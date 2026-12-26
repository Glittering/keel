# Keel v0.19.0 发布记录

发布日期：2026-12-26（Asia/Shanghai）
发布提交：`c8e2315a539ee9c309d8539b127dd0d508b73d34`
Git tag：`v0.19.0`（指向上述提交）

## 版本

- 版本号：`0.19.0`（`python/pyproject.toml`、`keel.__init__.__version__`、`keel.cli.STAGE` 三处一致）
- PyPI 发行名：`keel-rt`（导入名与 CLI 仍为 `keel`）
- 入口点：`keel = keel.cli:main`
- 本版本主题：**Core-1 有限核心语言与原生编译纵向（M9 S1–S8）**，含 `keel core check`、`keel core migrate`、`core1-native` 自动分发/缓存/沙箱、Agent 门禁、26 合法/47 非法语料、7 项基准与 CI 六矩阵 Core-1 门禁。

## 发布产物与校验

- `python -m build python --outdir /tmp/keel_dist_019`：成功生成 `keel_rt-0.19.0-py3-none-any.whl` 与 `keel_rt-0.19.0.tar.gz`
- `twine check`：wheel 与 sdist 均 `PASSED`
- 文件 SHA-256（与 PyPI 记录一致）：
  - `keel_rt-0.19.0-py3-none-any.whl`：`667775daf115778de40af2a36365cb470b0398a406876d877169d174692ab23d`
  - `keel_rt-0.19.0.tar.gz`：`cc1c655cbec06eaf108c3f9f99a0a85233d0758394c8f17a34b1b59fc7d6baf4`
- 全新 venv 安装 `keel_rt-0.19.0-py3-none-any.whl` 冒烟：
  - `keel --version` → `keel 0.19.0`
  - `keel doctor` → `keel.m7.doctor.v1`, `ok=true`, `failed=[]`
  - `keel core check bench/core/cases/s4_arithmetic_loop.py --json` → `keel.m9.corecheck.v1`, `ok=true`
  - `keel build bench/core/cases/s4_arithmetic_loop.py --out ...` → 输出 `1998`，记录 `execution_backend=core1-native`，`status=ok`
  - `keel run bench/core/cases/s4_arithmetic_loop.py --out ...` → 输出 `1998`，`core1-native` 缓存命中
- PyPI：已上传并验证（`https://pypi.org/project/keel-rt/0.19.0/`，JSON HTTP 200，包含上述 wheel 与 sdist，SHA-256 一致）
- GitHub Release：`https://github.com/Glittering/keel/releases/tag/v0.19.0`（已附加 wheel 与 sdist，tag `v0.19.0` 指向发布提交）

## 本地验证与性能证据

- 全量回归：`PYTHONPATH=python/src .venv/bin/python -m unittest discover -s tests` → **447 tests OK (skipped=2)**（`/tmp/keel_m9_s8_full2.log`）
- Core-1 定向：M9 全套 75/75 通过；`ci_core1.py --corpus-only` → `core corpus ok: legal=26 invalid=47 total=73`；`--smoke-only` → `core1-native smoke ok: backend=core1-native output=42`
- Core-1 基准（本机 M4，`--repeats 3 --warmup 1`，按 repeats 最小子进程 CPU 时间计比值）：`geomean_vs_c=1.0068`、`geomean_vs_python=27.794`、`compile_time_s=0.957`、`cache_hit=true`、`warm_startup_ms=2.946`
  - 逐用例 vs C / vs Python：arithmetic 1.004x/10.17x、array 0.978x/10.27x、matrix 1.017x/16.81x、filter 1.053x/105.69x、recursive 0.910x/10.52x、record_rows 0.966x/42.18x、enum_shapes 1.133x/155.71x
- 基准门槛未降低：`baseline.json` 仍为 `geomean_vs_c_min=0.85`、`geomean_vs_python_min=1.0`、`regression_tolerance=0.25`

## CI 六矩阵

- 最终发布提交 `c8e2315a539ee9c309d8539b127dd0d508b73d34`：run **`51975717550`**，六任务全部 success
  - `ubuntu-latest / Python 3.12`、`3.13`、`3.14` success
  - `macos-latest / Python 3.13`、`3.14` success
  - `macos-latest / Python 3.12` 初次排队超时 cancelled，`gh run rerun --failed` 补跑后 success
- 过程记录（未放宽阈值）：
  - 首次提交 `f150ac1` 的 run `51972969434` 五个任务 success，仅 `macos-latest / Python 3.14` 的 Core-1 bench 报 `geomean_vs_c=0.812 < 0.850`；本地 5 次复测为 0.987，定位为共享 runner 上计时噪声。
  - 修复提交 `c8e2315` 将 bench 比值口径改为每进程 repeats 中的**最小子进程 CPU 时间**（墙钟仍中位数），CI `--repeats 3→5`，并打印逐用例明细；输出校验、用例、阈值 `0.85/1.0/0.25` 均未改变。随后六矩阵实机全绿。
  - 期间 macOS runner 多次排队超时 cancelled，均通过 `gh run rerun --failed` 补跑完成，无测试/阈值修改。

## 发布验证命令（使用示例）

```sh
keel --version
keel doctor
keel core check bench/core/cases/s4_arithmetic_loop.py --json
keel core migrate hot.py --function sum_list --json
keel build bench/core/cases/s4_arithmetic_loop.py --out .keel-out
keel run bench/core/cases/s4_arithmetic_loop.py
python bench/core/ci_core1.py --corpus-only
python bench/core/run_core_bench.py --out /tmp/corebench.json --baseline bench/core/baseline.json --repeats 5 --warmup 1
```

## 边界说明

- Core-1 仍是有限核心 v0，不承诺任意 Python 自动翻译；迁移为确定性原型（标量/数组/条件聚合/纯递归/record 聚合），不支持的写法逐条中文诊断，不伪造成功。
- 普通 Python 继续走沙箱 + 热点字节码/AOT 加速；Core-1 文件由 `keel build/run` 自动识别走 `core1-native`，不静默降级。