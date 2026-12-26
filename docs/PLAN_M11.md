# Keel M11 计划：真实主流库差距评估与自动优化能力补齐

> 状态：**S1、S2 完成**（S1：可复现的 textdistance/jieba 差距基准脚本 + 红测转绿 + 差距报告；S2：第三方库热点可见性 + `--observe-lib` 只读观测）；S3–S4 待实施。
> 背景：M10-S2 在 `TheAlgorithms/Python::is_prime` 上验证了“入口脚本顶层纯函数可获约 45–52x 核心计算加速”，但同一套 `keel build/run` 对真实主流库 `textdistance`、`jieba` 的自动优化结果是 **0 个加速**，且报告只显示 `no_hotspot` / “已加速 0 个、没加速 0 个”，用户看不到真实阻塞原因。M11 先用可复现数据把差距钉死，再按“观测 → IR → 报告/验证”分层补齐，不允许把当前 0 加速包装成已有能力。

## 背景与现状证据（S1 探针结论）

1. **自动观测范围**：`python/src/keel/_bootstrap.py::_inject_observe` 只遍历入口脚本 `tree.body` 的顶层 `ast.FunctionDef`；被 import 的第三方库函数/类方法不会自动 observe/trace。
2. **热点过滤**：`python/src/keel/optimizer.py::_is_user_source` 要求文件在 workspace 内且排除 `.venv/venv/site-packages/dist-packages`；`advice.select_hotspots` 同步过滤，第三方库热点连“没加速”列表都不出现。
3. **IR 能力缺口**（直接 `keel.bytecode_trace.trace_function` 证据）：
   - `textdistance.Levenshtein._cycled`：`unsupported_ops=['BUILD_LIST','LOAD_ATTR','STORE_SUBSCR']`，`truncated=True`；循环含 `FOR_ITER/BINARY_SUBSCR/BINARY_OP/LOAD_ATTR/CALL/STORE_SUBSCR/JUMP_BACKWARD` 等。
   - `jieba.Tokenizer.get_DAG`：`unsupported_ops=['LOAD_ATTR','BUILD_MAP','BUILD_LIST','CONTAINS_OP','BINARY_SLICE','STORE_SUBSCR']`；循环含 `LOAD_ATTR/BINARY_SUBSCR/CALL/BINARY_SLICE/CONTAINS_OP`。
   - `jieba.Tokenizer.calc`：`unsupported_ops=['LOAD_DEREF','STORE_SUBSCR','LOAD_ATTR','STORE_DEREF','MAKE_FUNCTION','SET_FUNCTION_ATTRIBUTE']`（闭包/生成器表达式）。
4. **冷启动剖析开销**：无缓存时 `keel build/run` 用 `cProfile` 做热点分析，实测脚本内计时相对原版变慢约 2.7–3.0x（见 `docs/OSS_BENCHMARK_M11.md`）；基准同时记录整个进程墙钟/CPU，避免只看脚本内数字。
5. **报告可读性**：`keel build` 在第三方库为唯一热点时输出“已加速 0 个 / 没加速 0 个”，优化原因只有 `no_hotspot` 一句话，未把库函数热点及 unsupported ops 透出给用户。

## 阶段划分与验收标准

### M11-S1 真实库差距基准与报告（完成）

**目标**：固定依赖版本、固定负载与采样协议，量化当前 Keel 对 textdistance/jieba 的真实结果与阻塞证据，作为后续每一步的回归基线。

**测试先行**：
- `tests/test_m11_real_lib_bench.py`（4 tests）：schema `keel.m11.reallibbench.v1` 与固定版本 `textdistance==4.6.3`/`jieba==0.42.1`；driver 源码确定性；`parse_benchmark_output` 拒绝结果不一致/缺行；`summarize_trace` 保留 `unsupported_ops/truncated/loop_ops/loop_iterations` 且丢弃 `events`。
- 先运行确认因 `bench/oss_m11/run_real_lib_bench.py` 不存在而失败，再实现转绿。

