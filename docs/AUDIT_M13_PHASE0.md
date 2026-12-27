# Keel M13 Phase 0 审计报告：代码与架构基线

> 审计日期：2026-12-27
> 审计对象：`/Users/Zhuanz/Documents/trae_projects/keel`，branch `main`，HEAD `368825c`
> 审计约束：只读检查；**不修改生产代码**。本报告所有结论来自源码、测试和实际命令输出，不把 README/历史计划中的目标当作已实现能力。

## 0. 审计结论摘要

1. 现有 Keel 已经具备一套**可工作的 Core-1 单文件编译执行链路**：Python 子集语法检查 → 类型/效果检查 → Typed CFG IR → 优化 → C11 代码生成 → 本机编译器生成**独立可执行文件** → 缓存 → 沙箱内以子进程运行；并有 Core-1 三场景实测数据与回归测试。
2. 现有 Keel 也具备**普通 Python 脚本的受限运行能力**：在沙箱内通过 `_bootstrap.py` 启动 CPython 子进程运行脚本，支持当前解释器环境中的标准库/已安装第三方包，可通过 `--network allow --workspace rw` 让 HTTP 请求/本地服务/写文件脚本运行；但它是一次性前台执行模型，不是完整项目/服务运行时。
3. 新架构所需的关键能力目前大部分**尚未实现**：
   - 没有 Host + Core-1 项目模型、`keel.toml`/项目清单、统一 `build/run/test` 命令。
   - 没有进程内最小 C ABI/共享库/按函数导出；Core-1 当前只有固定 `int main(void)` 的可执行文件，参数靠 stdin 文本，标量返回值靠结果文件，错误靠 stderr。生成 C 中存在全局 `core_err_jmp`/`core_allocs` 等状态，不适合直接作为进程内并发共享库。
   - 没有项目依赖声明/安装/隔离管理；Host 依赖是否可用取决于外部 Python 环境。
   - 权限只有粗粒度 `network=deny|allow`、`workspace=ro|rw`、资源配额与 `long_running`；没有路径白名单、网络目标/端口白名单、子进程能力白名单、依赖白名单；macOS 与 Linux 的隔离能力不等价，且本机只有 macOS `sandbox-exec`，没有 `bwrap`。
   - 生命周期只有同步前台等待；没有 Service Runtime 的 start/stop/restart/status/health/log/crash 记录/端口管理/优雅退出。
   - 没有面向 AI 的 Host+Core-1 项目构建工作流和项目级评测。
4. 因此 Phase 1–6 都需要新增能力；但**不必推翻现有 Core-1 编译器和普通 Python runner**：编译器、IR、优化器、C 代码生成主体、缓存、报告、沙箱包装和普通 Python bootstrap 都可以复用或渐进扩展。

## 1. 本次审计执行的验证命令与结果

- `git status --short`：审计开始时工作区 clean（忽略 `.keel/`、`.venv/`、`__pycache__` 等）。
- `keel doctor`：`ok`；Python `3.13.15`；平台 `darwin arm64`；compiler `/usr/bin/cc`；core1 compiler `/usr/bin/clang`；sandbox `partial / macos-sandbox-exec`；cache `.keel/cache`；AOT `not configured`；bytecode schema `keel.m6.cache.v2`。
- 定向基线回归（11 个测试模块）：**98 tests OK**（41.396s），日志 `/tmp/m13_phase0_baseline.log`：
  `test_m9_core_cli`, `test_m9_core_native`, `test_m9_core_types`, `test_m9_core_ir`, `test_m9_core_data`, `test_m9_core_agent`, `test_m10_permissions`, `test_policy_sandbox`, `test_m12_core_cli`, `test_m12_core1_array_boundary`, `test_m12_positioning`。
- 最近一次全量基线（M12-S4 时记录）：508 tests；首轮有 2 项既有负载敏感计时测试失败（`test_m6_ai` c-kernel 0.77x、`test_m7_coverage.unpack_rows_sum` 0.84x），隔离复跑均通过，日志 `/tmp/test_full_m12_s4.log`、`/tmp/test_m12_s4_flaky.log`。这是环境负载敏感测试，不应当作新架构回归，但 Phase 6 需要重新做一次干净全量回归。
- 已存在的 M12 三场景门禁报告 `/tmp/m12_s2_report.json`：vs C 为 `0.9091x / 1.2584x / 1.6213x`，vs Python 为 `18.2465x / 38.5966x / 86.6897x`，几何平均 `1.2287x C / 39.3760x Python`；`array_pipeline` 仅作数组边界差分示例（首测 0.86x C / 2.41x Python），未纳入性能门禁。
- 系统工具：`/usr/bin/sandbox-exec`、`/usr/bin/cc`、`/usr/bin/clang` 存在；**本机没有 `bwrap`**。Linux 沙箱分支目前只有构造测试/代码检查，本机没有实机验证。

