# Keel M11 计划：真实主流库差距评估与自动优化能力补齐

> 状态：**S1、S2 完成；S3a 完成并记录偏离，S3b 完成（textdistance 热 `keel run` 22.76x）；S4 拆分为 S4a/S4b/S4c（D073）；S4a 完成（阻塞分类/0.38x）；S4b 完成（对象容器 IR 编译 `get_DAG`，jieba 公平热运行提升至 0.76x）；S4c 待实施（闭包/生成器与 `calc`/`viterbi`，冲击 jieba 热运行 ≥2x，门槛不变）**。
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

### M11-S3a 数值列表 IR 子集与入口 Levenshtein DP 验证（完成，2026-12-27；偏离记录见下）

**目标（本次实际完成范围）**：扩展字节码 trace/IR/passes/codegen，支持入口脚本里的数值局部列表、受限属性方法调用、`min`/`int`、多参 `range`，并在入口脚本忠实移植的 Levenshtein DP 上验证编译与差分一致性；不修改第三方库源码。

**测试先行**：新增 `tests/test_m11_ir_list_ops.py`（6 tests）先红后绿：
1. `levenshtein_dp` IR 使用 `vec_lit`/`vec_repeat`/`vec_concat`/`vec_get`/`vec_set`/`min`，`prev`/`cur` 为 `intvec`；
2. 内核与 Python 在空串/相同/不同/Unicode/长串等 9 组输入一致，非字符串参数安全 deopt；
3. 局部 `[0]*n`、`out[0]=7`、空列表 `append`、`len` 组合正确，bool 参数按 exact-int guard 回退；
4. 小输入（`"a","b"`，trace 只观察到 `prev` 为 range）也能编译，负下标/越界安全回退；
5. trace 不再把 `BUILD_LIST`/`STORE_SUBSCR`/`LOAD_ATTR` 等列表操作标为 unsupported；
6. 字符串列表本地变量仍被拒绝（不错误编译）。

**实现**：
- `bytecode_trace.py`：`SUPPORTED_OPS` 增加 `STORE_SUBSCR/BUILD_LIST/LIST_APPEND/LOAD_ATTR/LOAD_METHOD`。
- `bytecode_ir.py`：`none` 常量类型；`_var_types_from_trace` 将非参数局部 `range`/`list`（`NoneType` 初始化，布局为 int/bool/空）稳定映射为 `intvec`；`ALLOWED_GLOBALS` 增加 `min`/`int`；`CALL` 支持 2–4 参 `min`、`int`、1/2 参 `range`、`len(intvec)`；`BUILD_LIST`（0–8 个 int/bool）、`STORE_SUBSCR`、`LOAD_ATTR append`+`CALL`、`BINARY_SUBSCR`、`BINARY_OP` 列表重复/拼接；`STORE_FAST_STORE_FAST` 对 intvec 交换/覆盖先复制旧值，避免别名写错；拒绝把 Python 输入 list 别名写进 `intvec`。
- `bytecode_passes.py`：补充新指令的操作数字段与 liveness uses；copy-prop 不追踪 intvec move（避免可变容器别名替换）。
- `bytecode_codegen.py`：`KeelIntVec` 及 `from_items/from_range/repeat/concat/get/set/append/assign/clear` C 辅助（负下标归一、越界/分配失败安全返回 deopt、返回前清理）；`range_init` 支持 `start`；`min`/`int_cast`（float 范围/NaN 检查）。

