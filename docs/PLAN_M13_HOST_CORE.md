# Keel M13 实施计划：Host + Core-1 双层架构

> 制定日期：2026-12-27
> 对应审计：`docs/AUDIT_M13_PHASE0.md`
> 总目标：建立 Host（Python 应用层）+ Core-1（原生计算内核层）+ Keel 平台层，让 AI 能构建完整软件，同时自动把适合的计算部分编译为原生代码；关键性能优势来自 Core-1，完整应用能力来自 Host，不让 Core-1 成为应用开发上限。
> 执行纪律：每个小任务 **先写红测 → 明确验收标准 → 实现 → 跑定向测试 → 回归 → 记录结果 → 独立 Git commit**；未通过验收不进入下一项。生产代码修改只围绕当前小任务，不顺手扩大范围。

## 0. 当前状态与阶段门

- [x] **M13-P0 代码审计与架构基线**（已完成，2026-12-27，仅新增 docs，不改生产代码）
- [x] **Phase 1：Host 与 Core-1 最小互操作**（已完成，2026-12-27，`docs/M13_PHASE1_RESULT.md`）
- [x] Phase 2：Keel 双层项目结构（已完成，2026-12-27，`docs/M13_PHASE2_RESULT.md`）
- [x] Phase 3：Host 应用开发能力（爬虫 / Web API / 混合计算）
- [x] Phase 4：Service Runtime 与能力授权（P4.1、P4.2、P4.3 已完成，出口门通过）
- [x] Phase 5：AI 项目构建与优化工作流（P5.1、P5.2 已完成）
- [x] Phase 6：完整回归、性能评估与三大真实任务总验收（P6.1、P6.2 已完成）

**阶段门规则**：每个 Phase 内按任务顺序串行；当前任务的测试和验收全部通过并提交 commit 后，才把下一任务设为 `in_progress`。遇到与审计/计划冲突的重大证据（例如 ABI 方案必须改变、平台能力不可实现）时，先停止实现，记录证据、影响范围、备选方案，得到确认/写入决策记录后再调整，不得静默降低验收门槛或跳过测试。

## 1. 固定工程规则

1. **测试先行**：每个任务先提交测试（红测）或在实现前先运行测试确认失败原因正确；测试必须包含正常路径、边界、错误路径、安全边界、回归风险（适用时）。
2. **阶段验收产出**：修改文件列表、设计变更说明、测试用例、测试命令与结果、未通过/跳过项及原因、已知问题、性能数据（适用时）、独立 Git commit。
3. **复杂度控制**：优先复用现有模块；新逻辑放独立模块（如 `host/`、`project/`、`service/`），不继续把所有代码堆进 `cli.py`；不做超前抽象/通用 FFI/多 Host 语言。
4. **向后兼容**：保留并回归现有 `keel core check/migrate/build/run`、`keel run/build/optimize/bench/internal`、M9/M10/M12 行为与基准口径；不改变 Core-1 语言语义。
5. **诚实记录**：不伪造测试/AI 统计/性能结果；平台不支持或未实机验证的能力必须写明；不可用“代码写完”作为验收。
6. **Git 纪律**：每任务验收后检查 diff → 跑相关测试/回归 → 独立 commit，message 说明解决的问题和修改原因；未经确认不动主线或重写稳定模块。

## 2. 任务总览

