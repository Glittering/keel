# Keel M9 S6–S8 执行计划（Core-1 v0 收尾）

> 状态：**全部完成（S6、S7、S8 已完成，v0.19.0）**。纪律：每个子步先写/提交红测 → 确认失败 → 实现 → 定向测试 → 全量回归 → 更新 `CORE1_SPEC.md` / `DECISIONS.md` / `findings.md` / `PLAN_M9.md` → 提交推送 → CI 六矩阵成功 → 验收后再进下一步。不得跳步，不得放宽安全/差分/性能阈值。
>
> 基线：`main` = `27d1938`，v0.18.0，S1–S5 已完成。S6–S8 完成后统一升 `0.19.0`。

## S6 Core-1 v0 数据扩展与基础外部边界

测试文件：`tests/test_m9_core_data.py`（红测先提交，确认失败后实现）。

### S6.1 语法与语义契约

- 顶层 `class` 仅允许两类声明，其余仍报 `core.syntax.class`：
  - **record**：`class Point:`，体内仅 `字段: 类型` 注解（标量或已声明 record），至少 1 个字段，字段名唯一。
  - **enum**：`class Shape:`，体内仅嵌套 `class Variant:`；variant 体内为字段注解（标量或 record）或 `pass`（无载荷变体）；variant 名唯一。
- 类型标注新增：
  - record 名（如 `Point`）
  - `Result[T, E]`、`Option[T]`（T/E 仅允许标量或 record）
  - `list[...]` 仍仅标量元素（拒绝 record/enum 列表）
- 值语义：record / enum / Result / Option 赋值、传参、返回均复制；record 可嵌套 record，禁止 record/enum 递归环；禁止函数返回 `None`/动态值；`main` 仍返回标量。
- 字段访问：`p.x` 读、`p.x = v` 写、`p.x += v`；支持嵌套链 `p.inner.x`。枚举仅经 `match` 解构，不做字段访问/比较/算术。
- 枚举构造：`Shape.Circle(2.0)`、`Shape.Empty()`；Result/Option 构造：`Ok(v)`/`Err(e)`/`Some(v)`/`Nothing()`，必须由类型上下文确定具体 `Result[T,E]`/`Option[T]`，否则报 `core.type.untyped_result` / `core.type.untyped_option`。
- 受限 `match`：
  - 仅允许 subject 为变量 Name；case 仅位置模式 `case Shape.Circle(r):`、`case Ok(v):` 或 `case Nothing():`；不支持 guard/字面量/通配 `_`/`case _`/OR 模式。
  - 静态穷尽检查：每个 variant 恰好一次；未知 variant、重复、字段数不匹配均拒绝并给中文诊断。
  - 运行时兜底：C 生成 `switch/if` 校验 tag，未知 tag 触发确定性错误 `core.runtime.invalid_tag`（解释器同样）。
- 基础边界（仅 `main` 可调用，纯函数/普通函数内调用报 `core.effect.pure_function`）：
  - `print_int(x: int) -> void`、`print_float(x: float) -> void`、`print_bool(x: bool) -> void`（stdout extern，与现有 `print` 格式一致）。
  - `input_int() -> int`、`input_float() -> float`（stdin 每行一个值；EOF/格式/范围错误统一 `core.runtime.input_error`）。
  - extern 作为独立 IR 指令 `extern`，优化器不得删除、内联、移动、重排。
- 诊断码：新增 `core.type.record_field_type`、`core.type.record_cycle`、`core.type.record_arity`、`core.type.record_field`、`core.type.enum_variant`、`core.type.enum_arity`、`core.type.enum_duplicate`、`core.type.match_subject`、`core.type.match_pattern`、`core.type.match_exhaustive`、`core.type.match_duplicate`、`core.type.untyped_result`、`core.type.untyped_option`、`core.runtime.invalid_tag`、`core.runtime.input_error`；全部同步 `docs/CORE1_SPEC.md`。

### S6.2 IR / 解释器 / C 后端

- IR（schema 仍 `keel.m9.coreir.v1`，空声明不写入 JSON，保持 S3 兼容）新增：`records`、`enums` 声明表；指令 `record_new`、`field_get`、`field_set`、`variant_new`、`variant_tag`、`variant_get`、`extern`；终止符 `fail`（错误码）。
- 类型规范字符串：`record:Name`、`enum:Name`、`Result[T,E]`、`Option[T]`。
- C 后端：
  - record → 固定字段 C struct（按依赖拓扑输出 typedef）；嵌套 record 按值内嵌。
  - enum → `int32_t tag` + 具名 variant payload union/struct；unit variant 只写 tag。
  - `Result[T,E]` / `Option[T]` → 每具体类型生成固定 tagged struct typedef。
  - 字段/构造/解构/复制全部按 C 值语义生成；不引入通用对象系统。