## 2. 当前真实架构图

```text
                         User / CLI
                             |
                      python -m keel / keel
                             |
              +--------------+-------------------------------+
              |                                              |
       keel core ...                                 keel run/build/optimize/bench/internal
       (显式 Core-1 路径)                              (普通 Python 入口；先 detect Core-1)
              |                                              |
       corelang/ 编译器                                runner.py
       ├─ detect.py / validate.py                      ├─ 是否合法 Core-1？
       ├─ syntax.py / typecheck.py / typerep.py        │     ├─ 是 → _run_core1_script
       ├─ ir.py / ir_build.py / ir_opt.py              │     │      → native_cache → native exe
       ├─ ir_range.py                                  │     └─ 否 → _bootstrap.py 子进程
       ├─ codegen_c.py (生成固定 main(void) C)          ├─ policy.py + sandbox.py 包装
       ├─ native.py (compile_core → 独立 exe)           ├─ _wait_with_limits() 同步等待/配额
       ├─ native_cache.py (exe 缓存/manifest/sha256)     ├─ record/report (运行结束后落盘)
       ├─ interp.py / migrate.py / agent_gate.py        └─ optflow/bytecode/AOT 普通 Python 优化路径
       └─ ...                                                 (M6/M7，独立于 Core-1)
              |
       keel doctor / bench / status / plan

公共模块：
  policy.py（粗粒度权限 + 配额）
  sandbox.py（macOS sandbox-exec / Linux bwrap 命令包装）
  record.py / report.py（运行记录与报告）
  doctor.py（环境自检）
```

数据/控制流：
- **Core-1 执行**：`core check` 只静态检查；`core build` 经 `compile_native_cached` 生成并校验缓存中的**可执行文件**；Host/CLI 通过可执行文件的 stdin/stdout/stderr + 结果文件交互，`run_native`/runner 通过子进程启动并解析。
- **普通 Python 执行**：`run_script()` 先调用 `corelang.detect.detect_file`；合法 Core-1 走原生 exe，否则用 `sys.executable -B -m keel._bootstrap script` 在沙箱子进程里执行，并注入 profile/observe AST hook；结束后写运行记录。
- **权限/资源**：`Policy` 决定沙箱命令包装和 `_wait_with_limits` 轮询限制（wall/cpu/RSS）；`long_running=True` 只是把 wall/cpu 上限设为 None，仍在父进程同步等待。
- **缓存**：Core-1 使用独立 `native_cache.py`（schema `keel.m9.core1cache.v1`），key 绑定源码哈希、编译 flags、平台、硬件、编译器信息，manifest 校验 exe/c 哈希，篡改会拒绝并重建；普通 Python 字节码/AOT 缓存是另一套（schema `keel.m6.cache.v2`），不要混用。

## 3. 模块职责清单（以真实源码为准）

### 3.1 CLI 与入口
- `python/src/keel/cli.py`（894 行）：唯一 CLI 入口。现有顶层命令：`status`、`doctor`、`plan`、`core check|migrate|build|run`、`run`、`build`、`optimize`、`bench`、`internal manifest|evidence|agent`。**没有** `project`、`service`、`emit-lib`、`emit-exe` 等命令。
- `python/src/keel/__init__.py`：版本 `0.19.0`。
- `python/pyproject.toml`：发行名 `keel-rt`，版本 `0.19.0`，entry point `keel = "keel.cli:main"`，`dependencies = []`，`optional-dependencies.optimize = ["numpy>=1.26"]`，`requires-python >= 3.10`。
  - 审计环境 `.venv` 中还能看到旧发行名残留（`keel-runtime-py`、`keel-py`、`keel-runtime` 等 editable 记录）；当前 `import keel` 实际解析到仓库 `python/src/keel`。发布前需要清理/验证安装矩阵，但不在 Phase 0 修改。

### 3.2 普通 Python Host 路径
- `runner.py`（1063 行）：脚本运行总调度；Core-1 探测/分发、沙箱子进程、资源等待、profile/observe 注入、记录/报告、普通 Python 优化（AOT/字节码/热点）编排。
- `_bootstrap.py`：子解释器内入口；执行用户脚本，注入 `keel.runtime_opt.observe` / `instrument` 等 AST hook，写 profile JSON；不修改用户磁盘源码。
- `policy.py`（120 行）：`Policy` 字段仅 `version/network(deny|allow)/workspace(ro|rw)/wall_ms/cpu_ms/mem_mb/top_n/long_running`；默认 30s wall、10s CPU、512MB、禁网、workspace ro。
- `sandbox.py`（143 行）：构造 `sandbox-exec`（macOS SBPL）或 `bwrap`（Linux）命令；macOS `default deny`、可选 `network*`、允许 `process-exec/process-fork`、全局 `file-read*`、只允许 tmp（+workspace rw）写；Linux `--die-with-parent`、deny 时 `--unshare-net`、`--ro-bind / /`、绑定可写目录；无沙箱后端时 strength=none 仅 warn。
- `record.py` / `report.py` 等：运行结果 JSONL/报告；`runs.jsonl` 在任务**结束后**写入。

