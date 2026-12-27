# Keel 项目总览与开发交接手册

> 更新日期：2026-12-27（Asia/Shanghai）
> 当前基线：`main` 分支，v0.20.0（M13 P0–P6.2 完成；历史发布 `keel-rt 0.19.0` / tag `v0.19.0` 指向 `c8e2315`；v0.20.0 发布与远程状态见 `docs/RELEASE_v0.20.0.md`）
> 本文是“项目全景 + 开发纪律 + 交接清单”。详细规范以 `docs/VISION.md`、`docs/ARCHITECTURE.md`、`docs/CORE1_SPEC.md`、各 `docs/PLAN_M*.md`、`docs/DECISIONS.md`、`findings.md` 为准。

---

## 1. 一句话定位

**Keel 是面向 AI 写代码时代的 Python 性能与验证层：默认安全执行，自动发现热点并下沉为原生机器码，用沙箱、差分/测试、基准与回滚保证“加速不改变行为”；同时提供显式类型的有限核心语言 Core-1，让核心计算可以直接编译成接近 C 的本机代码。**

定位边界：

- **AI/人继续写 Python 语法**；语言只是代号，最终目标是让“用 Python 写法表达的程序”获得接近/超越 C 的执行效率，同时保留 Python 的开发效率与 AI 可生成性。
- **不是重写 Python，不承诺任意 Python 包自动等价编译**。
- **默认假设代码会错**：任何自动优化、迁移、Agent 候选都必须经过静态门禁、差分、测试、沙箱、基准、证据与回滚，不把“AI 聪明”当安全机制。
- 不内置模型、不联网；AI 环节通过外部 Agent 命令 + 证据门禁接入。

## 2. 目标与两条执行路径

### 2.1 总目标

在 `AI 写 Python → 自动验证 → 原生加速 → 实测证据 → 可回滚` 的闭环里，把**热点性能推到接近/超越 C**，并让用户主命令保持极简：`keel run`、`keel build`、`keel optimize`（Core-1 另加 `keel core check/migrate`）。

### 2.2 两条路径

| 路径 | 输入 | 编译/执行方式 | 适用场景 | 当前状态 |
|---|---|---|---|---|
| **普通 Python 热点加速** | 任意可追踪的 Python 脚本 | 沙箱运行 + cProfile/字节码追踪 → 类型化 IR → 受限 C 内核 → 守卫/回退/缓存/AOT | 现有 Python 项目热点函数，不要求改写语言子集 | v0.18.0 完整闭环；只加速追踪到的热点，不整脚本打包 |
| **Core-1 有限核心语言** | 显式类型的 Python 语法子集 | `keel core check` 语法/类型/别名/效应/IR 门禁 → 类型化 CFG IR → 参考解释器 + C11 后端 → `core1-native` 本机机器码 | 纯计算核心、算法、数据计算脚本、AI 受控产出 | v0.19.0 纵向打通（有限核心 v0） |

### 2.3 关键架构组件

- **普通 Python 路径**：`policy/sandbox/runner`（沙箱、配额、资源限制）、`observe/cache/report/advice`（观察/缓存/人话报告/改写建议）、`bytecode_trace/bytecode_ir/bytecode_passes/bytecode_codegen/bytecode_opt`（追踪→IR→优化→C 内核→守卫回退）、`aot.py`（自动 AOT 发现）、`optimize.py` + `agent*`（外部 Agent 候选包、证据、PR/白名单合并、回滚）、`bench/`（真实负载与基线门禁）。
- **Core-1 路径**：`corelang/{syntax,typerep,typecheck,validate,ir,ir_build,ir_opt,ir_range,interp,codegen_c,native,native_cache,detect,agent_gate,migrate}.py`；规范在 `docs/CORE1_SPEC.md`；语料/基准在 `bench/core/`。
- **CLI 主入口**：`keel run`（沙箱/自动原生，4 行摘要）、`keel build`（热点分析+预编译+报告）、`keel optimize`（多轮 AI 优化闭环）、`keel bench`、`keel doctor`、`keel core check/migrate`。

## 3. 开发节奏与工程纪律（必须保持）

