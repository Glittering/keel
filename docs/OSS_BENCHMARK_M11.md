# M11 真实库差距基准报告：textdistance / jieba

> 结论先行：在固定依赖版本和同机隔离环境下，当前 Keel 对 `textdistance==4.6.3` 和 `jieba==0.42.1` 的自动优化结果都是 **0 个加速**；冷启动/热运行脚本内计时相对原版 Python 变慢约 **2.7–3.0x**（主要来自无缓存时 cProfile 剖析开销），整进程墙钟/CPU 也更慢。阻塞原因已定位到三层：默认只观测入口脚本顶层函数、第三方库热点被用户代码过滤、字节码 IR 缺少容器写入/属性调用/字符串/dict/闭包等操作。本报告只记录真实结果，不包装成能力。

## 1. 环境与协议

- 日期：2026-12-26（UTC+8）
- 机器：macOS-27.3.1 arm64（Apple M4，10 logical CPU），Python 3.13.15
- 隔离环境：`/tmp/keel_real_venv`（由项目 `.venv/bin/python -m venv` 创建）
- 固定依赖：`textdistance==4.6.3`、`jieba==0.42.1`（`importlib.metadata` 校验；textdistance 模块 `__version__` 显示旧值 4.6.2 属上游元数据不一致，基准以安装包版本为准）
- 采样：1 次预热 + 3 次计时重复，取中位数；每个脚本内计时由脚本自身 `time.perf_counter()` 输出 `RESULT/EXPECTED/TIME`，同时记录子进程墙钟与 CPU（user+sys）；`keel build` 执行 1 次；所有运行使用隔离的 `KEEL_CACHE_DIR` / `KEEL_HOME`
- 被测负载：
  - **textdistance**：`Levenshtein(qval=1)` 对两个 88 字符字符串（`the quick brown fox...` / `the quick brown cat...`）连续调用 **300 次**；预期结果 `RESULT 3600 EXPECTED 3600`
  - **jieba**：5000 条唯一中文句子（前缀不同、长度 20–49 字符）调用 `jieba.lcut`；预期分词总数 `RESULT 115954 EXPECTED 115954`。字典首次加载与 `expected` 预热遍历不计入脚本内计时，但计入整进程墙钟/CPU

## 2. 复现命令

```bash
# 一次性准备隔离环境（当前项目 .venv 可用）
python3 -m venv /tmp/keel_real_venv
/tmp/keel_real_venv/bin/pip install 'textdistance==4.6.3' 'jieba==0.42.1'

# 运行基准（脚本会校验两个库的 pinned 版本）
PYTHONPATH=python/src /tmp/keel_real_venv/bin/python bench/oss_m11/run_real_lib_bench.py \
  --work-dir /tmp/keel_m11_run \
  --out /tmp/keel_m11_result.json
```

## 3. 实测数据

### 3.1 总览（脚本内计时中位数；ratio=plain/keel，>1 才是加速）

| 用例 | 原版 Python 脚本内 | `keel build` 脚本内 | `keel run` 热运行脚本内 | ratio（plain/keel） | 加速数 | 输出一致 |
|---|---:|---:|---:|---:|---:|---|
| textdistance | 0.630617 s | 1.843012 s | 1.863025 s | **0.338x**（变慢约 2.95x） | 已加速 0 / 没加速 0 | 是（3600） |
| jieba | 0.417361 s | 1.104736 s | 1.120986 s | **0.372x**（变慢约 2.69x） | 已加速 0 / 没加速 0 | 是（115954） |

### 3.2 整进程墙钟 / CPU 中位数

| 用例 | 原版墙钟 | Keel 热运行墙钟 | 原版 CPU | Keel 热运行 CPU |
|---|---:|---:|---:|---:|
| textdistance | 0.699195 s | 2.101758 s | 0.667885 s | 2.480528 s |
| jieba | 1.448191 s | 3.344645 s | 1.389148 s | 3.999507 s |

说明：`jieba` 整进程包含解释器/包导入与首次加载字典（`gen_pfdict` 约 0.5–0.8 s），因此原版整进程 CPU 明显大于脚本内计时；Keel 路径下还叠加了剖析与沙箱/记录开销。

### 3.3 `keel build` 输出与优化结论

两个用例的 `keel build` 终端摘要完全一致的结构：