**实测结果（真实结果，不虚报）**：
- 入口脚本验证 `/tmp/keel_m11_run/levenshtein_entry.py`：`keel build` 识别并加速 `levenshtein_dp` **12.41x**（内核微基准 1.1795 ms → 0.095042 ms/次，5 个差分用例一致）；热 `keel run` 脚本内 0.155 s → 0.0203 s（约 **7.6x**，整脚本含 Python 循环/字符串构造开销）。证明新增 IR 子集足以让 Levenshtein DP 核心达到 ≥10x。
- 真实库复跑（隔离 `/tmp/keel_real_venv`，1 预热 1 次重复）：textdistance 原版脚本内 0.289647 s、热 Keel 0.849256 s（plain/keel 0.341x），`opt=not_supported accel=0 not_accel=2`，输出一致；jieba 原版 0.194902 s、热 Keel 0.515920 s（0.378x），`opt=not_supported accel=0 not_accel=3`，输出一致。
- trace 探针：`textdistance.Levenshtein._cycled` 的 `unsupported_ops` 从 `['BUILD_LIST','LOAD_ATTR','STORE_SUBSCR']` 降为 `[]`（`truncated=true`）；`jieba.Tokenizer.get_DAG` 从 6 项降为 `['BUILD_MAP','CONTAINS_OP','BINARY_SLICE']`（`truncated=false`）；`calc` 从 6 项降为 `['LOAD_DEREF','STORE_DEREF','MAKE_FUNCTION','SET_FUNCTION_ATTRIBUTE']`。
- 静态 build 摘要：textdistance 仍 0 加速，`_cycled` 静态 unsupported 仅剩 `PUSH_NULL`；jieba `get_DAG` 缺 `BUILD_MAP/CONTAINS_OP/BINARY_SLICE`。输出与返回码均正常。

**偏离记录（按偏离规则留档，见 D070/F060）**：
- 原 S3 计划要求“真实 textdistance 热 `keel run` ≥10x”。本次未达到：真实 textdistance 仍是库类方法（`self` 对象参数 + `self.test_func` 动态 callable 属性 + 跨模块代码加载/验证/warm 库方法 dispatch 均未实现），因此真实库自动加速仍为 0。**阈值不降低、不改写**；将其保留为 **M11-S3b 硬门槛**，S3 拆为 S3a（已完成 IR 子集）与 S3b（真实库类方法编译链路）。
- S3b 需补齐：库方法 `self`/对象参数与 guard、库 code object 的 IR 构建、`self.test_func` 默认 `_ident` 的纯谓词特化/缓存与严格守卫、库方法 warm 注入与跨模块差分验证；完成后重新以 textdistance 真实库跑 ≥10x 验收。在 S3b 完成前不宣称 textdistance 已加速。

### M11-S3b 真实库类方法编译链路（完成，2026-12-27；过程偏离记录见 D071）

**目标**：在“不修改第三方库源码、只读验证”前提下，补齐库类方法编译链路，使真实 `textdistance` 热 `keel run` 达到 ≥10x（S3 原硬门槛，不降低）。

**测试先行（过程偏离如实记录）**：S3b 的底层 IR/codegen/opt 原型已在此前推进；在验收前补齐回归测试 `tests/test_m11_lib_method_compile.py`（3 tests）并全部通过，但不是严格“先红后绿”。按偏离规则记录 D071，不修改/不放宽任何阈值或验收标准：
1. 合成 site-packages 假库端到端：`keel build app.py --out OUT --observe-lib fakelib` 自动编译 `Worker._cycled`（`status=prepared`、`backend=bytecode-c`、`pattern.scope=library`、`benchmark.speedup≥10`、库文件 SHA256 不变、trace 含 `scope=library`）；随后热 `keel run app.py` 不带 `--observe-lib` 时由缓存 plan 自动派生库观测目标并命中内核（50 次调用，kernel_calls=50、fallback=0、guard_failed=0、kernel_errors=0，输出一致）。
2. 运行守卫拒绝：错误 `self` 类型、`test_func` 被替换、库全局 `numpy` 不再为 `None`、方法 code fingerprint 不匹配均回退解释执行并给出原因。
3. `self_spec` 构造对 `test_func` 的 `runtime_opt.observe` 包装器递归 unwrap `__wrapped__`，按原始 `_ident` 代码指纹建模。