1. **计划驱动**：每个阶段先写 `docs/PLAN_M*.md`（目标、非目标、分步、每步测试与验收标准、风险、允许的偏差规则），严格按计划逐步推进。
2. **测试先行**：每步先写红测并提交，确认失败；再实现；禁止先写实现后补测试。
3. **每步验收闭环**：
   - 红测 → 实现 → 定向测试 → **全量回归** → 更新规范/决策/发现/执行日志 → 提交 → 推送 → **CI 六矩阵 success** → 才进入下一步。
   - 不跳步、不合并未验收的步骤。
4. **不放宽门槛**：安全、差分、输出一致性、性能阈值、证据标准不得为了通过测试而放宽。测试夹具口径/平台呈现对齐属于允许修正，但必须写清证据并记录 D/F。
5. **偏差必须有强证据**：确需偏离计划时，先在 `docs/DECISIONS.md` 记编号（Dxxx）与证据，在 `findings.md` 记实测发现（Fxxx），再调整计划。
6. **提交与 CI**：实现提交与文档提交分开（按阶段需要）；推送后等 GitHub Actions 六矩阵（macOS/Ubuntu × Python 3.12/3.13/3.14）全绿。macOS runner 偶发排队超时 cancelled 时用 `gh run rerun <id> --failed` 补跑，不改测试/阈值。docs-only 提交会被 CI `paths-ignore` 跳过。
7. **真实记录**：发布/CI/基准写入 `docs/RELEASE_v*.md`、`progress.md`、`task_plan.md`；不伪造提交、CI、PyPI 或凭证结果。
8. **人话与可恢复**：面向用户的报告与诊断使用中文，失败给原因与可执行改法；关键状态写进仓库文档，方便 cross-session 恢复。

## 4. 已完成什么（里程碑总览）

| 里程碑 | 版本 | 核心成果 |
|---|---|---|
| M0 | 骨架 | 规划、骨架、CLI 基础 |
| M1 | 0.4.0 前 | 安全运行与观察：沙箱、配额、runner、记录/报告 |
| M2 | 0.4.0 前 | 自适应原生加速：热点追踪、C 内核、守卫/回退、缓存 |
| M3 | 0.4.0 前 | 自动证据与验收：差分/fuzz/守卫/基准证据与提案 gating |
| M4 | **v0.4.0** | Agent 闭环：诊断/提案/PR/白名单 auto 合并/回滚；公开 GitHub + MIT + PyPI 首次发布 |
| M5 | **v0.5.0–v0.8.0** | 一键加速器产品化：`keel build/run/optimize` 收敛、主命令人话报告、真加速（数值/列表等）、AI 闭环产品化；PyPI 改名 `keel-rt` |
| M6 | **v0.9.0–v0.12.0** | 字节码特化引擎：追踪/类型化 IR/C 内联、控制流扩展、IR 优化 pass、容器列式布局、向量化/并行、AI 字节码优化闭环、`keel bench` 回归门禁 |
| M7 | **v0.15.0** | 端到端可用性：真实负载与端到端度量、业务行投影列、嵌套循环/常见写法/字符串文本循环、`keel optimize` 多轮闭环、AOT/启动剖析、`keel doctor` 与 CI 矩阵 |
| M8 | **v0.18.0** | 跨平台可靠性：Linux/GCC 兼容、CI 六矩阵可移植性、8 个真实负载 100% 编译（跨函数内联/过滤聚合/批量 I/O）、AOT 自动发现、optimize 一键配置、启动瘦身 |
| M13 | **v0.20.0** | Host + Core-1 双层应用架构：`keel project build/test/run`、Service Runtime 生命周期、能力权限、爬虫/Web API/混合分析三真实示例与真实进程/外部 HTTP 总验收、Host/混合基准与 AI 评测 harness、发布与安装矩阵收尾 |
| M9 | **v0.19.0** | Core-1 纵向：规范与语法/类型/别名/效应门禁、类型化 CFG IR 与参考解释器、C11 后端、`core1-native` 自动分发/缓存/沙箱、record/enum/Result/Option/match + 输入输出边界、Agent 门禁、旧 Python 热函数迁移原型、26 合法/47 非法语料、7 项基准门禁、CI 六矩阵 Core-1 检查与 v0.19.0 发布 |