```
已加速 0 个：
  （无）
没加速 0 个：
  （无）
```

记录中的 `optimization`：

- `status=no_hotspot`
- `reason="no user-code hotspot in profile and no supported numeric reduction in entry script"`
- `backend=clang-llvm`，`function=null`，`line=null`

即：并非“尝试编译后失败”，而是热点在过滤阶段就被判定为“非用户代码”，没有任何库函数进入编译/验证流程；报告也没有向用户展示这些库热点的真实 unsupported ops。

### 3.4 剖析热点（cProfile 摘要，来自 `runs.jsonl`）

**textdistance**

| 函数 | 文件 | 调用次数 | self_ms | share |
|---|---|---:|---:|---:|
| `Levenshtein._cycled` | `.../textdistance/algorithms/edit_based.py:107` | 301 | 822.714 | 42.8% |
| `textdistance.algorithms.base._ident` | `.../textdistance/algorithms/base.py:103` | 2,173,822 | 671.478 | 35.0% |
| `builtins.min` | `~` | 2,173,711 | 233.826 | 12.2% |
| `builtins.len` | `~` | 2,177,529 | 146.911 | 7.7% |

**jieba**

| 函数 | 文件 | 调用次数 | self_ms | share |
|---|---|---:|---:|---:|
| `gen_pfdict` | `.../jieba/__init__.py:71` | 1 | 609.943 | 19.2% |
| `Tokenizer.get_DAG` | `.../jieba/__init__.py:180` | 49,988 | 317.551 | 10.0% |
| `<genexpr>` | `.../jieba/__init__.py:177` | 954,072 | 309.140 | 9.7% |
| `finalseg.viterbi` | `.../jieba/finalseg/__init__.py:37` | 39,330 | 224.151 | 7.1% |
| `builtins.max` | `~` | 543,319 | 222.103 | 7.0% |

（`gen_pfdict` 只在首次加载字典时发生；稳定态分词热点仍是 `get_DAG` / 生成器表达式 / `viterbi` / `calc`。）

### 3.5 字节码 trace 探针（直接调用 `keel.bytecode_trace.trace_function`）

| 函数 | unsupported_ops | truncated | 循环迭代采样 |
|---|---|---:|---:|
| `textdistance.Levenshtein._cycled` | `BUILD_LIST`, `LOAD_ATTR`, `STORE_SUBSCR` | true | 473 |
| `jieba.Tokenizer.get_DAG` | `LOAD_ATTR`, `BUILD_MAP`, `BUILD_LIST`, `CONTAINS_OP`, `BINARY_SLICE`, `STORE_SUBSCR` | false | 35 |
| `jieba.Tokenizer.calc` | `LOAD_DEREF`, `STORE_SUBSCR`, `LOAD_ATTR`, `STORE_DEREF`, `MAKE_FUNCTION`, `SET_FUNCTION_ATTRIBUTE` | false | 25 |

（M11-S1 时结论）当时即使手工把 `Levenshtein` 等价 DP 循环复制到入口脚本顶层，字节码路径仍因局部变量类型不稳定（`range` vs `list`）或 `CALL list` 不支持而保持解释执行；M11-S3a 已补齐 `intvec` 局部数值列表 IR，入口脚本 DP 实测内核 12.41x，见第 7 节。

## 4. 为什么是 0 加速（按源码定位）

1. **只观测入口脚本顶层函数**：`python/src/keel/_bootstrap.py::_inject_observe` 只遍历入口脚本 `tree.body` 的 `ast.FunctionDef`；库函数/类方法不会自动 obtain observe/trace。
2. **库热点被过滤**：`python/src/keel/optimizer.py::_is_user_source` 要求热点文件位于 workspace 且排除 `.venv`/`venv`/`site-packages`/`dist-packages`；`advice.select_hotspots` 同样过滤，导致 `advice` 中“没加速”也为空。
3. **IR 覆盖不足**：`python/src/keel/bytecode_trace.py::SUPPORTED_OPS` 缺 `STORE_SUBSCR`、`LOAD_ATTR`、`BUILD_LIST`、`BUILD_MAP`、`BINARY_SLICE`、`CONTAINS_OP`、`LOAD_DEREF`/`STORE_DEREF`、`MAKE_FUNCTION`/`SET_FUNCTION_ATTRIBUTE` 等真实库热点必需操作。
4. **冷跑剖析成本**：无缓存时 `keel build/run` 用 cProfile 做热点分析，实测使脚本内计时放大约 2.7–3.0x；因此“Keel 慢”不能只看脚本内数字，整进程墙钟/CPU 同样需要如实展示。