| 任务 | 阶段 | 核心交付 | 红测/验收文件 | 状态 |
|---|---|---|---|---|
| M13-P0 | Phase 0 | 审计报告、架构基线、计划 | `docs/AUDIT_M13_PHASE0.md`、本文件 | 已完成 |
| M13-P1.1 | 1 | ABI 契约/错误码/符号命名/红测 | `tests/test_m13_core_abi.py` | 已完成 |
| M13-P1.2 | 1 | `--emit-lib` 动态库/头文件/manifest + 每调用运行时上下文 | 同上 + 现有 Core-1 测试 | 已完成 |
| M13-P1.3 | 1 | Python Host 绑定 + 类型/长度/布局预检 + 错误映射 | 同上 | 已完成 |
| M13-P1.4 | 1 | 数组/错误/内存/并发/sanitizer/旧路径验收 | 同上 + 回归集 | 已完成 |
| M13-P1.5 | 1 | 固定 record 按值 ABI 与布局测试 | `tests/test_m13_core_abi.py` | 已完成 |
| M13-P2.1 | 2 | 项目清单格式/发现/结构红测 | `tests/test_m13_project.py` | 已完成 |
| M13-P2.2 | 2 | 构建图、内核声明解析、统一 `keel project build` | 同上 | 已完成 |
| M13-P2.3 | 2 | 统一 `keel project run/test` + 旧命令回归 | 同上 + 旧测试 | 已完成 |
| M13-P3.1 | 3 | 依赖声明/检查、显式权限 + 爬虫示例 | `examples/m13_crawler/`、`tests/test_m13_host_apps.py` | 已完成 |
| M13-P3.2 | 3 | 纯 Host Web API 示例与生命周期验收 | `examples/m13_web_api/`、同上 | 已完成 |
| M13-P3.3 | 3 | Host+Core-1 混合计算 API 示例与链路基准 | `examples/m13_mixed_analytics/`、同上 | 已完成 |
| M13-P4.1 | 4 | 独立 Service Runtime 生命周期管理 | `tests/test_m13_service.py`、`examples/` 服务 fixture | 已完成 |
| M13-P4.2 | 4 | 能力授权模型 + macOS/Linux 隔离测试 | `tests/test_m13_capabilities.py` | 已完成（Linux 实机未测，见 Phase 4 文档） |
| M13-P4.3 | 4 | Batch 回归、崩溃/重启/端口/长稳测试 | `tests/test_m13_service.py`、旧测试 | 已完成（Phase 4 出口门通过） |
| M13-P5.1 | 5 | AI 工作流、项目模板、`skills/keel` 文档 | 文档检查测试、`examples/` 模板 | 已完成（模板 `templates/m13_host_app`） |
| M13-P5.2 | 5 | AI 项目构建评测 harness 与真实指标 | `bench/m13_ai/`、`tests/test_m13_ai_eval.py` | 已完成（fixture 仅 CI 确定性检查，真实 AI 未接入/未测） |
| M13-P6.1 | 6 | 保留 A 类 Core-1 基准 + 新增 B/C 类基准报告 | `bench/` 报告、`tests/test_m13_bench.py` | 已完成 |
| M13-P6.2 | 6 | 三大真实任务总验收、全量回归、发布/文档收尾 | 全量测试 + 验收报告 | 已完成 |

---

## 3. Phase 1：Host 与 Core-1 最小互操作

**Phase 目标**：Host Python 进程内稳定调用 Core-1 函数，传 int/float/bool、固定类型一维数组、返回计算结果；类型错误执行前发现；无泄漏/悬空引用；重复/并发调用安全；接口清晰可扩展。
**技术基线**：按审计报告推荐，新增共享库 C ABI + ctypes 绑定 + 固定头文件/manifest + 每调用运行时上下文；保留现有独立可执行文件模式用于批处理和旧命令。若 P1.1 红测/实现发现不可克服问题（例如平台符号/运行时约束），必须记录证据并确认后再改方案。

### M13-P1.1 ABI 设计与红测（已完成）
- **做什么**：写 ABI 契约文档（符号命名、固定宽度类型、状态码/错误码表、缓冲区所有权/容量/长度规则、manifest schema `keel.m13.coreabi.v1`、导出可见性）、先写 `tests/test_m13_core_abi.py` 全套红测（正常/边界/错误/预检/内存/并发/回归占位），明确测试运行命令和验收阈值（重复调用次数、线程数、大数组规模、内存增长阈值）。
- **验收**：
  - 红测先运行并记录失败原因（缺少 `--emit-lib`/绑定模块/符号）；测试本身无语法/导入错误导致假失败；
  - ABI 文档写明：Host 拥有输入/输出缓冲区；Core 不返回需跨分配器释放的内存；输出用 Host 缓冲区+容量+实际长度；错误码从 per-call 上下文读取；不导出全局可变状态；
  - 确认不进入 C 调用前即可触发类型/形状/长度错误（设计可测）。