> 当前发布信息：GitHub `Glittering/keel`；PyPI `keel-rt`（旧名 `keel-runtime-py` 止于 0.4.0）；MIT。最新发布记录见 `docs/RELEASE_v0.20.0.md`（v0.20.0 产物、安装矩阵与发布状态）；历史 v0.19.0 记录见 `docs/RELEASE_v0.19.0.md`。

### 当前已验证数据（v0.20.0 基线，含 v0.19.0 历史数据）

- v0.20.0：M13 真实任务验收 5 tests OK；全新 venv 安装矩阵 macOS Python 3.12/3.13/3.14 全通过；wheel/sdist `twine check` PASSED；全量回归结果见 `docs/M13_PHASE6_RESULT.md`。
- v0.19.0 历史：本地全量回归 447 tests OK（skipped=2）。
- Core-1 定向 M9 套件：75/75 通过。
- Core-1 语料：`core corpus ok: legal=26 invalid=47 total=73`。
- Core-1 原生冒烟：`backend=core1-native output=42`，生成 C 不含 `Python.h`。
- Core-1 基准（7 用例，本机 M4，CPU 最小重复口径）：`geomean_vs_c=1.007`、`geomean_vs_python=27.794`、编译约 0.96s、缓存命中；阈值仍为 vs C ≥0.85x、vs Python ≥1.0x、回退容差 25%。
- 普通 Python 负载（v0.18.0 起）：8/8 负载编译，热端到端几何约 3.0x Python；`group_filter` 约 7.4x、`io_batch` 约 2.45x、`mixed_io` 约 1.89x。
- CI：macOS/Ubuntu × Python 3.12/3.13/3.14 六矩阵实机 success（发布验证 run `51975717550`）。

## 5. 测试水准与质量能力

### 5.1 测试层次

1. **单元/契约测试**：CLI、策略、沙箱、配额、IR/优化器、缓存、报告、AOT、Core-1 语法/类型/IR/后端等；共 447 条 unittest，覆盖 54 个模块。
2. **差分与语义对照**：
   - 普通 Python：解释路径 vs C 内核差分、fuzz、守卫正反例、容器变更重打包；
   - Core-1：参考解释器 vs 纯 Python vs C 原生三方差分，边界/溢出/除零/越界/空数组/递归/输入错误/未知 tag 均有确定语义与测试。
3. **安全与隔离测试**：沙箱后端/降级警告、墙钟/CPU/内存配额、只读/可写目录边界、提案静态白名单、测试保护清单、git 干净/备份/diff/原子写回。
4. **性能门禁**：普通 Python 负载 `bench/run_ci.sh` 与基线；Core-1 `bench/core/run_core_bench.py` 输出确定性 JSON，校验输出一致、几何阈值、相对上次回退；共享机高负载时计时用例允许冷却重跑取证，但**不放宽阈值**。
5. **语料与规范一致性**：`bench/core/corpus` 覆盖合法与非法核心写法，`ci_core1.py --corpus-only` 与 `keel core check` 一致。
6. **发布验证**：版本三处一致、wheel/sdist 构建、`twine check`、全新 venv 安装后 `--version/doctor/core check/build/run` 冒烟、CI 六矩阵、GitHub Release/PyPI 真实状态记录。

### 5.2 当前测试/工程风险

- 性能计时在共享/高负载机器上仍有噪声；Core-1 基准已改为每进程最小 CPU 时间 + CI repeats=5；普通 Python 部分计时用例在负载高时偶发抖动（冷却定向重跑通过，阈值不变）。
- 沙箱：macOS 为 `sandbox-exec`（partial）；Linux `bwrap` 构造已实现，但 README 曾标注“尚未在 Linux 实机验证”，后续需补实机验证与强断言；Windows 不支持。
- `keel optimize`/`build --fix` 不内置模型，需要外部 Agent 配置；AI 候选仍需通过证据门禁与人工/自动合并策略；M13 评测 fixture 不是真实 AI 成功率，真实 AI Agent 未测。
- M13 的 macOS 隔离为 `sandbox-exec` partial、Linux `bwrap` 未在 M13 修订上实机验证；长驻服务/混合任务验收为单机本地回环真实进程测试，不等于生产级长期稳定性。
- M13 已打通 Python Host 调用 Core-1 原生库的混合工程链路（`keel project build/test/run` + `keel.host.core_abi`）；Core-1 自身仍保持有限核心语言，不扩展任意 Python/IO 特性。
- 文档较多且部分历史文件（如 `task_plan.md` 顶部旧状态、README 测试数量描述）存在陈旧风险；本文档作为当前全景入口，后续每阶段收尾应同步更新。