## 5. 与 M10 的边界对比

- M10-S2 的 `TheAlgorithms/Python::is_prime` 是入口脚本顶层纯函数、仅整数算术/循环，当前后端可完整编译：脚本内 48.52x、整进程墙钟 10.48x。
- M11 的 textdistance/jieba 是真实库的类方法/闭包/容器操作：当前自动路径 **0 加速**、冷跑更慢。
- 结论：Keel 的能力边界不是“Python 都一样快”，而是“落在当前观测范围 + IR 子集内的纯函数可获大幅加速”；真实主流库需要按 M11-S2（可见性与 opt-in 观测）→ S3a（数值列表 IR，已完成）→ S3b（真实库类方法/跨模块验证与 textdistance ≥10x）→ S4（字典/切片/闭包与 jieba 热路径）逐步补齐。详细验收标准见 `docs/PLAN_M11.md`。

## 6. M11-S2 后续：报告可见性与只读观测实测（2026-12-26）

S2 不改变自动加速结果（仍 0 加速），只补齐“为什么没加速”的可见性与显式只读观测：

- `textdistance`（不加 `--observe-lib`）：`keel build` 现在“没加速 2 个”：`_cycled`（`LOAD_ATTR、PUSH_NULL、BUILD_LIST、STORE_SUBSCR`，占比 40.6%）、`_ident`（`PUSH_EXC_INFO、CHECK_EXC_MATCH、BINARY_SLICE、POP_EXCEPT、RERAISE、COPY`，占比 35.4%），均标注第三方库/site-packages 原因；不再出现“没加速 0 个”。
- `textdistance --observe-lib textdistance`：只读包裹 147 个库函数/方法（`errors=[]`），`bytecode_traces.json` 7 个作业；`_cycled` 的 trace `truncated=true`，报告写“只采集到部分事件（truncated=true）”；库源文件 SHA256 前后不变。
- `jieba --observe-lib jieba`：报告列出 `gen_pfdict`（`truncated=true`，`BUILD_MAP、LOAD_ATTR、BINARY_SLICE、STORE_SUBSCR、CONTAINS_OP…`）、`get_DAG`（`truncated=false`，`LOAD_ATTR、BUILD_MAP、BUILD_LIST、CONTAINS_OP、BINARY_SLICE、STORE_SUBSCR`）、`viterbi`（`truncated=false`，`BUILD_MAP、BUILD_LIST、STORE_DEREF、LOAD_ATTR、LOAD_DEREF、STORE_SUBSCR、MAKE_FUNCTION、SET_FUNCTION_ATTRIBUTE…`）。
- `--observe-lib` 是显式 opt-in（默认关闭），会带来观测开销；第三步 S3 才会开始补齐这些 IR 操作并追求 textdistance ≥10x 的真实加速。

## 7. M11-S3a 数值列表 IR 子集实测（2026-12-27）

- 新增 IR：`intvec` 局部数值列表（`BUILD_LIST`/重复/拼接/下标读写/`append`/`len`）、`min`/`int`、双参 `range`；trace 将列表操作从 unsupported 清单移除。
- 入口脚本 Levenshtein DP 移植（`/tmp/keel_m11_run/levenshtein_entry.py`）：`keel build` 内核微基准 **12.41x**（1.1795 ms → 0.095042 ms/次，5 个差分用例一致）；热 `keel run` 脚本内 0.155 s → 0.0203 s（约 7.6x）。
- 真实库复跑（1 预热 1 次重复）：textdistance 原版 0.289647 s vs 热 Keel 0.849256 s（plain/keel 0.341x），输出 3600/一致；jieba 原版 0.194902 s vs 热 Keel 0.515920 s（0.378x），输出 115954/一致；两者仍 `accel=0`、`opt=not_supported`。
- trace 探针变化：`_cycled` unsupported `[]`（原 `BUILD_LIST/LOAD_ATTR/STORE_SUBSCR`，仍 `truncated=true`）；`get_DAG` 仅剩 `BUILD_MAP/CONTAINS_OP/BINARY_SLICE`（原 6 项）；`calc` 仅剩 `LOAD_DEREF/STORE_DEREF/MAKE_FUNCTION/SET_FUNCTION_ATTRIBUTE`（原 6 项）。
- 真实 textdistance 尚未加速的剩余阻塞：库类方法 `self` 对象参数与 guard、`self.test_func` 动态 callable 属性、库 code object IR 构建、库方法 warm dispatch 与跨模块验证；按偏离规则保留 ≥10x 硬门槛到 S3b（D070/F060）。