- 解释器：深拷贝保证值语义；`variant_tag`/`variant_get` 校验未知 tag 报 `core.runtime.invalid_tag`；`interpret(..., stdin_text="")` 支持输入注入；`run_native(..., input_text=None)` 支持子进程 stdin 注入。
- 范围分析：非数值类型保守为 top，不报错、不错误优化；S4 基准路径不变。

### S6.3 先写测试（验收标准）

`tests/test_m9_core_data.py` 至少覆盖：
1. record 构造/字段读写/嵌套读写/按值传参返回/赋值互不影响；C/解释器/手写 Python 参照三方一致。
2. 嵌套 record 合法；递归 record 拒绝并给中文诊断（`core.type.record_cycle`）。
3. enum 构造 + 穷尽 match；缺分支/重复分支/未知 variant/未知标签运行时兜底（用篡改 IR 或构造非法 IR 测试）全拒绝。
4. Result/Option 构造 + 穷尽分支；未定类型上下文拒绝；C/解释器/手写 Python 参照一致。
5. `print_int/print_float/print_bool` 与 `print` 输出一致；`input_int/input_float` 正常读入及 EOF/非法/溢出统一 `core.runtime.input_error`；普通函数调用 extern 被 `core check` 拒绝。
6. 类型错误中文诊断：record 字段类型/arity、enum payload 类型、match 字段数、list[Record] 拒绝等。
7. 优化器不删除/移动 `extern`：含两次 `input_int` 且顺序敏感的程序，优化前后 IR 指令顺序一致，解释器/C 输出按输入顺序。
8. 性能：结构化记录/枚举过滤聚合基准（Core-1 vs 同算法 `clang -O3` C 参考）几何 ≥0.85x（本机配对中位数）；S4 五基准相对 C 不回归（门槛不变）。
9. `docs/CORE1_SPEC.md` 含新增语法/语义/运行时错误码，且 `RUNTIME_ERROR_CODES` 全部出现在文档中。

验收：新测试全绿；S1–S5 全部既有测试不回归；全量回归通过；性能门槛达标；更新文档与 D/F；提交推送后 CI 六矩阵 success。

## S7 Agent Core-1 工作流与旧 Python 热函数迁移原型

测试文件：`tests/test_m9_core_agent.py`。

### S7.1 计划内容

1. **Agent 门禁**：
   - `keel.corelang.agent_gate`（或等价模块）提供只输出 Core-1 的提示词模板/摘要与校验入口：`validate_agent_output(source)` 通过 `keel core check`（语法+语义）判定；合法返回 `ok=True` + 可编译；非法返回 `ok=False` + 结构化中文违规项/改法，且不写工作区。
   - `skills/keel/SKILL.md` 增加 Core-1 生成入口说明：Agent 必须先过 `keel core check`，非法不得进入编译/合并。
2. **迁移原型** `keel core migrate FILE --function NAME [--json] [--apply|--out DIR]`：
   - 仅做 AST 可证明的纯计算函数子集（与 S6 Core-1 对齐），至少覆盖 5 类：标量循环、数组循环、条件/聚合、纯递归、含 record/Result 或输入输出的边界组合（含 record 构造/字段聚合至少 1 类）。
   - 支持类型标注的 Python 函数直接生成 Core-1 候选函数 + `main` 测试入口；不支持写法逐条中文原因（动态 dict/set、闭包/嵌套函数、异常、属性方法调用、生成器、默认参数、import、字符串等），不伪造成功。
   - 候选前不改源文件；默认仅打印候选/JSON；`--out DIR` 输出候选文件；`--apply` 写回源文件前保留现有 M4 保护/白名单/证据门禁（备份/差异/校验），失败不改源文件。
   - 生成候选必须通过 `keel core check`；测试内用参考解释器/C 原生/原 Python 执行三方对照输出与结果一致。
3. **`keel optimize` 集成**：
   - 对不可编译热点中适合 Core-1 迁移的函数，在 `optimize` 提示词/报告中加入 Core-1 规范摘要、`keel core check` 命令和迁移目标；原有证据管线/保护规则不变，`tests/test_m7_optimize.py`、`tests/test_m8_optimize.py` 不回归。
4. **端到端**：旧 Python 纯计算脚本经 `keel core migrate --out` 产出 Core-1 版后，`keel build/run` 走 `backend=core1-native`，输出与原 Python 一致，记录真实基准数字。

验收：`tests/test_m9_core_agent.py` 全绿；至少 5 类迁移可编译且输出一致；非法候选零进入编译/合并；不修改工作区默认行为；全量回归通过；文档/D/F；CI 六矩阵 success。

## S8 语料、基准、CI 六矩阵与 v0.19.0 发布收尾

测试文件：`tests/test_m9_release.py`。

### S8.1 计划内容