## 6. 当前成熟度与可用边界（判断“能不能上开发”）

| 场景 | 现状 | 建议 |
|---|---|---|
| 纯计算核心/算法/性能敏感脚本用 Core-1 写，`keel build/run` 编译 | **可用** | 适合试点；需接受 Core-1 子集限制，配合回归测试 |
| 现有 Python 项目热点加速 | **可用作辅助工具** | 先用 `keel build` 看中文报告；候选通过项目测试与基准后采用 |
| 用 AI 生成 Core-1 并自动门禁 | **可用（需接线）** | 使用 `agent_gate.render_prompt`/`validate_agent_output` 与 `keel core check`；未接入普通对话自动约束 |
| 作为完整业务/生产服务开发语言替换 Python | **还不行** | 语言覆盖、工程链路、生态与平台验证仍不足 |

Core-1 v0 当前支持：`int/float/bool`、`list[int]/list[float]/list[bool]`、固定字段 record、标签联合 enum、`Result[T, E]`、`Option[T]`、受限 `match`、`if/while/for i in range(...)`、纯函数/递归、`print_int/print_float/print_bool/input_int/input_float`。
Core-1 v0 当前不支持（明确中文诊断）：import、多文件、字符串、dict/set、`list[record]`、闭包/装饰器/默认参数、通用异常、生成器、任意属性/方法调用、切片、元组解包等。

## 7. 接下来的开发安排（建议，尚未正式立项）

> 以下为基于当前能力缺口的 **M10 候选路线**，用于下一步讨论/拍板；正式实施前需按纪律写入 `docs/PLAN_M10.md` 并补每步红测与验收标准。总原则：**优先补齐“真正进入开发”的工程链路，而不是继续扩展无穷无尽的 Python 特例**。

### 目标

把 Core-1 从“可独立运行的性能核心语言原型”升级为“可嵌入真实 Python 项目的加速内核 + 可受控生成的核心子集”，让团队在真实开发中可通过 `keel` 获得确定性收益。

### 候选步骤（每步先写测试/验收标准，再实现）

1. **S1 混合模式与项目接入（最高优先级）**
   - 允许普通 Python 项目直接调用 Core-1 原生内核（生成可加载库/C ABI/绑定层），保持输出/错误语义一致，失败可回退。
   - 目标用法：Python 业务代码不改主流程，仅把热点函数/内核替换为 Core-1 编译产物。
   - 验收：最小真实 Python 项目示例、差分/边界测试、性能基准、打包/卸载不污染工作区。
2. **S2 Core-1 语言子集扩展（有边界地扩）**
   - 多文件/模块与 import 的受限形式、字符串、`list[record]`、文件/标准流边界；保持静态可检查、零动态语义。
   - 每项能力必须有合法/非法语料与参考解释器/C 后端三方一致测试；不引入无法静态约束的动态特性。
3. **S3 迁移与 Agent 工作流产品化**
   - 扩展 `keel core migrate` 覆盖更多常见纯函数/模块模式；把 `keel optimize`/Skill 的提示词、候选门禁、证据与报告串成一键工作流；不支持项仍逐条中文原因。
4. **S4 工程化与平台验证**
   - 项目级 `keel build/run`（目录/配置/增量编译/缓存失效策略）、调试定位（源码行号映射/错误归因）、Linux `bwrap` 实机验证、性能门禁抗噪声与发布自动化。
5. **S5 真实试点与发布**
   - 选一个真实数据/计算型小项目做端到端试点（开发→`keel build`→优化→CI→回归），用真实基准与缺陷记录验收；发布 v0.20+ 并固化文档/决策/发现。

### 明确不做（避免跑偏）

- 不追求“任意 Python 包全自动等价翻译”；
- 不为通过测试放宽差分/安全/性能阈值；
- 不在没有红测与验收标准时直接堆实现；
- 不把未经验证的实验能力包装成“生产可用”。

## 8. 文档地图与维护规则