## 8. M11-S3b 真实库类方法编译实测（2026-12-27）

协议：同一 `bench/oss_m11/run_real_lib_bench.py`（固定 `textdistance==4.6.3`、`jieba==0.42.1`，隔离 `/tmp/keel_real_venv`，`--repeats 1 --warmup 1`）。为编译第三方库类方法，`textdistance` 的 `keel build` 显式传 `--observe-lib textdistance`（只读观测、不改库文件）；warm `keel run` 不传该参数，由缓存 plan 自动派生库观测目标。

| 用例 | 原版脚本内 | `keel build` 脚本内 | 热 `keel run` 脚本内 | plain/keel | 输出一致 |
|---|---:|---:|---:|---:|---|
| textdistance（Levenshtein 88 字符对 ×300） | 0.283996 s | 1.492125 s | **0.012478 s** | **22.76x** | True |
| jieba（5000 句 `lcut`） | 0.192976 s | 0.514422 s | 0.516765 s | 0.373x | True |

- `textdistance`：`keel build` 识别并加速库类方法 `Levenshtein._cycled`，内核微基准 **24.2x**（`1.994 ms → 0.087 ms/次`，5 个差分用例一致）；`keel run` 记录 `accel=1 not_accel=0`，`_cycled` 命中缓存内核。剩余 `_ident` 仍为第三方库未加速（异常/切片 ops：`PUSH_EXC_INFO、CHECK_EXC_MATCH、BINARY_SLICE、POP_EXCEPT、RERAISE、COPY`）。
- `jieba`：仍 0 个加速（`accel=0 not_accel=3`），热点 `gen_pfdict`（17.9%）、`get_DAG`（9.9%）、`viterbi`（7.3%）需要字典/切片/闭包/生成器 IR，归 M11-S4；本步未放宽其 ≥2x 目标。
- 合成端到端补充（`tests/test_m11_lib_method_compile.py`）：`fakelib.Worker._cycled` `keel build` 22.9x，热 `keel run` 50/50 次调用命中内核（fallback=0、guard_failed=0），库文件 SHA256 不变，warm 自动派生 `library_observation.targets`。
- 过程说明：S3b 的底层原型在此前已推进，回归测试在验收前补齐（非严格先红后绿），如实记录于 D071；阈值与验收标准未降低。

## 9. M11-S4a 双库观测基准（2026-12-27，S4 首切片，尚未达标）

协议：`bench/oss_m11/run_real_lib_bench.py`，固定 `textdistance==4.6.3` / `jieba==0.42.1`，隔离 `/tmp/keel_real_venv`，`--repeats 1 --warmup 1`；S4a 起两个库的 `keel build` 都传 `--observe-lib <name>`（只读观测、不改库文件），warm `keel run` 不传。

| 用例 | 原版脚本内 | `keel build` 脚本内 | 热 `keel run` 脚本内 | plain/keel | 输出一致 | 加速数 |
|---|---:|---:|---:|---:|---|---:|
| textdistance | 0.287242 s | 1.471588 s | **0.012779 s** | **22.478x** | True | 1 |
| jieba | 0.195876 s | 0.566239 s | 0.514955 s | **0.38x** | True | 0 |