- **不许做**：不改生产代码；不把测试写成只检查文件存在；不提前实现。

### M13-P1.2 `--emit-lib` 代码生成与 C ABI 运行时上下文（已完成）
- **做什么**：
  - `codegen_c.py`/`native.py` 增加共享库生成路径（库文件+`core1.h`+ABI manifest）；导出 `keel_core1_` 前缀符号，内部 helper 保持 static/隐藏；保持现有 `compile_core()`/`main` 行为不变。
  - 将 C 运行时全局 `core_err_jmp/core_err_code/core_err_msg/core_allocs` 改为线程局部 per-call 上下文（`_Thread_local` 或显式上下文），导出函数入口 setjmp/清理/恢复；错误不打印 stderr、不 exit；分配使用 per-call 清理；`core_cleanup()` 可重复/按调用清理。
  - 支持标量 int/float/bool 参数与返回、1D `list[int/float/bool]` 输入 `(ptr,len)`、输出 `(ptr,cap,out_len)`、返回状态码；空数组/NULL/负长度/容量不足有确定错误码。
  - 建立共享库缓存条目与校验（复用 native_cache key 思路，校验库/头文件/manifest 哈希及导出符号；篡改拒绝并重建）；CLI 增加 `keel core build FILE --emit-lib OUT_DIR`（或等价入口）并保留旧参数行为。
- **验收**：
  - 红测中 ABI/数组/错误/缓存/符号检查通过；`nm`/导出检查仅预期前缀符号；
  - 现有 Core-1 可执行文件 `build/run` 输出/结果文件/错误码一致；现有 Core-1 定向测试不回归；
  - 生产代码改动有编译/类型错误诊断，不静默成功。

### M13-P1.3 Python Host ABI 绑定与类型预检（已完成）
- **做什么**：新增 `keel.host.core_abi`（模块路径按实现统一）：
  - 加载 manifest、校验 ABI 版本/平台/符号，`ctypes.CDLL` 加载动态库；按 manifest 生成强类型函数代理；
  - 调用前显式预检：参数数量、标量类型（int 不接受 float/bool 冒充，float 按声明，bool 严格）、int64 范围、数组元素类型/1D/长度、输入输出方向/容量；抛 `CoreAbiTypeError` 等明确异常，禁止隐式转换；
  - 提供显式输入/输出数组容器或 buffer-protocol 校验（明确 dtype/shape/长度；调用期间保持引用），返回结果和结构化 `CoreRuntimeError`（含错误码/消息）；
  - 保证绑定层是正常调用入口；不暴露绕过预检直接拼 symbol 的公开便捷 API（内部裸 ctypes 仅实现细节）。
- **验收**：全部预检测试通过且错误在 C 调用前触发（用故意无符号/带计数 fixture 验证）；正常标量/数组返回与 Python/Core-1 解释器参考一致；错误码映射正确。

### M13-P1.4 数组/错误/内存/并发验收与回归（已完成）
- **做什么**：补齐大数组（≥100k）、空/边界值、容量不足、连续错误恢复、重复调用（2000–5000 次）内存、线程并发（≥4 线程，多调用、含错误隔离）测试；在可用平台运行 ASan/UBSan fixture；对比 subprocess 文本协议与进程内 ABI 的 100k 数组调用耗时；跑现有 Core-1/权限/CLI 定向回归。
- **验收**：
  - 测试全绿且内存增长在文档阈值内（记录真实 measured 值，不编造）；
  - 并发结果无串线/无崩溃；sanitizer 无报告（不可用平台记录原因并保留常规测试）；
  - 性能数据真实记录，in-process 路径总耗时/重复调用不劣于 subprocess 协议（若出现反例须分析证据，不得删测试掩盖）；
  - 独立 commit。