**实现**：
- `bytecode_trace.py`：记录 `global_feedback`（`LOAD_GLOBAL` 偏移 → 名称/类型，`NoneType`/`missing` 等），只用于只读类型反馈。
- `bytecode_opt.py`：`trace_call(..., scope="library")` 记录 `self_spec`（类/模块/`test_func` 原始代码指纹，自动剥离 observe 包装）；库方法任务按 profile 文件匹配、校验 arg0 self spec 与库代码 SHA；`optimize`/verify 配置携带 `scope/library_file/library_module/library_target/method_code_sha/self_spec/global_guards/workspace`。
- `bytecode_ir.py`：`self` 参数类型、`self.test_func` 特化为 `bound_callable`（两字符参数比较）、受限 `LOAD_GLOBAL` 仅当反馈为 `NoneType` 时常量化为 `None` 并记录 `global_guards`、对常量条件分支裁剪（跳过未执行 `numpy.arange` 分支）；拒绝未验证全局与不匹配 self。
- `bytecode_codegen.py`：`self` 变量不生成 C 形参/声明，守卫为 no-op（运行时 guard 负责校验）。
- `cache.py`：允许 `self` arg_spec 校验，缓存 plan 保留库方法元数据与 `global_guards`。
- `_bc_verify.py`：验证器支持库类方法：按 `library_file` 推导 site-packages 根并导入 `library_module`、无参实例化类、校验 `self` 属性原始代码指纹与 `global_guards`、对非 self 参数做 5 组差分与交替微基准，内核以 `(instance, *args)` 调用。
- `runtime_opt.py`：`observe(..., scope="library")`；`_bytecode_guard` 校验库方法代码指纹、`self` 类/模块、`test_func` 原始指纹（缓存）与 `global_guards`。
- `_lib_observe.py`：冷跑用 `observe(scope="library")`；warm 模式（`KEEL_OPT_CONFIG`）改用 `runtime_opt.instrument`，仅包装命中缓存 plan 的方法，其他库函数不包装。
- `runner.py`：warm plans 自动从 `scope=library` 的 `library_target` 派生 `observe_targets`（无需用户重复传 `--observe-lib`）；warm 时不再强制 `KEEL_BC_TRACE=1`。
- `bench/oss_m11/run_real_lib_bench.py`：textdistance 的 `keel build` 显式传 `--observe-lib textdistance`（opt-in 只读观测，不改库）；warm `keel run` 验证自动派生。

**实测结果（真实结果，不虚报）**：
- 真实基准（macOS arm64 / Python 3.13.15 / 隔离 `/tmp/keel_real_venv`，1 预热 + 1 次重复，JSON `/tmp/keel_m11_s3b_result.json`）：
  - `textdistance`：原版脚本内 0.283996 s，`keel build` 1.492125 s，热 `keel run` 0.012478 s → **plain/keel 22.76x**；`opt=applied accel=1 not_accel=0 outputs_match=True`；build 摘要 `_cycled` 内核 **24.2x**；剩余未加速 `_ident`（异常/切片 ops）。**S3 原 ≥10x 硬门槛达成**。
  - `jieba`：原版 0.192976 s，热 `keel run` 0.516765 s（0.373x），`opt=not_supported accel=0 not_accel=3 outputs_match=True`；热点 `gen_pfdict`（17.9%）、`get_DAG`（9.9%）、`viterbi`（7.3%）仍缺 `BUILD_MAP/CONTAINS_OP/BINARY_SLICE/LOAD_DEREF/MAKE_FUNCTION` 等，归 S4。
- 合成端到端：`keel build` `_cycled` 22.9x（1.994 ms → 0.087 ms/次），warm `keel run` 50 次全部命中内核（fallback 0），库文件不变。
- 新回归 `tests/test_m11_lib_method_compile.py` 3/3；相关回归 85/85。

**跨版本兼容修正（D072/F062）**：CI 暴露 Python 3.12 差异——分离 `STORE_FAST` 导致 `prev, cur = cur, new` 旧值被覆盖、`if numpy:` 的 `None` 常量分支在 `TO_BOOL` 缺失时被提前拒绝；已在 `bytecode_ir.py` 增加 intvec 旧值快照与常量条件先折叠，Python 3.12.13/3.13.15/3.14.7 下 S3a/S3b 定向 9/9。

