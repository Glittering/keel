# M10-S2：真实开源项目优化实测（TheAlgorithms/Python）

> 状态：**已完成**（2026-12-27 CST；实测数据生成时间 `2026-12-26T19:08:45Z`）。
> 目的：用一个固定版本、可复现的真实开源项目上游函数，验证 Keel 的 Python 自动优化路径确实能带来数量级提升，并如实记录当前能力边界。

## 1. 结论摘要

被测函数是 `TheAlgorithms/Python` 的 `maths/next_prime_number.py::is_prime`（上游源码未修改，只移除了会阻塞交互的 `__main__` 入口并追加计时 driver，函数 AST 哈希前后一致）。

| 口径 | 原版 CPython 3.13.15 | Keel 热运行（`keel run`，缓存命中） | 提升 |
| --- | ---: | ---: | ---: |
| 脚本内计时（100 次 `is_prime` 调用） | 1.258002 s | 0.025928 s | **48.52x** |
| 整进程墙钟（含解释器/Keel 启动） | 1.340879 s | 0.127935 s | **10.48x** |
| 整进程 CPU（user+sys） | 1.333702 s | 0.133400 s | **10.00x** |

- `keel build` 首次构建墙钟 1.949529 s、CPU 1.892334 s（包含一次原版基线运行 1.213020 s 和编译/校验）。
- `keel build` 内置同机微基准：baseline 中位 12.1455 ms/次，生成内核中位 0.268292 ms/次，**45.27x**（阈值 1.2x，`accepted=true`）。
- 输出一致性：原版与 Keel 均为 `RESULT 100 EXPECTED 100`；热运行记录 `calls=105`、`kernel_calls=105`、`fallback_calls=0`、`kernel_errors=0`，缓存 `cache_hit=true`。
- 结论：**对于当前字节码 C 后端能够覆盖的真实上游 CPU 密集热函数，Keel 可以在不改业务源码的情况下把核心计算加速约 45–52x，整进程也约 10x。** 这不等于任意 Python 项目都能一键达到该提升，当前边界见第 5 节。

## 2. 项目与热点选择

- 项目：`TheAlgorithms/Python`（`https://github.com/TheAlgorithms/Python`）
- 固定提交：`9059f70e80e3be3c987b9e7c20d63f5053b0d440`（2026-12-08）
- 项目规模（2026-12-26 通过 GitHub API 查询）：227,020 stars、51,406 forks、MIT 许可、主干 `master` 最近推送 2026-12-22。
- 上游文件：`maths/next_prime_number.py`（文件 SHA-256 `f6a55595692d5bac402e3b8a2305fc444ec16abad231a0982fa616ee1cc7f3a9`）
- 目标函数：`is_prime`（第 17 行；函数 AST SHA-256 `8321d1a4a7b1dee1b6ea87349dcd24d3682cb2e658898665a7691cc023d7d102`）
- 选择理由：项目真实使用面广、版本可固定、热函数是无第三方依赖的纯 Python 整数循环，能被当前 Keel 字节码追踪与 C 内核生成覆盖，适合做可复现的正向实测。

候选调研（M10-S2 前置探针，2026-12-26）也检查了若干主流纯 Python 库：`pylev 1.4.0`、`textdistance 4.6.3`、`nltk 3.9.4`、`boltons 25.0.0`、`more-itertools 10.8.0`、`networkx 3.6.1`、`mpmath 1.3.0`、`simhash 2.1.2`、`tabulate 0.9.0` 等。它们的下载量很高（pypistats 口径：jieba 约 642 万/月、textdistance 约 259 万/月、pylev 约 89 万/月），但热点大多是类方法、生成器或 dict/list 操作，当前自动路径几乎无法命中；例如 `pylev/wf.py::wfi_levenshtein` 的 trace 暴露了 `LOAD_FAST_AND_CLEAR`、`BUILD_LIST`、`STORE_FAST_LOAD_FAST`、`LIST_APPEND`、`STORE_SUBSCR` 等不受支持的字节码操作。因此本次先选真实上游函数验证纵向能力，同时把主流库无法自动命中的原因作为边界记录。

## 3. 基准协议与可复现方式

- 机器/解释器：macOS arm64（Darwin 27.3.0，10 逻辑核），Python 3.13.15（`.venv/bin/python`）。
- Harness 变换：只移除上游文件末尾的交互式 `if __name__ == "__main__"` 块（它包含 `input()`），追加计时 driver；对 `is_prime` 的函数 AST 计算 SHA-256，变换后重新计算并断言一致。上游文件本身不被改写。
- 负载：`[999999999989, 999999999961, 1000000000039, 1000000000061, 999999999937]`，每个数约 `10^12`，单次 `is_prime` 约 16.6 万次循环；计时循环重复 20 轮，共 100 次计时调用（另有 5 次用于计算期望值）。
- 计时协议：原版与 Keel 热运行各 1 次预热 + 5 次计时，取中位数；用 `time.perf_counter()` 记录脚本内计时，用 `resource.getrusage(RUSAGE_CHILDREN)` 记录子进程 user+sys CPU，用墙钟记录整进程耗时。
- 流程：先跑原版 Python → 跑一次 `keel build`（隔离 `KEEL_CACHE_DIR`/`KEEL_HOME`，生成内核并写入缓存）→ 再跑 5 次热 `keel run`（缓存命中）。
- 脚本：`bench/oss_m10/run_oss_benchmark.py`（含 4 条单元测试 `tests/test_m10_oss_benchmark.py`）。