- **结论：S4（jieba 热运行 ≥2x）尚未达到，门槛不降低。** jieba 当前仍 0 个加速；以下为 build/trace 给出的结构化阻塞（`advice.blockers` + `unsupported_ops`）：
  - `get_DAG`（profile 8.2%）：`BUILD_MAP、CONTAINS_OP、BINARY_SLICE`（`blockers=[dict_container, string_slice]`，truncated=false）。
  - `calc`（plain 墙钟插桩 30.7%）：`LOAD_DEREF、STORE_DEREF、MAKE_FUNCTION、SET_FUNCTION_ATTRIBUTE`（`blockers=[closure_generator]`，附 `max((f(x),x) for x in xs)`→显式 for 循环改写示例）。
  - `viterbi`（17.1%）：`MAKE_CELL、BUILD_MAP、STORE_DEREF、LOAD_DEREF、LOAD_FAST_AND_CLEAR、MAKE_FUNCTION、SET_FUNCTION_ATTRIBUTE、RERAISE`。
  - `gen_pfdict`（build profile 32.1%，词典加载一次，计时前预热不计入）：12 个 ops，truncated=true。
- textdistance 保持 22.478x（build 摘要 `_cycled` 22.2x，`accel=1 not_accel=0`），满足 ≥10x。
- 说明：ratio 使用脚本内计时；jieba 无 plan 时 warm run 仍走 cold 基线（trace + cProfile），0.515 s 含 cProfile 减速，不代表纯热加速上限；但 0 加速的事实与 S4 未达标的结论不变，待 S4b/S4c 落盘首个 jieba plan 后再测公平热运行。
- 采样 JSON：`/tmp/keel_m11_s4a_result.json`；日志在工作目录 `/tmp/keel_m11_s4a_run`；报告 `jieba_build_out/report.md` 展示「阻塞分类」与改前/改后。
- 下一步（D073）：S4b 对象容器 IR 编译 `get_DAG`；S4c 闭包/生成器与对象 IR 编译 `calc`/`viterbi`，复跑同一基准冲击 ≥2x。

## 10. M11-S4b 对象容器 IR 与 `get_DAG` 实测（2026-12-27；S4 仍未达标）

协议同前（`bench/oss_m11/run_real_lib_bench.py`，固定 `textdistance==4.6.3` / `jieba==0.42.1`，隔离 `/tmp/keel_real_venv`，`--repeats 1 --warmup 1`，两个库 `keel build` 都带 `--observe-lib`，warm 不带）。

| 用例 | 原版脚本内 | `keel build` 脚本内 | 热 `keel run` 脚本内 | plain/keel | 输出一致 | 加速数 |
|---|---:|---:|---:|---:|---|---:|
| textdistance | 0.296019 s | 1.460211 s | **0.012997 s** | **22.776x** | True | 1 |
| jieba | 0.194697 s | 0.571119 s | **0.256206 s** | **0.76x** | True | 1 |

- `jieba` 首个可编译热点 `Tokenizer.get_DAG`：5 组差分输出一致，build 微基准 **1.358x**（5.375 µs→3.958 µs/次，阈值 1.2x，缓存写入）；warm `keel run` 自动加载缓存，`calls=kernel_calls=49988`、`fallback_calls=0`、`guard_failed=0`、`kernel_errors=0`，输出 115954 一致；库源码 SHA256 未变。
- `jieba` 公平热运行从 S4a 的 0.38x（无 plan 时含 cProfile 减速）提升至 **0.76x**；**未达到 ≥2x 硬门槛，S4 未验收**。剩余 `calc`（闭包/生成器表达式，plain 墙钟份额约 30.7%）与 `viterbi`（约 17.1%）仍待 S4c；`gen_pfdict` 为词典加载一次性耗时（计时前预热，不计入 loop）。
- 基准口径说明：真实库首次 trace 到的 `get_DAG` 参数仅 5 字，旧验证器用 ASCII 随机串在同长度上只测到 ctypes 调度开销（0.37x）；S4b 将 bench str 的最小代表长度设为 24 并使用固定中文语料，差分用例仍覆盖观测长度（含空串/边界），阈值 1.2x 未降低；真实 49988 次调用全部命中内核验证有效。
- 测试：`tests/test_m11_s4b_object_ir.py` 3/3（Python 3.12.13 / 3.13.15 / 3.14.11）；采样 JSON `/tmp/keel_m11_s4b_result.json`，工作目录 `/tmp/keel_m11_s4b_run`。
- 下一步：S4c 编译 `calc`/`viterbi`，复跑同一基准冲击 jieba 热运行 ≥2x（不降低门槛）。

## 7. 相关文件