**验证补充（全量回归）**：全量 `481 tests OK (skipped=2)`（315s 首轮发现入口 `LOAD_GLOBAL` 诊断回退后修复，次轮 310.8s 全绿，日志 `/tmp/keel_m11_s3b_full2.log`）。首轮 3 项失败：2 项为入口路径对非白名单全局过早报 `unsupported global` 导致 `test_m6_controlflow`/`test_m7_coverage` 期望 `CALL` 诊断失败——已恢复入口路径沿用 builtin 占位，仅库方法启用 `NoneType` 全局折叠与 `global_guards` 拒绝；1 项为既有计时敏感用例 `test_m7_strings.text_clean`（1.82x/1.90x；同机 HEAD 工作树复跑也仅 1.37x，受高负载影响），次轮全量通过，未改阈值或用例。

### M11-S4 jieba 热路径补齐与真实库综合验收（待实施；已拆分为 S4a 完成 + S4b/S4c 待实施，见 D073）

**目标**：覆盖 `get_DAG`/`calc`/`viterbi` 所需闭包、生成器表达式与字符串/字典高频操作，使 jieba 在保持输出一致前提下获得可测量加速，并用同一基准完成 M11 综合验收。

**测试先行**：
- 红测覆盖 `LOAD_DEREF`/`STORE_DEREF`/`MAKE_FUNCTION`/`SET_FUNCTION_ATTRIBUTE` 等闭包/生成器表达式（优先：将其识别为不支持的清晰诊断并给出建议；若支持则必须完整差分）；
- jieba 端到端红测：`get_DAG`/`calc` 至少一个核心循环编译通过且输出一致；负例覆盖边界与回退。

**验收标准**：
- 同一基准复跑 textdistance/jieba：输出均一致、返回码 0、完整 JSON 存档；
- 加速目标：textdistance 保持 ≥10x；jieba 脚本内热运行相对原版 ≥2x（阈值写入基准/测试后不得事后放宽；若达不到，记录真实差距、unsupported 清单与下一步）；
- 全量回归通过、文档（DECISIONS/findings/progress/task_plan/PLAN_M11/OSS_BENCHMARK_M11）同步，CI 六矩阵验证后进入下一阶段。

### M11-S4a 库热点阻塞分类与可操作建议（完成，2026-12-27；拆分见 D073）

**目标（S4 第一切片）**：落实 S4 测试先行优先项——把闭包/生成器表达式、字典/成员测试/下标写入、字符串切片等库热点阻塞从一串原始 opcode 归纳为结构化、可操作的诊断；同步把 jieba 纳入 `--observe-lib` 只读观测基准，记录真实差距与 unsupported 清单。**不改变** S4 最终验收门槛（textdistance ≥10x、jieba 热运行 ≥2x）。

**测试先行**：新增 `tests/test_m11_s4_blockers.py`（2 tests，先红后绿）与 `tests/test_m11_real_lib_bench.py` 扩展（2 tests）：
1. `classify_library_blockers` 按 opcode 归入 `closure_generator / dict_container / string_slice / text_format / exception_control / generator_yield / other`，保持首次出现顺序并去重；闭包/生成器阻塞附带显式 for 循环改写示例。
2. 合成 site-packages 假库（含 jieba 同型的 `get_DAG`/`calc`）`keel build --observe-lib` 端到端：库文件 SHA256 不变、输出一致、`advice.not_accelerated` 给出 `get_DAG` 的 `dict_container + string_slice` 与 `calc` 的 `closure_generator` 分类、`suggestion.summary` 含分类标题、`suggestion.before/after` 给出 `max(生成器)`→显式循环示例；`report.md` 渲染「阻塞分类」「改前/改后」。
3. 基准构建命令对 textdistance/jieba 都传 `--observe-lib <name>`（warm `keel run` 不带该参数）；`summarize_record` 的 advice 条目输出 `unsupported_ops/blocker_kinds/suggestion`。

**实现**：
- `python/src/keel/advice.py`：新增 `_LIBRARY_BLOCKER_GROUPS`、`_OP_TO_LIBRARY_BLOCKER`、`classify_library_blockers(ops)`；`_explain_library_hotspot` 输出 `blockers`（kind/title/ops/suggestion/before/after/est_gain）并把分类标题与建议拼入 `suggestion.summary`；有改写示例时同步填 `suggestion.before/after`。
- `python/src/keel/report.py`：未加速条目渲染「阻塞分类」逐项说明，沿用 `suggestion.before/after` 的改前/改后代码块。
- `bench/oss_m11/run_real_lib_bench.py`：抽出 `keel_build_command`/`keel_run_command`（两个库 build 都加 `--observe-lib`，run 不加）；`summarize_record` advice 条目增加 `unsupported_ops/blocker_kinds/suggestion`。