### 3.3 Core-1 编译器与运行时
- `corelang/syntax.py`（645 行）、`typecheck.py`（1292 行）、`typerep.py`（121 行）、`validate.py`（20 行）、`detect.py`（57 行）：Core-1 v0 语法/语义/类型/形状检查；`docs/CORE1_SPEC.md` 与实现对应。
- `corelang/ir.py`（248 行）、`ir_build.py`（972 行）、`ir_opt.py`（319 行）、`ir_range.py`（1255 行）：Typed CFG IR、优化与范围分析等。
- `corelang/codegen_c.py`（1089 行）：生成 C11；当前固定生成 `int main(void)`，函数均为静态实现；8 个内置外部边界（`print_*`、`input_*`、`input_*_array`、`print_*_array`）；使用全局 `core_err_jmp`、`core_err_code`、`core_err_msg`、`core_allocs`，`main` 中 `setjmp` + `core_cleanup()`；标量返回值通过环境变量 `KEEL_CORE1_RESULT_FILE` 写文件；错误码走 stderr。
- `corelang/native.py`（252 行）：`compile_core()` 生成并编译**独立原生可执行文件** `NativeArtifact(exe_path, c_path, build_dir, module, c_source, cc)`；`run_native()` 用 subprocess 运行并解析 stdout/结果文件。没有共享库、没有 C ABI/头文件、没有命名函数导出。
- `corelang/native_cache.py`（400 行）：可执行文件缓存；`CachedNative` 暴露 `exe_path/c_path/entry_dir/cache_dir/cache info/compile info/ret_type`；有完整 manifest/exe/c 校验与篡改重建逻辑，无编译器时只允许已有完整缓存运行。
- `corelang/interp.py`（549 行）：Core-1 解释器（差分/调试参考）；`migrate.py`（759 行）：单函数 Python→Core-1 候选迁移；`agent_gate.py`（197 行）：Core-1 候选校验/门禁。
- `corelang/` 还有配套 bytecode/optflow/cache，属于普通 Python 优化路径，不是 Core-1 编译器核心。

### 3.4 测试与工程基线
- 测试目录 `tests/`：M9/M10/M12 的 Core-1、CLI、类型、IR、数据、agent、权限、沙箱、定位文档测试；本次定向 98 个全部通过。
- `tests/test_m10_permissions.py` 已经用本地 HTTP server 验证：显式 `--network allow --workspace rw` 下普通 Python 可抓取、写文件、运行前台 `--long-running` HTTP server 并完成一次请求；这只能证明**子进程能跑**，不是 Service Runtime。
- `.github/workflows/ci.yml`：macOS/Ubuntu × Python 3.12/3.13/3.14 六矩阵；安装 `-e "python[optimize]"`；运行 unittest、bench、Core-1 corpus/smoke、Core-1 bench、doctor。新 M13 测试会自动纳入 `unittest discover`，但服务/权限/Linux bwrap 实机覆盖需要在 M13 新增专门测试与 CI 作业。

## 4. 已有能力清单（已实现，可作为复用基础）

| 能力 | 真实实现 | 证据 |
|---|---|---|
| Core-1 静态语法/类型/效果/别名检查 | `corelang/syntax.py`、`typecheck.py`、`typerep.py` | `keel core check`；M9/M12 测试通过 |
| Core-1 IR 与优化、C11 代码生成 | `ir_build.py`、`ir_opt.py`、`codegen_c.py` | `keel core build`；三场景基准 |
| Core-1 原生编译与可执行运行 | `native.py`、`runner.py::_run_core1_script` | `keel core run`；M9 native 测试 |
| Core-1 缓存、完整性校验、篡改重建 | `native_cache.py` | 缓存测试/M9 测试；doctor cache 正常 |
| Core-1 数组边界（一维 int/float/bool，stdin/stdout 文本） | `codegen_c.py`、`ir_build.py` | `test_m12_core1_array_boundary.py` |
| Core-1 迁移/Agent 门禁（单函数） | `migrate.py`、`agent_gate.py` | M9 agent 测试 |
| 普通 Python 脚本在沙箱子进程运行 | `runner.py` + `_bootstrap.py` + `policy.py` + `sandbox.py` | `keel run script.py`；M10 权限测试 |
| 普通 Python 显式网络/工作区写入 | `--network allow`、`--workspace rw` | `test_m10_permissions.py` 本地 HTTP/文件测试 |
| 普通 Python 运行配额（wall/CPU/RSS） | `_wait_with_limits` 轮询 `wait4/ps`，超限 `killpg(SIGKILL)` | M10/M5 相关测试 |
| 普通 Python 前台长任务（有限） | `--long-running` 只取消 wall/cpu 上限，不改变同步等待模型 | M10 HTTP server 测试（外部手动启停） |
| 普通 Python 热点观测/字节码优化/AOT | `optflow`、`runtime_opt`、`cache`、`_bootstrap` AST hook | M6/M7 测试；Phase 0 不修改 |
| 运行记录/报告/doctor/bench | `record.py`、`report.py`、`doctor.py`、`bench/` | `keel doctor` ok；`keel bench` 可运行 |
| 定位与 Core-1 场景文档 | `docs/PROJECT_POSITIONING.md`、`docs/PLAN_M12.md`、`docs/CORE1_SPEC.md` | M12 定位测试通过 |

