# Core-1 真实场景验证门禁（M12-S1）

入口：

```sh
PYTHONPATH=python/src .venv/bin/python bench/core1_scenarios/run_scenarios.py \
  --out /tmp/core1-scenarios.json --work-dir /tmp/core1-scenarios-work
# 外部 Agent 候选（每个 case 一个 core1.py）
PYTHONPATH=python/src .venv/bin/python bench/core1_scenarios/run_scenarios.py \
  --candidates /path/to/candidates --out /tmp/core1-scenarios.json
```

每个场景都包含 `core1.py`（Core-1 候选）、`python_ref.py`（Python 参考实现）、`c_ref.c`（手写 C11 参考）、`input.txt`。runner 做三件事：静态 `core check`、输出差分（Core-1 == Python == C）、子进程 CPU 时间计时（vs C、vs Python）。门禁：输出一致、vs C ≥ 0.8x、vs Python ≥ 10x。

实测（2026-12-27，macOS arm64，`--repeats 3 --warmup 2`，JSON `/tmp/m12_s2_report.json`）：

| 场景 | 说明 | vs C | vs Python | 正确性 |
|---|---|---:|---:|---|
| batch_metrics | 有状态遥测计数器（有界桶回绕 + sum/peak 统计；防止仿射循环被 C 向量化导致比较失真） | 0.9091x | 18.2465x | 一致 |
| risk_rules | 交易风控规则评分（record + 纯函数 + 分桶） | 1.2584x | 38.5966x | 一致 |
| mc_pricing | 蒙特卡洛期权定价（确定性 LCG 浮点路径） | 1.6213x | 86.6897x | 一致 |

另：`cases/array_pipeline` 是 S2 数组 I/O 边界示例（Python 胶水解析 CSV 数值行 → `input_int_array` → 清洗/统计 → `print_int_array`），覆盖 20000 项单行输入与解释器/原生/Python 三方差分；不纳入 3 场景性能门禁（该场景以 I/O 为主，首测 vs C 0.86x、vs Python 2.41x，不满足 ≥10x Python 的纯计算门槛，避免用降低门槛的方式凑数）。

注意事项：
- 计时使用子进程 CPU 时间（min over repeats）与中位墙钟；单次运行波动大，门禁默认 `--repeats 3 --warmup 1`。
- “AI 生成通过率”必须由外部 Agent 提供 `--candidates` 目录实跑得到；仓库不内置 LLM、不编造抽样统计。
- 这些场景是**边界清晰的热路径工具**（Python 做输入提取/展示，Core-1 做纯计算），不代表任意 Python 包可自动加速。