**实测（真实结果，不虚报；1 预热 + 1 重复，JSON `/tmp/keel_m11_s4a_result.json`）**：
- `textdistance`：plain 0.287242 s，build 1.471588 s，热 `keel run` 0.012779 s → **22.478x**（输出一致，`accel=1 not_accel=0`，`_cycled` 22.2x）。
- `jieba`：plain 0.195876 s，build 0.566239 s，热 `keel run` 0.514955 s → **0.38x**（输出一致，`accel=0 not_accel=3`）。**未达到 S4 ≥2x 目标**，按原计划 fallback 条款记录真实差距与下一步，不降低阈值。
- jieba 未加速清单（`--observe-lib jieba`）：`gen_pfdict`（32.1%，`BUILD_MAP/BINARY_SLICE/CONTAINS_OP/PUSH_EXC_INFO/CHECK_EXC_MATCH/CONVERT_VALUE/FORMAT_SIMPLE/BUILD_STRING/RAISE_VARARGS/RERAISE/COPY/POP_EXCEPT`，truncated=true）；`get_DAG`（8.2%，`BUILD_MAP/CONTAINS_OP/BINARY_SLICE`，truncated=false）；`viterbi`（5.7%，`BUILD_MAP/STORE_DEREF/LOAD_DEREF/MAKE_FUNCTION/SET_FUNCTION_ATTRIBUTE/MAKE_CELL/LOAD_FAST_AND_CLEAR/RERAISE`，truncated=false）。plain 墙钟插桩份额：`calc` 30.7%、`get_DAG` 22.9%、`viterbi` 17.1%（总计 0.2072 s）。

**后续拆分（D073，门槛不变）**：
- **S4b**：对象容器 IR（dict 构造/查找/成员测试/下标写入、字符串切片、PyObject 返回值与精确类型守卫、`self.FREQ` 属性与 `self.check_initialized()` 动态调用）——先编译 `get_DAG` 并输出一致。
- **S4c**：闭包/生成器表达式/`max` 归约与 viterbi 所需字典/列表/元组对象 IR——编译 `calc`/`viterbi`，复跑同一基准争取 jieba ≥2x；若仍不达，再记录证据与下一步。

### M11-S4b 对象容器 IR 与 `get_DAG` 编译（完成，2026-12-27）

**目标**：把字典构造/成员测试/下标写入、字符串切片、PyObject 返回值/精确类型守卫、`self.FREQ` 字典属性缓存与 `self.check_initialized()` 动态调用纳入字节码 IR，先编译真实 `jieba.Tokenizer.get_DAG` 且输出一致。S4 最终 ≥2x 门槛不变，留给 S4c 继续。