### M13-P1.5 固定 record ABI 与布局测试（已完成）
- **做什么**：在标量+数组稳定后，为固定字段 record（含嵌套非递归）增加按值传递 ABI 声明/头文件/manifest 布局信息与 ctypes Structure 映射；对非法/递归/不支持字段在静态阶段拒绝；补充布局/对齐/读写测试。
- **验收**：record 值传递/返回/嵌套读写正确，header/manifest/ctypes 布局一致；非法 record 诊断清晰；现有测试不回归。
- **Phase 1 出口门**：P1.1–P1.5 全通过；更新文档记录 ABI v1 能力和已知限制；单独提交 Phase 1 阶段汇总，才开始 Phase 2。

---

## 4. Phase 2：Keel 双层项目结构

**Phase 目标**：一个 Keel 项目可同时管理 Host 与 Core-1：项目识别、Host 入口、内核声明、构建、依赖关系、统一 `build/run/test`、错误定位与可重复构建。
**建议结构**（具体字段在 P2.1 红测/决策记录确认）：
```text
my_project/
  keel.toml            # 或经审计确认的等价格式；需解决 Python 3.10 TOML 读取问题
  host/
    main.py
    requirements.txt   # 可选/按 Phase 3 依赖设计
  kernels/
    metrics.core       # 或 .py Core-1 候选；内容须通过 core check
    risk.core
  tests/
    test_host.py
    test_kernels.py
```

### M13-P2.1 项目清单与发现红测（已完成）
- **做什么**：先写 `tests/test_m13_project.py` 红测：纯 Host、纯 Core-1、混合、多内核、缺失内核、ABI 类型不匹配、编译失败、缓存失效、干净重建、项目识别/配置解析错误；确定清单格式/字段、扩展名约定（`.core` 与 `.py` 兼容，不破坏旧文件）、Host 入口配置、内核声明、测试入口与依赖关系表达；若选 `keel.toml`，记录 Python 3.10 读取方案（如条件依赖 `tomli`）并在实现前确认依赖变更。
- **验收**：红测覆盖上述场景并明确失败原因；清单 schema/错误诊断/接受标准写入计划或 ABI/项目文档；不提前改生产代码。

### M13-P2.2 项目构建图与统一 `keel project build`（已完成）
- **做什么**：新增项目模块（不复用/膨胀 `cli.py`）：解析清单、发现 Host 与内核、建立 Host→内核依赖图、调用 Phase 1 的共享库编译与缓存、校验 ABI manifest 与 Host 绑定、输出构建产物目录、统一错误报告（模块/文件/接口/错误码/改法提示）；支持多内核、缺失内核、编译失败、ABI 不匹配、缓存失效、干净环境重建；`keel project build [DIR] [--json?]` 入口。
- **验收**：测试通过；纯 Host/纯 Core-1/混合/多内核项目可构建；构建结果可重复（同输入哈希/产物一致）；错误能定位到具体模块和接口；旧 `keel core build` 和普通 Python 运行不受影响。

### M13-P2.3 统一 `keel project run/test` 与旧路径回归（已完成）
- **做什么**：实现 `keel project run [DIR] [-- args]`（Batch 模式，默认最小权限；Host 通过 manifest/绑定调用内核）和 `keel project test [DIR]`（项目 tests 执行并汇总）；支持纯 Host、纯 Core-1、混合项目；保留旧命令；补充旧路径回归测试。
- **验收**：三种项目均可一条命令运行/测试；混合项目结果与纯 Python 参考一致；旧 `keel core ...`、`keel run/build/optimize` 测试通过；构建/运行错误可读可定位；独立 commit，Phase 2 出口门通过后再进 Phase 3。

---

## 5. Phase 3：Host 应用开发能力

**Phase 目标**：证明 Keel 可以构建普通完整软件应用，不重新发明生态；先保证完整应用正确运行，再优化适合的计算部分。所有示例项目必须真实运行测试，不能只检查生成代码。
**场景约束**：不修改 Core-1 语法来实现这些功能；所有网络/写入使用显式权限声明；优先用 Python 标准库（`urllib.request`、`html.parser`、`http.server`、`json`、`sqlite3` 等）降低外部依赖；需要第三方库时走项目依赖声明/检查。