## 5. 缺失能力清单（按新架构逐项对照）

### 5.1 Host 与 Core-1 互操作（Phase 1 核心缺口）
- **缺口 1：没有共享库/稳定 C ABI**。`compile_core()` 只产出可执行文件；固定 `main(void)`，无参数、无命名函数入口；Host 无法在进程内直接调用 Core-1 函数。
- **缺口 2：跨语言协议能力不足**。当前只有 stdin 文本输入（`input_*`/`input_*_array`）和 stdout 文本输出，标量结果写 `KEEL_CORE1_RESULT_FILE`；数组返回只能打印文本，不能把原生缓冲区直接交给 Host；记录/枚举/Result/Option 不能作为跨层参数/返回值传递；没有输出缓冲区容量/长度协议。
- **缺口 3：线程/并发不安全**。生成 C 的 `core_err_jmp/core_err_code/core_err_msg/core_allocs` 为全局状态，`main` 只 setjmp/cleanup 一次；不能安全地被多个 Host 线程同时调用，也没有 per-call 错误上下文和内存释放责任划分。
- **缺口 4：没有稳定 ABI manifest/header 与类型预检**。Host 无法在调用前验证参数数量、类型、数组长度/元素类型/布局；没有显式错误码→Python 异常映射；没有 ABI 版本校验。
- **缺口 5：没有库缓存与 ABI 测试**。缓存只认识 `exe_name/exe_sha256/c_sha256`；没有 `.so/.dylib` 共享库缓存、导出符号校验、sanitizer 下的库构建验证。

### 5.2 项目模型（Phase 2 缺口）
- 全仓没有 `keel.toml`/项目 manifest、项目发现、Host 入口配置、`kernels/*.core` 或任何内核声明机制；CLI 是单文件导向（`keel run script.py` / `keel core ... file.py`）。
- 没有统一 build/run/test；没有 Host→内核依赖图；没有多内核算子；没有项目级缓存失效与干净重建流程；没有按模块/接口定位的构建错误报告。
- 没有项目级测试执行器（目前只有仓库自身 `unittest`）。

### 5.3 Host 应用能力（Phase 3 缺口）
- 普通 Python 可以跑标准库/已安装第三方库（例如本地 HTTP 测试），但**没有 `requirements.txt`/依赖安装/隔离**；依赖可用性取决于外部环境；`pyproject.toml` 依赖为空，只有可选 `numpy`。
- 没有项目脚手架/示例项目和自动化真实运行验收；现有测试只覆盖局部权限 smoke，不是完整爬虫/Web API/混合应用。
- 没有 Host 应用级网络权限范围、端口、持久化路径等声明能力（Phase 4 能力模型前先用最小显式参数）。

### 5.4 Service Runtime（Phase 4 缺口）
- `long_running` 功能仅将 wall/cpu 置空并同步等待；没有后台 daemon、start/stop/restart/status、健康检查、日志管理、崩溃状态记录、重启策略、端口管理、子进程管理、优雅退出（当前异常/中断用 `killpg(SIGKILL)`）。
- 运行记录 `runs.jsonl/report.md` 只在任务结束后写，服务运行期间不可观测；端口冲突只能等子进程失败退出。
- 权限模型只有粗粒度开关：无路径白名单、无网络目标/端口白名单、无子进程能力白名单、无依赖来源白名单；macOS `file-read*` 全局允许、`process-exec/process-fork` 直接允许、`network allow` 是整网放行；Linux bwrap 的 `--ro-bind / /` 也不是按路径读限制；两平台隔离强度不等价，本机无 Linux bwrap 实机验证。
- 不得把 Batch `keel run` 改造成可绕过服务权限的入口；两种模式必须分开。