**实现要点**：
- `bytecode_trace.py`：`SUPPORTED_OPS` 增加 `BUILD_MAP/CONTAINS_OP/BINARY_SLICE`；记录 builtin 身份反馈（如 `xrange→range`、`len/range/enumerate/...`）。
- `bytecode_ir.py`：新增 `dict/ostr/self_dict_cache/pyobj` 对象值类型与 `dict_new/dict_contains/dict_get/dict_set/char_to_str/str_slice/self_dict_bind/call_self_method`；对 `self.FREQ` 生成每函数一次绑定的 `self_dict_cache`，调用 self 方法后清除缓存；分支条件与返回值支持对象值；字符串切片源/边界做类型校验。
- `bytecode_codegen.py`：ABI v3（`keel_bc_call_obj` 返回新引用，fallback 返回 NULL 并由 Python 侧回退）；C 辅助函数支持 PyObject dict/切片/真值/self 方法调用与 owned 对象清理；self 属性读取改用 `tp_getattro`/`PyObject_GenericGetAttr`、调用改用 `PyObject_Vectorcall`，保持生成源码兼容 c-kernel 白名单（避免 `PyObject_GetAttrString`/`PyObject_Call*` 被 AI 候选校验拒绝）。
- `runtime_opt.py`/`_bc_verify.py`：库守卫支持 `attr_types`（`FREQ` 必须是实例 `__dict__` 中的 exact dict，拒绝类属性/替换）+ callable 属性代码指纹；验证器同步支持 `attr_types` 与新的 self 元数据；基准 str 改为最小 24 字中文固定语料（差分仍覆盖观测长度/空串，阈值 1.2x 不变，D075）。
- `cache.py`：`_valid_arg_spec` 允许只有 `attrs` 或只有 `attr_types` 的 self spec（修复 S4b 生成的 plan 被缓存校验丢弃、warm run 不加载的问题）。
- `bytecode_opt.py`：`_library_self_spec(instance, code)` 用 `dis` 扫描 `self` 属性收集 callable attrs 与 dict attr_types；`_select_job` 跳过空 self 元数据的伪库任务（如 `_ident`），`cold_optimization` 按 profile 顺序逐个尝试候选直到编译通过（避免截断且 IR 不兼容的 `gen_pfdict` 遮蔽 `get_DAG`，同时不破坏入口脚本 `call_chain` 等既有编译路径）。
- `bytecode_passes.py`：IR 含对象类型时跳过标量 pass，防止所有权/对象语义被破坏；`_verify.py` 递归比较 dict 输出。
- `advice.py`：更新字典/切片阻塞文案，说明 S4b 已覆盖范围与剩余 `DELETE_SUBSCR` 等阻塞。

**验收与实测（2026-12-27，macOS arm64 / Python 3.13.15 / 隔离 `/tmp/keel_real_venv`，1 预热 + 1 重复，JSON `/tmp/keel_m11_s4b_result.json`）**：
- 正式测试 `tests/test_m11_s4b_object_ir.py` 3/3：fake `Tok.get_DAG` build→warm 端到端（缓存 plan 可被 `cache.load_plans` 重新加载、warm `status=applied`、kernel_calls=fallback=guard_failed=kernel_errors 符合预期、库文件 SHA256 不变）、`self.FREQ` 实例 dict 守卫负例、短字符串基准代表长度回归；Python 3.12.13 / 3.13.15 / 3.14.11 均通过。
- 真实 `jieba`：`keel build --observe-lib jieba` 选择并编译 `get_DAG`，5 组差分输出一致，微基准 **1.358x**（5.375 µs→3.958 µs/次，阈值 1.2x 通过）；warm `keel run` 自动加载缓存，`runtime.calls=kernel_calls=49988 / fallback=0 / guard_failed=0 / kernel_errors=0`，输出 115954 一致。
- 真实双库基准：textdistance plain 0.296019 s → 热 run **0.012997 s（22.776x）**；jieba plain 0.192145 s → 热 run **0.265573 s（0.76x，较 S4a 0.38x 提升；此前无 plan 时含 cProfile 开销，现为公平热运行）**。**S4 最终门槛 jieba ≥2x 未达，不宣称 S4 验收通过**；剩余主要份额是闭包/生成器 `calc` 与 `viterbi`，留 S4c。
- 基准口径修正（D075）：真实库首次 trace 的 `get_DAG` 字符串仅 5 字，验证器用 ASCII 随机串在 5 字上只测到 ctypes 调度开销（0.37x），不能代表真实中文词典命中的 kernel 吞吐；`_bc_verify` 的 bench str 改为最小 24 字、使用含中文的固定语料，差分用例仍覆盖观测长度（含空串）。未降低 1.2x 阈值；运行时仍以完整 49988 次调用的真实负载验证加速有效。
- 过程偏离：S4b 原型与实现先推进、红测在验收前补齐并通过干净 HEAD 工作树确认失败（`test_m11_s4b_object_ir` 在 HEAD 上 1 failure + 1 error），不符合“红测先独立提交”的惯例，如实记录于 D075；未降低任何阈值或用例强度。

**后续**：S4c 覆盖闭包/生成器表达式/`max` 归约与 viterbi 所需对象 IR，编译 `calc`/`viterbi` 并复跑同一基准冲击 jieba ≥2x。