**实现**：
- 新增 `bench/oss_m11/run_real_lib_bench.py`：校验隔离 venv 中依赖版本；生成确定性负载（Levenshtein 88 字符对 ×300 次；jieba 5000 条唯一中文句子 `lcut`，字典预热不计入脚本内计时）；用原版 Python、`keel build`、热 `keel run` 三路对比；记录脚本内计时、整进程墙钟/CPU、records 摘要（profile top/optimization/advice）、输出一致性与直接 bytecode trace 探针；JSON 输出 schema 化、可 `--out` 落盘。
- 新增 `docs/OSS_BENCHMARK_M11.md`：协议、命令、真实数据、阻塞原因与下一步；不包含任何虚报的加速数字。

**验收标准**：
- `tests.test_m11_real_lib_bench` 4/4 通过；
- 在固定隔离环境跑通基准，两个用例 `all_outputs_match=True` 且返回码 0；
- 报告如实记录“当前 0 个加速、冷跑变慢、具体 unsupported ops”，并给出 M11-S2+ 的分层计划。

### M11-S2 报告可见性与第三方库观测 opt-in（完成，2026-12-26）

**目标**：让用户在 `keel build/run` 输出里看到“为什么没加速”，包括第三方库热点；提供显式 opt-in 的库函数/类方法观测，不改变默认安全/性能策略。

**测试先行（`tests/test_m11_lib_observe.py`，5 tests，先红后绿）**：
1. `select_hotspots` 保留 site-packages 里真实 `def`（类方法/函数）并标 `scope=library`，仍过滤 `<module>` 等合成帧；
2. `build_advice` + `report.md` 暴露第三方库热点的文件/函数/unsupported ops/原因，`not_accelerated` 不再为 0；
3. `truncated=true` 的字节码追踪在建议与报告中明确写“只采集到部分事件（truncated=true）/ 追踪完整性”；
4. `keel build app.py --out OUT --observe-lib fakelib` 在临时 site-packages 假库上端到端：`library_observation.enabled=true`、列出 wrapped 的 `run`/`run_lib`、`bytecode_traces.json` 含库文件 trace 作业、报告含第三方库说明；库文件 SHA256 前后不变；
5. 不传 `--observe-lib` 时仍展示第三方库热点（静态反汇编 unsupported ops），但 `library_observation` 不启用、不产生库 trace。

**实现**：
- `optimizer.py`：新增 `_is_library_source` / `row_is_library_function_def`；`analyze_record` 捕获首个库热点并返回 `not_supported`（原因：热点在 site-packages，当前只支持入口脚本函数，不改库代码），保留原有用户代码选择优先级。
- `advice.py`：`select_hotspots` 同时接受用户函数与第三方库函数并写 `scope`；对库热点静态反汇编（`compile` + `dis`，不执行库代码）列出不在 `SUPPORTED_OPS` 的操作；匹配 `bytecode_traces` 后补 `trace_truncated` 与精确 ops；原因包含“第三方库/site-packages/不支持操作/truncated”说明，建议只读分析、不改库文件。
- `report.py`：未加速条目输出“字节码阻塞”与“追踪完整性（只采集到部分事件 truncated=true / 已完整采集 truncated=false）”；终端摘要对仅库热点给“只读分析、不改库文件”说明与对应下一步。
- `_lib_observe.py`（新，仅显式 opt-in 时由 bootstrap 导入）：窄范围 `sys.meta_path` import hook，模块导入完成后只读包裹目标模块/文件内函数、普通方法、staticmethod/classmethod 为 `runtime_opt.observe` 包装器；不写库文件；记录 `library_observation` 状态（targets/wrapped/errors）。
- `_bootstrap.py`：读取 `KEEL_OBSERVE_LIBS`（JSON 列表），在脚本导入之前注入 `keel._lib_observe.install(targets)`；运行结束把 `library_observation` 写入结果 payload；支持模块名、包/目录、`.py` 文件路径，可重复传 `--observe-lib`。
- `runtime_opt.py`：trace 上限支持 `KEEL_BC_TRACE_MAX`（opt-in 时 32，默认仍 6）；已追踪或不可追踪（如 `*args`）的包装函数跳过后续逐次记账，避免库内高频小助手被包装后明显拖慢。
- `runner.py` / `cli.py`：`keel build`/`keel run` 新增可重复参数 `--observe-lib MODULE_OR_FILE`；opt-in 且编译/剖析路径下开启 `KEEL_BC_TRACE=1`、trace 上限 32；`runs.jsonl` 记录 `library_observation`；`bytecode_traces` 传给建议引擎（含 warm 路径）。