- 基准脚本：`bench/oss_m11/run_real_lib_bench.py`
- 测试：`tests/test_m11_real_lib_bench.py`
- 原始采样 JSON（本次运行临时产物）：`/tmp/keel_m11_result.json`
- 计划：`docs/PLAN_M11.md`
- 决策/发现：`docs/DECISIONS.md`（D068/D069/D070/D071/D072/D073/D074/D075）、`findings.md`（F058/F059/F060/F061/F062/F063/F064/F065）
- S3a 测试：`tests/test_m11_ir_list_ops.py`（6 tests）
- S3a 采样 JSON：`/tmp/keel_m11_s3_result.json`
- S3b 测试：`tests/test_m11_lib_method_compile.py`（3 tests）
- S3b 采样 JSON：`/tmp/keel_m11_s3b_result.json`
- S4a 测试：`tests/test_m11_s4_blockers.py`（2 tests）、`tests/test_m11_real_lib_bench.py`（6 tests）
- S4a 采样 JSON：`/tmp/keel_m11_s4a_result.json`
- S4b 测试：`tests/test_m11_s4b_object_ir.py`（3 tests）
- S4b 采样 JSON：`/tmp/keel_m11_s4b_result.json`

### 第 11 节：S4c calc 对象 IR / 多 plan 真实复跑（2026-12-27）

命令：`rm -rf /tmp/keel_m11_s4c_run /tmp/keel_m11_s4c_result.json && PYTHONPATH=python/src /tmp/keel_real_venv/bin/python bench/oss_m11/run_real_lib_bench.py --work-dir /tmp/keel_m11_s4c_run --out /tmp/keel_m11_s4c_result.json --repeats 1 --warmup 1`

| 库 | plain 脚本 | keel build | keel run 热 | plain/keel | 输出一致 | 编译计划 |
|---|---:|---:|---:|---:|---|---|
| textdistance | 0.287780 s | 1.458625 s | 0.012303 s | **23.391x** | True | `_cycled` |
| jieba | 0.193511 s | 0.573258 s | 0.217349 s | **0.885x** | True | `get_DAG`（1.4333x）、`calc`（1.6666x） |

- jieba warm runtime：calls=99976、kernel_calls=99976、fallback_calls=0、guard_failed=0、kernel_errors=0。
- 结论：S4 硬门槛 jieba ≥2x **未达到**（仍 0.89x），不降低阈值。短块对象 C 内核固定开销 + 未覆盖 `viterbi` 是主要差距；下一步优化对象内核热点路径并补齐 viterbi/外层热路径。


### 第 12 节：S4c 优化推进（常量下标 / 融合 pair max / 专用守卫派发；2026-12-27）

命令：`rm -rf /tmp/keel_m11_s4c6_run /tmp/keel_m11_s4c6_result.json && PYTHONPATH=python/src /tmp/keel_real_venv/bin/python bench/oss_m11/run_real_lib_bench.py --work-dir /tmp/keel_m11_s4c6_run --out /tmp/keel_m11_s4c6_result.json --repeats 1 --warmup 1`

| 库 | plain 脚本 | keel build | keel run 热 | plain/keel | 输出一致 | 编译计划（微基准） |
|---|---:|---:|---:|---:|---|---|
| textdistance | 0.327719 s | 1.519216 s | 0.012906 s | **25.393x** | True | `_cycled` |
| jieba | 0.195816 s | 0.577661 s | 0.193653 s | **1.011x** | True | `get_DAG` 1.4041x、`calc` 1.9141x |

- jieba warm runtime：calls=99976、kernel_calls=99976、fallback_calls=0、guard_failed=0、kernel_errors=0；输出一致。
- 结论：**S4 ≥2x 仍未达到**（1.011x，较 D076 的 0.885x 提升约 14%），不降低门槛。新增证据：ABI v3 ctypes 最小调用地板约 0.66 µs/次，99976 次叶调用仅过界成本约 0.066 s（plain 总时长约 0.196 s 的 1/3）；典型短块（n≤3）原生内核已慢于 Python。因此叶函数编译 `get_DAG/calc` 无法独立达成整体 ≥2x；下一步转 S4d：编译/融合外层调用链（`__cut_DAG`/`cut`/`lcut` 或等价块循环调用已编译纯函数），消除每块 Python↔C 边界（D077/F067）。