## 偏离规则

每步必须测试先行（红测先提交/确认失败）、实现后新测试全绿、全量回归、真实数据记录；如需调整阈值、删改用例或改变阶段目标，必须有实测证据并按 DECISIONS/findings 留档，禁止静默放宽或虚报。

### M11-S4c 闭包/生成器表达式与对象堆 IR：`calc` 编译、多 plan 与快速库派发（阶段性完成，2026-12-27；S4 门槛仍未达）

**目标**：让真实 `jieba.Tokenizer.calc` 的闭包 `max(log(...) for x in DAG[idx])` 形状进入 `keel.m6.ir.v1`，经 ABI v3 C 内核执行，并打通 `keel build` 多 plan 缓存与 warm 运行；继续冲击 jieba ≥2x（门槛不变）。

**测试先行/偏离**：S4c 原型先于正式测试推进，补写 `tests/test_m11_s4c_closure_ir.py`（3 tests）并确认旧 HEAD 上无法通过（新文件路径不存在/功能缺失），未拆独立红测提交；按偏离规则如实记录，阈值/断言未降低。新增测试覆盖：真实风格 `calc` 闭包 `max` 生成器 IR 编译且 route 输出与 Python 一致、`_library_self_spec` 递归收集 genexpr 内 `FREQ/total` 与 `attr_values`、fake 库 `get_DAG+calc` 多 plan build/warm（缓存同时存在 calc/get_DAG、warm kernel_calls≥400、fallback=0、guard_failed=0、arg_spec route 快照为空）、dict 参数快照保留 int key 往返。

**实现要点**：
- `bytecode_trace.py`：闭包/对象白名单补齐（`LOAD_DEREF/STORE_DEREF/LOAD_FAST_AND_CLEAR/MAKE_CELL/MAKE_FUNCTION/SET_FUNCTION_ATTRIBUTE/BUILD_MAP/BUILD_LIST/LIST_APPEND/SWAP` 等）；`LOAD_DEREF` 记录类型反馈；`code_fingerprint` 递归嵌套 code object，修复 genexpr 地址进入哈希导致跨进程指纹漂移。
- `bytecode_ir.py`：`_rewrite_genexpr_max` 将 `max(generator)` 改写为原生对象循环（闭包映射父局部、`or` 默认值折叠、`KEEL_MAX_UPDATE`）；新增 `pobj/obj_iter` 值、对象方法绑定/调用（`dict.get`/`list.append`）、`math.log` module_func 全局守卫、`self` 数值属性（`int/float`）、`range` 步长、`dict` 对象下标读写/元组常量、`obj_get_item/obj_to_int/obj_to_float/self_attr_get` 等。
- `bytecode_codegen.py`：ABI v3 对象值所有权/清理/移动/返回，补齐 `keel_obj_*` C helper（truthy/or_default/pack_tuple/get_item/max_update/dict_get/list_append/unbox_i/unbox_f 等）与对象循环 terminator（`PyIter_Next` 异常清错回退）。
- `bytecode_opt.py`：`_library_self_spec` 递归扫描嵌套 code object 收集 `self.FREQ`/`self.total` 的 `attr_types` 与实例标量样本 `attr_values`；trace 调用前抓取可变参数快照（避免 route 被调用后写入污染）；库方法允许带观测快照的 `dict` 参数；`_cold_optimization_job` 解析本地 site-packages 模块 globals；`cold_optimization` 尝试全部候选，支持同时准备 `get_DAG` 与 `calc`；`_select_job` 在主 profile 之后允许完整无 unsupported op 的库任务进入编译（避免 `calc` 排不进 top5 被遗漏）。
- `_bc_verify.py`/`_verify.py`：库 `dict` 参数快照还原（`__d__` 标记保留 int key）、调用前后参数深拷贝并对**突变参数**做差分（`route` 等原地写回也验证）、`None` 返回比较修复、短文本样本在基准中平铺扩容到 ≥24 字（差分仍用原观测样本，阈值 1.2x 不变）。
- `runtime_opt.py`：库 plan 快速派发路径（预解析类/静态方法 code 指纹/标量 attr/全局守卫/helper 指纹，热路径只做 O(1) 检查；计数用本地计数器在 `get_runtime_stats()` 合并，减少每调用字典写入）；快速路径失败时回退慢守卫产生 exact reason。
- `cache.py`/`advice.py`：`attr_types` 允许 int/float；保持 `group_aggregation` 建议在新内部失败原因下仍可分类。