### 5.5 AI 工作流与评测（Phase 5/6 缺口）
- 现有 `agent_gate.py`/`migrate.py` 只面向单个 Core-1 文件/单函数；`keel optimize`/`--agent-cmd` 面向普通 Python 源码热点，不是 Host+Core-1 项目工作流。
- 没有 AI 构建纯 Python/爬虫/Web API/混合项目的评测场景、真实通过率指标、失败修复流程；没有项目级性能前后对比报告。
- 现有基准只有 Core-1 微基准/场景/端到端 workload，缺少 Host 应用基准与纯 Python vs Python+Core-1 混合应用基准；M12 三场景基准要保留原口径作为 A 类基准。

## 6. 保留 / 修改 / 不修改模块

### 6.1 保留（不重写，沿用作基础）
- `corelang/` 现有语法/类型/IR/优化/解释器/迁移/agent gate 主体：Phase 1 只在代码生成与 native/cache 层增加库导出和每调用运行时上下文，不改 Core-1 语言语义。
- `runner.py` 的普通 Python `_bootstrap` 执行模型、资源配额 `_wait_with_limits`、`_bootstrap.py` 的 AST hook：作为 Batch Runtime/Host 执行基础保留；Service Runtime 以后独立管理生命周期，不混入 `long_running`。
- `policy.py`/`sandbox.py` 的沙箱包装框架与 macOS/Linux 后端入口：扩展能力字段与模板，不推倒重写。
- `record.py`、`report.py`、`doctor.py`、现有 bench、M9/M12 测试：继续复用；新 schema 单独版本化。

### 6.2 修改/扩展（渐进、向后兼容）
- `corelang/codegen_c.py`/`native.py`/`native_cache.py`：新增共享库模式 `emit-lib`（C ABI 头文件/manifest/动态库），把错误/分配状态改为线程隔离 per-call/每线程上下文；保留现有可执行文件模式。
- `cli.py`：新增 `keel project ...`、`keel service ...`、`keel core build --emit-lib` 等；保留所有旧命令语义。若 `cli.py` 继续增长，应把新逻辑放到独立模块而非继续堆在单文件。
- `policy.py`/`sandbox.py`：扩展能力授权字段；做平台差异测试；Batch 默认策略不变。
- `tests/`、`bench/`、`examples/`、`skills/keel/SKILL.md`（如存在）与 docs：按阶段新增红测/示例/评测/文档。

### 6.3 不修改（明确禁止/暂不触碰）
- 不改 Core-1 语言语法/类型系统以塞入 HTTP/数据库/字符串/对象/动态特性；不为应用开发扩张 Core-1。
- 不重写 Core-1 编译器/IR 优化器；不一次性重写普通 Python runner。
- 不拆掉/放宽 Batch 的默认最小权限；不把 `long_running` 当服务运行时；不在 Phase 1 引入新的 Host 语言。
- 不修改现有 M6/M7 字节码/AOT 优化路径的语义和基准口径；不修改 M12 三场景基准的统计口径。
- 不在 Phase 0 修改生产代码；后续每个 Phase 独立 commit，未通过验收不进入下一阶段。

## 7. 依赖关系图（模块/能力层）

```text
cli.py
  ├─ corelang.validate/detect/syntax/typecheck/ir_build/ir_opt/codegen_c
  │     └─ native.py ── native_cache.py ── (C compiler: cc/clang)
  ├─ runner.py
  │     ├─ corelang.detect + native_cache/native (Core-1 subprocess)
  │     ├─ policy.py ── sandbox.py (sandbox-exec / bwrap)
  │     ├─ _bootstrap.py (Python child; optflow/runtime_opt hooks)
  │     └─ record.py / report.py
  ├─ doctor.py
  └─ bench/ + tests fixtures
(待新增)
  project/ (Phase 2)
    ├─ 复用 corelang/native_cache/coreabi (Phase 1)
    ├─ 复用 runner/policy/sandbox (Host/Batch)
    └─ 新 ABI manifest / 构建图 / 错误报告
  service/ (Phase 4)
    ├─ 复用 policy/sandbox/runner 子进程与配额
    ├─ 新生命周期/PID/日志/健康/端口/崩溃状态
    └─ 与 Batch Runtime 明确分流
  host/abi.py (Phase 1)
    └─ 加载共享库 + manifest + ctypes + 类型预检/错误映射
```

## 8. 新架构 ↔ 旧架构映射