| 文档 | 作用 | 何时更新 |
|---|---|---|
| `docs/VISION.md` | 第一性原理、定位、承诺/不承诺 | 方向调整时 |
| `docs/PLAN.md` | 初始总规划、M0–M4 验收 | 历史基线，一般不改 |
| `docs/PLAN_M5..M9.md` | 各阶段计划、验收标准、执行记录 | 阶段新增/收尾 |
| `docs/CORE1_SPEC.md` | Core-1 语法/语义/诊断码/IR/运行时规范 | 任何 Core-1 能力变化 |
| `docs/ARCHITECTURE.md` | 系统架构、组件、数据对象、时序 | 架构/模块变化 |
| `docs/DECISIONS.md` | 关键决策 D001–D065（含证据、代价、边界） | 每个非平凡决策 |
| `findings.md` | 实测发现 F001–F055（踩坑、夹具、性能证据） | 每个重要发现 |
| `progress.md` | 执行日志（每步红测/实现/验证/CI） | 每步收尾 |
| `task_plan.md` | 当前执行工作记忆 | 每次推进/阶段切换 |
| `docs/RELEASE_v*.md` | 发布证据（产物、哈希、冒烟、CI、PyPI） | 每次发布 |
| `skills/keel/SKILL.md` | 编码 Agent 使用说明与 Core-1 门禁 | 用法变化 |
| `docs/PROJECT_OVERVIEW.md` | 本文：全景与交接 | 每阶段收尾/重大方向调整 |

**提交前检查**：`git status --short`；测试通过；文档同步；不覆盖用户文件；提交身份 `git -c user.name="keel" -c user.email="keel@localhost" commit`；推送后看 CI。

## 9. 接手/继续开发操作清单

### 9.1 必读顺序

1. 本文 `docs/PROJECT_OVERVIEW.md`
2. `docs/VISION.md`、`docs/ARCHITECTURE.md`、`docs/CORE1_SPEC.md`
3. `docs/PLAN_M9.md` + `docs/RELEASE_v0.19.0.md`（当前基线）
4. `docs/DECISIONS.md` 最近 D063–D065、`findings.md` 最近 F053–F055、`progress.md` 尾部
5. 要动哪块，先读对应测试（`tests/test_m9_*.py` 或 `tests/test_m8_*.py`）

### 9.2 常用命令

```sh
cd /Users/Zhuanz/Documents/trae_projects/keel

# 定向测试（快）
PYTHONPATH=python/src .venv/bin/python -m unittest tests.test_m9_release
PYTHONPATH=python/src .venv/bin/python -m unittest tests.test_m9_core_spec tests.test_m9_core_types tests.test_m9_core_ir tests.test_m9_core_native tests.test_m9_core_cli tests.test_m9_core_data tests.test_m9_core_agent tests.test_m9_release

# 全量回归（约 5–8 分钟）
PYTHONPATH=python/src .venv/bin/python -m unittest discover -s tests

# Core-1 语料 + 原生冒烟 + 基准门禁
PYTHONPATH=python/src .venv/bin/python bench/core/ci_core1.py --corpus-only
PYTHONPATH=python/src .venv/bin/python bench/core/ci_core1.py --smoke-only
PYTHONPATH=python/src .venv/bin/python bench/core/run_core_bench.py --baseline bench/core/baseline.json --repeats 5 --warmup 1

# CI 查看与补跑
gh run list -R Glittering/keel --limit 4 --json databaseId,headSha,status,conclusion
gh run view <id> -R Glittering/keel --json status,conclusion,jobs --jq '{status,conclusion,jobs:[.jobs[]|{name,status,conclusion}]}'
gh run rerun <id> -R Glittering/keel --failed
```

### 9.3 发布前检查

- 版本三处统一：`python/pyproject.toml`、`python/src/keel/__init__.py`、`python/src/keel/cli.py` 的 `STAGE`
- 全量测试 + 定向门禁 + 基准通过；文档/发布记录更新
- `.venv/bin/python -m build python --outdir <dist>` + `.venv/bin/twine check <dist>/*`
- 全新 venv 安装 wheel 后冒烟 `keel --version`、`keel doctor`、`keel core check`、`keel build/run`
- 提交推送 → CI 六矩阵 success → 打 tag/推 tag → GitHub Release（附 wheel/sdist）→ `twine upload` → 回填真实证据
- 不伪造凭证或成功；失败/未执行项如实记录