**验收结果**：
- `tests.test_m11_lib_observe` 5/5；连带 `tests.test_m11_real_lib_bench`、`tests.test_m5_build`、`tests.test_optimizer_analysis` 21/21 通过。
- 真实库复跑（隔离 `/tmp/keel_real_venv`）：
  - `textdistance` 不加 opt-in：`keel build` 从“没加速 0 个”变为列出 `_cycled`（`LOAD_ATTR、PUSH_NULL、BUILD_LIST、STORE_SUBSCR`）和 `_ident`（异常/切片等 ops）及原因；
  - `textdistance --observe-lib textdistance`：只读包裹 147 个库函数/方法（errors=[]），`bytecode_traces.json` 含 7 个库 trace 作业；`_cycled` 报告 `truncated=true` 并明确标注“只采集到部分事件”；库文件未被修改；
  - `jieba --observe-lib jieba`：列出 `gen_pfdict`（truncated=true）、`get_DAG`（truncated=false）、`viterbi`（truncated=false）及各自 unsupported ops；退出码 0。
- 边界：本步仍为 **0 个加速**，只解决“看得见原因 + 可显式只读观测”；`--observe-lib` 会带来观测开销（显式 opt-in，默认关闭）；真实加速仍归 S3/S4。

### M11-S3 字节码 IR 扩展（容器写入/属性调用/基础字符串）与 textdistance 真实加速（待实施）

**目标**：补齐真实库最常见阻塞：`BUILD_LIST`/`LIST_APPEND`/`STORE_SUBSCR`、受限 `LOAD_ATTR`/方法调用（至少 `list.append`）、`BINARY_SLICE`/`CONTAINS_OP`、`BUILD_MAP` 及简单字符串操作；保持类型守卫与失败回退。

**测试先行**：
- 红测覆盖每个新 op 的类型化 IR 构建与运行时差分（含越界、类型不匹配回退、负下标、切片边界、`dict` 键类型错误等负例）；
- 红测以 textdistance `Levenshtein._cycled` 为端到端用例：先断言 trace 不再因上述 ops 报 unsupported；实现后断言编译成功且输出与原版完全一致。

**验收标准**：
- textdistance 基准中 `keel build` 能生成并通过验证；热 `keel run` 脚本内中位相对原版**明显加速**（最低验收阈值：≥10x，且输出一致；若未达到，必须按偏离规则记录真实数据与原因，不得放宽阈值）；
- jieba `get_DAG` 的缺 op 数量显著下降（记录前后清单），但本步不承诺 jieba 全量加速。

### M11-S4 jieba 热路径补齐与真实库综合验收（待实施）

**目标**：覆盖 `get_DAG`/`calc`/`viterbi` 所需闭包、生成器表达式与字符串/字典高频操作，使 jieba 在保持输出一致前提下获得可测量加速，并用同一基准完成 M11 综合验收。

**测试先行**：
- 红测覆盖 `LOAD_DEREF`/`STORE_DEREF`/`MAKE_FUNCTION`/`SET_FUNCTION_ATTRIBUTE` 等闭包/生成器表达式（优先：将其识别为不支持的清晰诊断并给出建议；若支持则必须完整差分）；
- jieba 端到端红测：`get_DAG`/`calc` 至少一个核心循环编译通过且输出一致；负例覆盖边界与回退。

**验收标准**：
- 同一基准复跑 textdistance/jieba：输出均一致、返回码 0、完整 JSON 存档；
- 加速目标：textdistance 保持 ≥10x；jieba 脚本内热运行相对原版 ≥2x（阈值写入基准/测试后不得事后放宽；若达不到，记录真实差距、unsupported 清单与下一步）；
- 全量回归通过、文档（DECISIONS/findings/progress/task_plan/PLAN_M11/OSS_BENCHMARK_M11）同步，CI 六矩阵验证后进入下一阶段。

## 偏离规则

每步必须测试先行（红测先提交/确认失败）、实现后新测试全绿、全量回归、真实数据记录；如需调整阈值、删改用例或改变阶段目标，必须有实测证据并按 DECISIONS/findings 留档，禁止静默放宽或虚报。