| 新架构概念 | 现有对应 | 审计结论/落地方式 |
|---|---|---|
| Host（Python 应用层） | `_bootstrap.py` + `runner.py` 普通 Python 子进程、Python 解释器环境 | 复用执行/沙箱/配额；新增项目入口、依赖声明与 Service Runtime；不重造 HTTP/DB/HTML |
| Core-1（原生计算内核） | `corelang/` 编译器 + C11 代码生成 + `native.py`/`native_cache.py` | 保留核心；新增共享库/稳定 C ABI 导出、按函数调用、每调用运行时上下文与头文件/manifest；保留可执行文件用于批处理/旧路径 |
| Host↔Core-1 接口 | 目前只有 subprocess stdin/stdout + 结果文件/scalar | Phase 1 新建最小稳定 ABI：标量、固定类型一维数组、输出缓冲区/容量、返回状态、错误上下文、显式所有权；不做通用 FFI、不逐元素跨层；固定 record 在 P1.5 按布局测试纳入 |
| Keel 项目/平台层 | 目前没有项目模型，只有单文件 CLI | Phase 2 新增项目清单（建议 `keel.toml`，需解决 Python 3.10 TOML 读取依赖）、项目发现/build/run/test 与统一错误报告；旧单文件命令保留 |
| Batch Runtime | `runner.py` 一次性子进程 + 配额 + `long_running` 前台等待 | 保留不变；继续默认最小权限与资源限制；不与 Service Runtime 混用 |
| Service Runtime | 无（只有前台 `--long-running` 测试） | Phase 4 新建独立模块：daemon 生命周期、健康检查、日志/崩溃状态、重启、端口/子进程管理、优雅退出、能力授权 |
| 权限/安全模型 | 粗粒度 `network/workspace/quota` + 沙箱包装 | 扩展为能力授权 + 平台分级能力报告；macOS/Linux 分别测试，不宣称等价隔离 |
| AI 工作流 | 单文件 Core-1 `agent_gate`/单函数 `migrate`；普通 Python `optimize` | Phase 5 新增项目级 Host→热点识别→Core-1→验证/基准流程与评测；不在没有证据时强制 Core-1 |
| 基准/回归 | Core-1 微基准 + 场景 + e2e workload；M12 三场景 | Phase 6 保留 A 类 Core-1 基准原口径，新增 Host 应用基准与混合应用基准，完成三大真实任务验收 |

## 9. Phase 1 具体技术方案（待用户确认后实施）

### 9.1 设计目标与边界
- 目标：Host Python 能在**同一进程内**通过最小稳定 C ABI 调用 Core-1 编译出的函数，支持 int/float/bool、固定类型一维数组、输出缓冲区和明确错误状态；大批量数组一次传入；不发生逐元素跨语言调用；错误在调用前可被类型预检发现、运行时错误可结构化返回。
- 非目标（Phase 1 不做）：通用 FFI/任意 C 头文件解析、字符串/对象/复杂动态结构跨层、网络/数据库/文件在 Core-1 内部、Core-1 语言语法扩张、Service Runtime。
- 保留现有 `keel core build/run`（独立可执行文件 + subprocess）用于批处理与兼容；新增共享库路径独立并存。

### 9.2 ABI 方案（推荐，先用红测固定契约）
1. **实现形态**：`compile_core_library(source, ...)` / CLI `keel core build FILE --emit-lib OUT_DIR` 生成：
   - 本机动态库：macOS `.dylib`、Linux `.so`（`cc -shared -fPIC`，macOS 可加 `-dynamiclib`），仅导出带 `keel_core1_` 前缀的符号；
   - `core1.h`：显式固定宽度类型（`int64_t`/`double`/`uint8_t` 等）的 C 声明；
   - `manifest.json`（schema 建议 `keel.m13.coreabi.v1`）：ABI 版本、源文件/源哈希、编译器与平台/架构、函数列表、每个参数的名称/类型/shape/方向/是否输出、返回类型、导出符号名、布局信息（record 阶段补充）；
   - 缓存条目：沿用 `native_cache` 的 key/manifest 校验思路，但缓存对象改为库文件 + 头文件 + ABI manifest，校验哈希与导出符号；缓存损坏拒绝并重建。
2. **调用协议**：
   - 每个导出函数返回 `int32_t` 状态码（0=成功；非 0=结构化错误类别），严禁用进程退出/全局 stderr 表达库调用错误；错误码和消息通过每次调用的上下文读取（`keel_core1_error_code(ctx)`/`keel_core1_error_message(ctx)`），Python 侧映射为 `CoreRuntimeError` 子类；
   - 标量返回值使用输出指针（或统一返回结构）；输入数组为 `(const T* ptr, int64_t len)`；输出数组由 Host 提供 `(T* ptr, int64_t cap, int64_t* out_len)`，Core-1 只写至多 `cap` 个元素，不足返回 `core.runtime.buffer_too_small` 并写所需长度；Host 拥有缓冲区，调用结束后不保留任何指针；**不跨分配器返回 malloc 内存**，从而明确所有权/生命周期/释放责任；
   - NULL 指针、负长度、非法形状/invalid tag 等统一返回运行错误码；不 panic/abort。