### M13-P3.1 Host 依赖/权限与爬虫示例（已完成）
- **做什么**：
  - 增加最小项目依赖声明/检查（例如 `host/requirements.txt` 或清单字段）：构建/运行时检查缺失依赖并给明确错误；提供受控安装入口或明确声明使用当前环境（设计以安全/I/O 范围最小为准；不得静默联网安装）；记录依赖白名单基础。
  - 新增 `examples/m13_crawler/` 完整爬虫：HTTP 请求、URL 处理、HTML 解析、内容提取、JSON 输出、超时、错误重试、请求速率限制、结果持久化；测试使用本地确定性 HTTP fixture（必要时真实抓取作为人工/可选 smoke，不依赖公网稳定性）；网络/写入权限由 Keel 显式管理。
- **验收**：真实运行测试覆盖成功抓取、网络错误/超时/重试、提取结果、写文件持久化、速率限制、权限拒绝/允许路径；缺失依赖错误清晰；未修改 Core-1 语法；独立 commit。

### M13-P3.2 Web API 示例与生命周期验收（已完成）
- **做什么**：新增 `examples/m13_web_api/` 纯 Host Web API：监听端口、GET/POST、JSON 请求/响应、路由、参数验证、错误响应、启动/停止；用外部 HTTP 客户端发多次请求；测试用临时端口避免冲突，外部 subprocess 管理启停（Phase 4 前不依赖 Service Runtime）；验收服务崩溃/退出可被识别。
- **验收**：可以启动服务并能从外部客户端访问；GET/POST/JSON/路由/参数校验/错误响应工作；连续多次请求正常；可正常退出；端口冲突/启动失败报错清晰；不依赖 Core-1；独立 commit。

### M13-P3.3 混合计算 API 示例与链路基准（已完成）
- **做什么**：新增 `examples/m13_mixed_analytics/`：Host 接收 HTTP 请求→解析/校验输入→调用 Core-1 计算内核（Phase 1 ABI/项目构建）→Host 处理结果→返回 JSON；包含大/小数据量对比（纯 Python vs Python+Core-1）与跨层开销测量；测试与纯 Python 参考结果逐值一致。
- **验收**：完整链路真实运行；正确性与参考一致；大数据量能体现 Core-1 收益，小数据量不出现明显不合理开销（真实数据记录）；网络/文件/权限受控；无回归；Phase 3 出口门通过后进 Phase 4。

---

## 6. Phase 4：Service Runtime 与能力授权

**Phase 目标**：Keel 能可靠管理长期运行服务；Batch Runtime 行为保持独立且默认最小权限。
**先审计再定实现方式**：P4.1 开始前先确认现有 runner 能否安全承载 daemon（结论：当前同步前台等待不满足，需独立 Service Runtime 模块/进程管理；若实施中证据变化须记录）。

### M13-P4.1 Service Runtime 生命周期管理（已完成）
- **做什么**：新增独立 service 模块与 CLI（建议 `keel service start/status/stop/restart/logs/health` 或等价入口，具体在红测中冻结）：
  - 后台启动/状态记录（`.keel/services/<name>/state.json`：pid/端口/状态/启动时间/退出码/重启计数）；
  - 停止：先优雅信号（SIGTERM/约定）再超时后强制，进程组/子进程清理；
  - 重启、健康检查（HTTP/TCP/可配置命令）、日志采集与大小轮转（有上限，不无限增长）、崩溃识别与子进程退出状态记录；
  - 端口管理（申请/冲突检测/记录）、子进程生命周期管理；
  - 服务启动默认最小能力；不允许通过 Batch `keel run --long-running` 绕过 Service Runtime 的权限/管理。
- **验收**：真实 HTTP 服务 fixture 覆盖启动、持续运行、多次请求、正常停止、优雅退出、异常退出/崩溃记录、重启、日志、端口冲突、子进程退出；状态/日志实时可观察；不破坏 Batch。