复现命令（二选一）：

```bash
# 方式 A：使用本地已 checkout 到固定提交的 clone
git clone https://github.com/TheAlgorithms/Python.git /tmp/TheAlgorithms_Python
git -C /tmp/TheAlgorithms_Python checkout 9059f70e80e3be3c987b9e7c20d63f5053b0d440
PYTHONPATH=python/src .venv/bin/python bench/oss_m10/run_oss_benchmark.py \
  --upstream-dir /tmp/TheAlgorithms_Python \
  --work-dir /tmp/keel_m10_oss_run \
  --out /tmp/keel_m10_oss_result.json

# 方式 B：由脚本按固定 commit 自动浅克隆（需要网络）
PYTHONPATH=python/src .venv/bin/python bench/oss_m10/run_oss_benchmark.py \
  --work-dir /tmp/keel_m10_oss_run \
  --out /tmp/keel_m10_oss_result.json
```

脚本会校验上游 clone 的 HEAD 必须等于 `PINNED_COMMIT`，并把完整数据（含每次采样、命令、环境、JSON 结果）写到 `--out` 指定的路径。

## 4. 数据明细

- 原版 Python：脚本内中位 1.258002 s（最小 1.248048 s），整进程墙钟中位 1.340879 s（最小 1.330234 s），CPU 中位 1.333702 s（最小 1.323457 s）。
- Keel 热运行：脚本内中位 0.025928 s（最小 0.025665 s），整进程墙钟中位 0.127935 s（最小 0.127329 s），CPU 中位 0.133400 s（最小 0.133066 s）。
- `keel build`：墙钟 1.949529 s、CPU 1.892334 s；记录 `optimization.status=prepared`、`backend=bytecode-c`、`verification.kind=verified`、`verification.outputs_equal=true`、`benchmark.accepted=true`。
- Keel 热运行记录：`optimization.status=applied`、`cache.hit=true`、`runtime.calls=105`、`runtime.kernel_calls=105`、`runtime.fallback_calls=0`、`runtime.kernel_errors=0`、所有输出与期望一致。
- 说明：脚本内计时加速比（48.52x）与 `keel build` 内置微基准（45.27x）计时窗口/采样方式不同，两者同属约 45–52x 量级；这里同时保留，不择优挑选。整进程加速比（10.48x）低于纯计算加速比，是因为包含了 Keel 进程启动/加载开销，仍是从启动到结束的真实收益。

## 5. 当前边界与后续建议

1. **自动追踪范围仍窄**：当前普通 Python 路径只自动包裹入口脚本顶层的 `FunctionDef`；被 import 的模块函数、类方法不会自动被 observe/trace。主流库热点恰恰多在类方法和内部函数上。
2. **字节码 IR 覆盖仍有限**：目前主要覆盖数值/字符串/list/tuple/list[dict] 循环与条件、算术、索引读取、`len/range(单参数)/enumerate/zip` 等；列表元素写入（`STORE_SUBSCR`）、通用 `list.append`/`BUILD_LIST`/`LIST_APPEND`、方法/属性调用、双参数 `range(start, stop)` 等还不支持或会退化。上述 pylev trace 是直接证据。
3. **极小函数的微基准阈值与原因呈现**：前置探针中 `maths/trailing_zeroes.py::trailing_zeroes` 的 trace 成功并生成了内核，但同机微基准 speedup 0.283x 低于 1.2x 阈值被丢弃；随后 `cold_optimization` 返回数值型 `no_hotspot`，用户报告没有呈现“为何丢弃/不支持的字节码操作”这类真实原因。后续应把真实原因稳定透出到 `report/advice`，而不是只显示数值型无热点。
4. **被测项目性质**：`TheAlgorithms/Python` 是高质量教学算法集合，不等于生产业务库；本次证明的是“真实上游 CPU 密集函数可以不改函数源码获得 45–52x 核心计算加速”，不是“任意 Python 项目今天就能一键加速”。下一步（M11+）应优先扩展到模块/类方法自动观测与容器写入/方法调用 IR，再用 textdistance/jieba 等主流库复测。
5. **C 对照未包含在本次脚本中**：本次只比较 Python 原版与 Keel；Core-1 的 C 对照基准见 `bench/core/`（geomean_vs_c≈1.0），本函数的 C 对照可作为后续统一基准项补充，不在本报告中虚报。

## 6. 相关文件

- 基准脚本：`bench/oss_m10/run_oss_benchmark.py`
- 测试：`tests/test_m10_oss_benchmark.py`
- 计划与执行记录：`docs/PLAN_M10.md`
- 决策/发现：`docs/DECISIONS.md`（D067）、`findings.md`（F057）