3. **运行时并发改造**：
   - 将当前 C 生成代码中的全局 `core_err_jmp/core_err_code/core_err_msg/core_allocs` 改为**线程局部（`_Thread_local`）或显式 per-call 上下文**；每个导出函数入口设置本线程调用上下文（保存/恢复嵌套状态）、`setjmp` 捕获 Core-1 运行时错误、返回前清理本次分配并恢复；`core_cleanup()` 不再依赖 `main` 单次生命周期；
   - 可执行文件模式的 `main` 复用同一运行时上下文包装，保持现有 stdout/结果文件/stderr 错误行为不变；
   - 同一动态库可被多个 Python 线程同时调用（ctypes CDLL 调用释放 GIL 时）且错误/分配状态不串线；不得使用跨线程共享可变全局。
4. **Python Host 绑定（新模块，例如 `keel.host.core_abi`）**：
   - 加载 manifest + 动态库（`ctypes.CDLL`），校验 ABI 版本/平台/符号存在；暴露按 manifest 生成的强类型调用代理；
   - **显式类型预检**：调用前检查参数个数、类型、标量范围（int64）、数组元素类型/长度/连续性、输入输出方向、容量；拒绝不安全隐式转换（例如 Python float 冒充 int、bool 当 int、字符串列表冒充数值数组、错误维度）；错误在 C 调用前抛 `CoreTypeError`（不触发原生代码）；
   - 显式数组容器/转换辅助（如 `Int64Buffer.from_sequence()` 校验范围，或 buffer protocol 校验 dtype + 长度），零拷贝 input 视图需保证调用期间源对象存活；不依赖隐式 `list→pointer` 猜测；
   - 边界：Host 不应直接拼 symbol 名调用裸 `ctypes` 绕过预检；公开绑定层是唯一正常入口。
5. **Phase 1 范围推进顺序（小任务）**：
   - P1.1 红测 + ABI 文档（先冻结 schema/符号命名/错误码表/测试验收）；
   - P1.2 `emit-lib` 代码生成 + 动态库编译 + 缓存/校验 + 线程局部运行时改造；
   - P1.3 Python 绑定 + manifest 校验 + 显式类型/数组预检 + 异常映射；
   - P1.4 数组/错误/内存生命周期/并发/ASan-UBSan/旧 Core-1 回归验收；
   - P1.5 固定字段 record 的按值跨层 ABI 与 header/manifest 布局测试（在 P1.4 通过后进行；若布局跨编译器风险有证据需调整，则记录决策再定，不静默跳过）。

### 9.3 Phase 1 测试用例（先写入 `tests/test_m13_core_abi.py`，红测通过后再实现）
1. **标量**：int→int、int→float?（Core-1 显式 `float(x)`）、float→float、bool→bool、多参数函数；结果与纯 Python/Core-1 解释器参考一致。
2. **数组**：
   - `list[int]`、`list[float]`、`list[bool]` 输入 + 输出；空数组、单元素、含边界值的数组（int64 min/max、float 特殊值按 Core 规范）；
   - 大数组（至少 100k 元素）一次跨层调用，结果与参考实现一致；
   - 输出缓冲区容量刚好、偏小（返回 `buffer_too_small` 且给出所需长度或明确失败）、NULL/负长度/零长度语义；
   - 输入数组在调用后不被修改（Core-1 纯函数无副作用；绑定测试确认所有权）。
3. **类型/布局预检**：
   - 参数少了/多了、标量/数组类型错、list[str] 等非法元素、长度不匹配、非 1D、None/NULL 错误；
   - 全部在执行 C 前抛 Python 类型错误（可用不存在的符号或带副作用的测试库验证未进入 C）。
   - header/manifest 与生成库的符号/签名一致；伪造/篡改 manifest 被拒绝；ABI 版本不匹配报错。
4. **错误路径**：
   - 除零、int64 溢出、非法 tag/越界、buffer 不足等返回非 0 状态；错误码/消息可从上下文读取并映射为 Python 异常；不崩溃、不泄漏、不 stderr 污染；
   - 连续错误调用后再次正常调用可恢复。
5. **内存生命周期**：
   - 重复调用（例如 2000–5000 次）全部正确；RSS 不持续增长/无泄漏（用 psutil/资源或 `/proc` 近似指标，阈值记录在测试里，不能只靠感觉）；
   - 输出缓冲区始终由 Host 拥有，调用后释放/GC 安全；清理函数可重复调用；不存在悬空引用。
6. **并发**：
   - 多线程（至少 4 线程，每线程多次调用）同时对同一库调用不同/相同函数，结果为参考值，错误不串线，无线程崩溃；
   - 并发中混入错误调用，验证错误上下文隔离；ctypes 释放 GIL 的调用路径被覆盖。