### M13-P4.2 能力权限模型与平台隔离测试（已完成）
- **做什么**：在 `policy.py`/`sandbox.py` 增加能力字段：文件系统读写路径白名单（区分读/写）、网络能力/目标范围、监听端口白名单、子进程能力、资源配额、依赖允许来源；Batch 默认最小权限，Service 显式申请并记录在项目/服务配置；macOS `sandbox-exec` 与 Linux `bwrap` 实现/适配；对平台无法内核级精确限制的项（如 macOS 端口白名单/细粒度网络目标）做运行时准入 + 实测证明并如实文档化，不宣称等价隔离。
- **验收**：路径越权读/写拒绝、网络拒绝/允许、端口越权/冲突、子进程越权拒绝在真实测试中验证；Batch 默认策略回归；分别记录 macOS 与 Linux 实机测试结果（Linux 无 bwrap 环境明确标记未测/安装后测试，不伪造）；CI 增加对应作业（如可行）。

### M13-P4.3 Batch 回归与长稳/崩溃测试（已完成）
- **做什么**：补服务长稳（连续请求/定时运行）、重启循环、崩溃恢复、超时/内存限制、日志轮转、端口占用后的重启、孤儿进程清理；回归现有 Batch 权限/配额/`keel run` 所有测试与基准。
- **验收**：Batch 原有行为与门槛不变；Service 长稳/崩溃场景通过；进程组清理无残留；测试有可复现命令/结果；Phase 4 出口门通过后再进 Phase 5。

---

## 7. Phase 5：AI 项目构建与优化工作流

**Phase 目标**：AI 不再被迫把所有代码写进 Core-1：先写完整 Host 应用并测试，再识别计算热点，对适合部分写 Core-1，Keel 验证接口/构建/测试并对比性能；不适合 Core-1 的部分保留 Host。

### M13-P5.1 AI 项目工作流与 Agent 技能文档（已完成）
- **做什么**：定义并写入文档/Skill（更新 `skills/keel/SKILL.md` 或项目对应技能文档）：
  - 工作流：需求→选择 Host 完成完整应用→测试/验证→profiling/识别热点→仅对适合热点写 Core-1→接口/类型校验→构建→测试→性能对比→决定是否保留优化；
  - 项目模板/提示词/错误修复闭环（类型错误、结果错误、ABI 不匹配、编译失败）；明确禁止为了使用 Core-1 强行重构全部逻辑或牺牲正确性；
  - 更新 README/定位文档中的命令路径（不夸大未实现功能）。
- **验收**：文档与模板存在且可被测试检查关键章节/命令；示例项目可使用；无虚假功能宣称；独立 commit。

### M13-P5.2 AI 项目构建评测与指标（已完成）
- **做什么**：新增评测 harness（建议 `bench/m13_ai/`）：场景至少包括纯 Python 应用、爬虫、Web API、混合项目、修复 ABI 类型错误、修复计算结果错误、优化计算热点、优化后重跑完整测试；支持可注入的外部 Agent 命令（与现有 `--agent-cmd` 风格一致）和用于 CI 的确定性 fixture Agent（明确不是“真实 AI 成功率”）；记录每个场景的真实测试通过/失败、是否选择 Core-1 的证据、优化前后结果一致性与性能数据；输出 JSON 报告，明确标注真实 Agent 未接入/未测的项。
- **验收**：测试覆盖 AI 不走错层、能发现错误、根据证据决定 Core-1、优化后全量测试通过；报告字段真实可复现；不把 fixture 成功率冒充真实 AI 成功率；独立 commit。

---

## 8. Phase 6：完整回归、性能评估与总验收

