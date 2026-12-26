# Keel v0.19.0 发布记录

发布日期：2026-12-26（Asia/Shanghai）

## 版本

- 版本号：`0.19.0`（`python/pyproject.toml`、`keel.__init__.__version__`、`keel.cli.STAGE` 三处一致）
- PyPI 发行名：`keel-rt`（导入名与 CLI 仍为 `keel`）
- 入口点：`keel = keel.cli:main`
- 本版本主题：**Core-1 有限核心语言与原生编译纵向（M9 S1–S8）**，含 `keel core check`、`keel core migrate`、`core1-native` 自动分发/缓存/沙箱、Agent 门禁、26 合法/47 非法语料、7 项基准与 CI 六矩阵 Core-1 门禁。

## 发布产物与校验

- `python -m build python`：待最终提交后执行并记录真实文件名/SHA-256
- `twine check`：待执行并记录 wheel/sdist 真实结果
- 全新 venv 安装 `keel-rt 0.19.0`：待执行 `keel --version`/`doctor`/`core check`/`build`/`run` 冒烟并记录
- PyPI：以实际凭证与上传结果为准，未执行项如实记为未执行（不伪造）

## 发布验证命令（使用示例）

```sh
keel --version
keel doctor
keel core check bench/core/corpus/legal/*.py
keel core migrate hot.py --function sum_list --json
keel build bench/core/cases/s4_arithmetic_loop.py --out .keel-out
keel run bench/core/cases/s4_arithmetic_loop.py
```

## 未执行/边界说明

- Core-1 仍是有限核心 v0，不承诺任意 Python 自动翻译；迁移为确定性原型。