7. **工具链/安全**：
   - ASan/UBSan（或平台可用的 sanitizer）下运行库构建与调用 fixture，无报告；无 sanitizer 平台记录跳过原因并保持常规测试；
   - 检查导出的符号仅包含预期的 `keel_core1_` 前缀（用 `nm`/`objdump` 或 Python 检查），不暴露内部 helper；不导出全局可变状态。
8. **回归**：
   - 现有 `keel core build/run`、`run_native`、96/98 等定向 Core-1 测试全部通过；可执行文件 stdin/stdout/结果文件/错误码行为与改动前一致；普通 Python `keel run` 路径不受影响。
9. **性能门槛（记录真实值，不伪造）**：
   - 对比 subprocess 文本协议与进程内 ABI 的 100k 数组调用耗时；Phase 1 验收要求报告真实数据且 in-process 不慢于 subprocess（至少记录启动+调用总耗时与重复调用耗时）；不把微基准数字当宣传结论。
10. **P1.5 record**：固定字段 record 构造/读取/嵌套（非递归）、字段布局与跨语言一致性；记录不支持的情况（如含非法字段/递归）必须静态拒绝。

### 9.4 Phase 1 验收标准
- Host Python 能在进程内稳定加载并调用 Core-1 原生函数；int/float/bool/1D 固定类型数组及输出缓冲结果与 Python/解释器参考一致。
- 大数组一次传入处理；调用前发现类型/长度/布局错误并抛明确异常，不能绕过类型检查用不安全隐式转换。
- 运行时错误以状态码/上下文返回并正确映射；无内存泄漏/悬空引用；重复调用、多线程并发调用安全。
- 共享库/头文件/manifest 可缓存、可校验、可重建；导出符号受控；现有可执行文件路径和旧测试无回归；sanitizer 通过（或记录平台不可用）。
- 先提交红测、再实现；验收后单独 Git commit，记录测试结果、性能数据、已知问题。

## 10. Phase 2–6 小任务拆分与每步验收（详见 `docs/PLAN_M13_HOST_CORE.md`）

审计已确认现有模块边界，可以把整个 M13 拆成 18 个实现小任务（P0 已完成此审计后另 18 项），严格按“先红测→实现→跑测试→验收→commit”推进：
- Phase 1：P1.1–P1.5（ABI 红测、emit-lib/运行时、Python 绑定、数组/错误/并发验收、record 布局）。
- Phase 2：P2.1–P2.3（项目清单红测、构建图+build、统一 run/test+旧路径回归）。
- Phase 3：P3.1–P3.3（依赖/权限+爬虫、Web API、混合计算应用）。
- Phase 4：P4.1–P4.3（Service Runtime、能力权限/平台隔离、Batch 回归/长稳崩溃）。
- Phase 5：P5.1–P5.2（AI 工作流/技能文档、AI 项目评测指标）。
- Phase 6：P6.1–P6.2（Host/混合基准、三大真实任务总验收与发布收尾）。

每个小任务的输入、测试文件、验收标准和禁止事项见计划文档；没有通过该小任务验收，不开始下一项。Phase 0 仅新增本审计报告与计划文档，不修改生产代码；Phase 0 完成后暂停，等待确认后进入 Phase 1.1。

## 11. Phase 0 遗留/待确认风险

1. **ABI 方案选择**：本报告推荐“动态库 + 固定 C ABI + ctypes 绑定 + 保留独立可执行文件”，它能避免逐元素/重复进程开销，但需要改造生成 C 的运行时时全局状态；如果用户希望先走更简单的批量二进制子进程协议，也可作为备选，但重复调用/并发验收会受限，必须在 Phase 1.1 的书面决策中确认。**本报告默认按推荐方案推进，等待用户确认。**
2. **项目配置格式**：建议 `keel.toml`，但仓库声明支持 Python >=3.10 且当前无 TOML 依赖；需决定使用 `tomllib`（3.11+）+ 条件依赖 `tomli`（3.10）或改用 stdlib JSON。审计建议 Phase 2.1 先红测并记录决策，不在 Phase 0 改 pyproject。
3. **跨平台隔离**：macOS `sandbox-exec` 对按端口/按路径读白名单的细粒度限制能力有限；Linux `bwrap` 在本机未安装、CI 需要专门验证。Phase 4.2 必须按平台分别测试实际隔离强度并在文档中如实标注，不得宣称等价。
4. **打包残留**：当前 `.venv` 有旧发行名 editable 残留；发布前需验证 `keel-rt` 安装/卸载/清理矩阵，不在 M13 功能阶段偷偷改包元数据。
5. **既有负载敏感测试**：全量测试中 2 项计时测试曾因负载波动失败，隔离复跑通过；Phase 6 全量回归若再现，需要记录负载证据并按真实回归/环境噪声区分处理，不得静默删除门槛。