1. **语料库**：`bench/core/corpus/` 或测试内组织 Core-1 合法/非法语料（合法 ≥25 条、非法 ≥30 条，覆盖语法/类型/别名/效应/数据/match/边界），测试断言数量与类别覆盖且与 `keel core check` 判定一致。
2. **基准与门禁**：5+ Core-1 基准脚本（含 S4 五基准 + record/enum 结构化基准）；`bench/core/run_core_bench.py` 输出确定性 JSON（schema `keel.m9.corebench.v1`）：相对 C/Python 几何、编译耗时、缓存命中/热启动；门禁在回退、输出校验不匹配、性能回退时非 0 退出；CI 中按 `@perf_gate`/不依赖绝对计时的纪律接入。
3. **版本与文档**：`python/pyproject.toml`、`python/src/keel/__init__.py`、`python/src/keel/cli.py` 三处 `0.19.0`；README/CORE1_SPEC/ARCHITECTURE/DECISIONS/findings/progress/task_plan 更新 Core-1 状态、用法、限制、与普通 Python 分界；`PLAN_M9.md` 标记 S6–S8 完成。
4. **CI**：`.github/workflows/ci.yml` 六矩阵（macOS/Ubuntu × 3.12/3.13/3.14）保留 doctor、全量 unittest、`bench/run_ci.sh`，新增 Core-1 合法/非法语料检查、原生编译冒烟（Linux gcc / macOS clang 真编译）、Core-1 bench 门禁；推送后实机 runner 记录 run id 并等待六矩阵 success。
5. **发布产物**：`python -m build` 生成 wheel/sdist + `twine check`；全新 venv 安装 `keel-rt 0.19.0` 后 `keel --version/doctor/core check/build/run` 冒烟；按真实凭证打 tag/推送、创建 GitHub Release、上传 PyPI（无凭证项如实记录未执行，不伪造）。

验收：`tests/test_m9_release.py` 全绿；全量回归通过；Core-1 bench 门禁通过；CI 六矩阵实机 success；发布产物/tag/Release/PyPI 记录真实完整（缺凭证则明确记录待补）。

---

## 9. 执行记录

- 2026-12-26：**S6 完成**。红测 `36ac706` 已提交并确认失败；实现覆盖 record/enum/Result/Option/受限 match 与 print_*/input_* 外部边界，`corelang/typerep.py` 共享类型、C 后端固定 struct/tagged union/Result/Option typedef、解释器深拷贝与 stdin 注入、范围分析保守兼容、规范文档全部新增码与示例。测试夹具两处修正（冻结 `Inst` 用 `dataclasses.replace`；C 基准参考补 `floor_mod` 对齐 Core-1 `%`）未放宽任何门槛。验证：`tests.test_m9_core_data` 12/12、S1–S5 定向 57/57；全量 `/tmp/keel_m9_s6_full.log` 429 tests 仅既有 `io_batch` 高负载计时抖动失败，冷却定向重跑 `/tmp/keel_m9_s6_rerun.log` 通过。记录 D063/F053；版本保持 0.18.0。下一步：提交推送并验证 CI 六矩阵，随后启动 S7（先写 `tests/test_m9_core_agent.py` 红测）。
- 2026-12-26：**S6 CI 实机**：`f1279e8` + `9439d44` 推送 `main`，run `51959778015` 六矩阵全部 success（macOS 队列超时后用 `--failed` 补跑）。S6 验收通过，下一步 S7。

- 2026-12-26：**S7 完成**。红测 `7e8e3fd`；Agent 门禁（`agent_gate.py`）、迁移原型（`migrate.py` + `keel core migrate` 默认/json/--out/--apply）、optimize/skill 引导完成；`tests.test_m9_core_agent` 9/9、定向 89/89、全量 438 tests OK skipped=2；实测 `sum_linear(50000000)` 迁移后 48.8x（0.8209s → 0.0168s，输出一致）；记录 D064/F054。下一步：提交推送验证 CI 六矩阵，然后进入 S8。
- 2026-12-26：**S7 CI 实机**：`e8f213a` + `b512b44` 推送 `main`，run `51969085805` 六矩阵全部 success（一次全绿）。S7 验收通过，下一步 S8。


## S8 执行记录（完成）

- 红测：`tests/test_m9_release.py` 先提交 `46818f4` 并确认失败。
- 实现：语料 `bench/core/corpus`（26 legal + 47 invalid）、基准 `bench/core/{bench_manifest.json,baseline.json,cases,c_ref,py_ref,run_core_bench.py,ci_core1.py}`；版本 `0.19.0` 三处统一；CI 新增 Core-1 语料/原生冒烟/基准门禁；文档与发布记录 `docs/RELEASE_v0.19.0.md`。
- 夹具修正：`structured_enum_shapes.c` 输出 `%.1f` 对齐 Core-1/Python `6375000.0`（不改 expected/阈值/计算）。
- 验收（已完成）：全量 447 tests OK (skipped=2)；wheel/sdist `twine check` PASSED；全新 venv 安装 `keel-rt 0.19.0` 冒烟通过；提交 `c8e2315` 推送后 CI run `51975717550` 六矩阵 success；tag `v0.19.0`、GitHub Release 与 PyPI `keel-rt 0.19.0` 发布并验证。发布记录见 `docs/RELEASE_v0.19.0.md`。