### M13-P6.1 Host/混合应用基准与性能评估（已完成）
- **做什么**：
  - A 类：保留现有 Core-1 基准（`batch_metrics`、`risk_rules`、`mc_pricing` 及现有微基准/e2e）原口径，明确编译时间是否计入，避免改指标掩盖回归；
  - B 类：Host 应用基准（爬虫本地 HTTP fixture、Web API 请求吞吐/延迟、文件处理、SQLite/数据库访问、并发请求）；
  - C 类：混合应用基准（纯 Python vs Python+Core-1，小/大数据规模、跨层调用开销、内存占用、启动时间）；
  - 输出可复现报告：功能/正确性/稳定性/安全/性能/资源/架构复杂度/AI 开发成功率（真实可测部分）。
- **验收**：报告数据来自实际运行；A 类原口径对比无回退或已解释；B/C 类有明确命令/环境/重复次数；内存/启动/跨层开销记录；不伪造基线。
- **验收结果**：`tests/test_m13_bench.py` 先红测（`036ee56`）后实现并 4 tests OK；真实 full 报告（`/tmp/m13_p61_full_report_final.json`，rc0，71s）A 四类 gate 全部首次通过、B 五项 0 错误、C 正确性 `max_abs_diff=0.0` 且记录跨层/内存/启动、架构复杂度与 AI 诚实字段完整；详见 `docs/M13_PHASE6_RESULT.md`。共享主机噪声与同门槛重试策略已透明记录，不修改基线/门槛。

### M13-P6.2 三大真实任务总验收与发布收尾（已完成）
- **做什么**：真实运行三个最终任务（爬虫、长期 Web API、Host+Core-1 混合 Web 应用），全部用真实进程/外部 HTTP 客户端验收而非只查代码；执行全量测试（包含六矩阵 CI 目标/本地可跑部分）；清理文档/版本/旧包名残留验证（不在功能阶段提前做）；最终评估报告与 commit。
- **验收**：三个任务真实通过并保留运行/测试证据；全量回归通过（若既有计时测试波动，记录负载证据与隔离复跑结果）；文档准确描述已实现/限制；发布/版本收尾与安装矩阵验证完成；项目可交接。
- **验收结果**：红测 `35b39b4` 先失败（混合 Web 服务忽略 `KEEL_SERVICE_PORT` 导致自动端口服务启动超时；版本仍 0.19.0）；修复混合 Host 端口解析并统一版本 0.20.0 后，`tests/test_m13_acceptance.py` 5 tests OK；三个真实任务均由真实子进程/外部 HTTP 客户端验证（`/tmp/m13_p62_tasks.log`、全量回归与发布校验见 `docs/M13_PHASE6_RESULT.md` 与 `docs/RELEASE_v0.20.0.md`）。

---

## 9. 明确禁止的开发方向（全阶段执行）

- 不把 Core-1 改造成完整 Python；不为了应用能力向 Core-1 填 HTTP、Socket、数据库驱动、HTML 解析、动态字符串、通用文件系统、任意第三方库、服务生命周期。
- 不重新发明成熟生态；Host 首选 Python 标准库/成熟库。
- 没有实际需求和测试证据不增加 Core-1 语法。
- 不把 Batch Runtime 和 Service Runtime 混为一谈；不为了服务取消 Batch 资源限制；不允许通过 `keel run --long-running` 绕过服务管理。
- 不通过关闭沙箱/默认放行解决权限问题；不宣称 macOS/Linux 隔离等价。
- 不为了性能强制所有代码使用 Core-1；不为追求性能牺牲正确性。
- 第一阶段不引入多个 Host 语言。
- 不一次性重写编译器/runner；不随意重构已稳定模块。
- 不把未测试/未实机验证的功能写成已完成；不伪造 AI 通过率/性能数据。

## 10. 下一步（Phase 1 启动清单）

1. 用户确认审计报告与 Phase 1 ABI 方案（默认：动态库 C ABI + ctypes + 保留独立 exe）。
2. 开始 **M13-P1.1**：先创建 `docs/ABI_M13.md` 契约和 `tests/test_m13_core_abi.py` 全套红测，运行并记录失败结果。
3. 红测验收后依次实施 P1.2 → P1.3 → P1.4 → P1.5，每个小任务测试/验收/独立 commit；Phase 1 全部门通过后再进入 Phase 2。