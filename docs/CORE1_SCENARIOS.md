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

实测（2026-12-27，macOS arm64，`--repeats 2 --warmup 1`）：

| 场景 | 说明 | vs C | vs Python | 正确性 |
|---|---|---:|---:|---|
| batch_metrics | 遥测事件序列批处理统计（sum/max/min/阈值告警） | 0.9710x | 33.0003x | 一致 |
| risk_rules | 交易风控规则评分（record + 纯函数 + 分桶） | 1.5966x | 39.905x | 一致 |
| mc_pricing | 蒙特卡洛期权定价（确定性 LCG 浮点路径） | 1.8998x | 82.3197x | 一致 |

注意事项：
- 计时使用子进程 CPU 时间（min over repeats）与中位墙钟；单次运行波动大，门禁默认 `--repeats 3 --warmup 1`。
- “AI 生成通过率”必须由外部 Agent 提供 `--candidates` 目录实跑得到；仓库不内置 LLM、不编造抽样统计。
- 这些场景是**边界清晰的热路径工具**（Python 做输入提取/展示，Core-1 做纯计算），不代表任意 Python 包可自动加速。