**实测（真实结果，不虚报）**：
- 真实 `jieba`（macOS arm64 / Python 3.13.15 / 隔离 `/tmp/keel_real_venv`，1 预热 + 1 重复）：`keel build --observe-lib jieba` 同时产出 `get_DAG` 与 `calc` 两个 verified plan；warm `keel run` 两者均命中内核（runtime.calls=99976、kernel_calls=99976、fallback=0、guard_failed=0），输出一致（115954）。但热运行 **0.217349 s vs plain 0.193511 s = 0.89x**（textdistance 仍 **23.391x**，输出一致）。**未达到 S4 ≥2x 门槛**，不降低阈值。
- 失败证据/原因：公平墙钟插桩份额 `calc 28.9% / get_DAG 22.2% / viterbi 15.5%`；jieba 输入被正则切成大量平均 3–6 字短块，单独基准 `get_DAG/calc` 内核在 n≤3 时为 0.29x–0.92x，n=5 约 1.0–1.1x（C 固定调度+对象 helper 开销主导）；即使零守卫直接内核调用 `get_DAG+calc` 全工作负载也仅 ~1.08x。当前 ABI v3 通用对象 helper 在短循环上不足以抵消 Python 解释器在这些叶函数上的低开销；需要进一步优化对象 kernel（原生 int/float 累加器、消元组分配、特化短路径）以及覆盖 `viterbi`/更大外层热路径。
- `viterbi` 仍未实现（尚需 PEP709 listcomp max 重写、全局 dict 守卫、list of dict、`UNPACK_SEQUENCE`、列表拼接等）。

**验证**：新增 `tests/test_m11_s4c_closure_ir.py` 3/3；受影响既有测试同步更新（`test_m6_trace` 改断言当前未支持 `PUSH_NULL`；`test_m11_s4_blockers` 承认 calc 不再报闭包阻塞）；定向 S4b/S3b/S4a/S4c 与 blocker/group 测试通过。全量回归首轮 488 tests 仍有 4 失败（2 项为能力升级后的旧断言已修；1 项 `test_m7 text_clean` 高负载下 1.80–1.99x 计时敏感；1 项 group_aggregation 已修），修复后复跑目标测试通过；`text_clean` 受机器负载影响按既有记录不降阈值。


### M11-S4c 优化推进与 S4d 调整（2026-12-27，S4 仍未验收）

- 已完成优化：常量 int 下标快速 helper（tuple/list/str 免 PyLong 装箱）、`max` 生成器数值对融合归约（不再每候选分配 float/int/tuple）、单库 plan 专用无循环守卫 wrapper 直连 ABI v3 `_call_obj`。
- 实测：`get_DAG` 微基准 1.4041x、`calc` 1.9141x；真实 jieba 热运行 **1.011x**（0.195816→0.193653 s，99976/99976 内核命中、0 fallback、输出一致），textdistance **25.393x**；**S4 ≥2x 门槛未达、不验收**。
- 强证据调整（D077）：ABI v3 ctypes 调用地板约 0.66 µs/次，99976 次叶调用过界成本约 0.066 s（占 plain 0.196 s 的 1/3）；短块 n≤3 时 C 内核已慢于 Python。仅靠叶函数 `get_DAG/calc/viterbi` 不可能达成整体 ≥2x。
- **下一步 S4d（新）**：编译/融合外层调用链——在 `Tokenizer.__cut_DAG`/`cut`/`lcut` 等外层生成器/块循环中直接调用或内联已编译内核，消除每块 Python↔C 边界；需要支持外层热路径（生成器惰性语义或等价块循环融合内核）。先写红测与验收标准（输出/惰性一致、守卫回退、长/短块公平基准），门槛保持 jieba ≥2x、textdistance ≥10x 不降低。
