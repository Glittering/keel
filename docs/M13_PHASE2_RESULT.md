# M13 Phase 2 验收记录（Keel 双层项目结构）

> 日期：2026-12-27
> 环境：macOS Darwin arm64，Apple clang 21.0.0，Python 3.13.15
> 对应提交：P2.1 `ead142b`；P2.2 `64cc957`；P2.3 见本记录所在提交。

## 1. 交付内容

- **清单与发现**（`python/src/keel/project/manifest.py`、`errors.py`）
  - 规范格式 `keel.json`（零第三方依赖，兼容 Python ≥3.10–3.14）；同时兼容 `keel.toml`（Python ≥3.11 使用标准库 `tomllib`；Python 3.10 无 `tomli` 时返回明确错误 `project.manifest.toml_unavailable`）。未新增依赖。
  - `discover_project(path)` 从给定目录/子目录向上发现最近清单；支持纯 Host、纯 Core-1、混合、多内核、`kernels/` 自动发现、显式 `kernels` 声明、`tests` 目录发现。
  - 严格校验 schema、未知字段、路径逃逸/绝对路径、缺失文件、非法内核扩展名/名称、重复内核、空项目、双清单歧义；错误统一为 `ProjectError` 子类，带稳定 `.code`、中文消息与改法提示。
- **构建图与统一构建**（`python/src/keel/project/builder.py`、CLI `keel project build`）
  - `build_project(project, out_dir=None, cc=None, clean=False)`；纯 Host 项目不调用 C 编译器；内核调用 Phase 1 `compile_library_cached()`，产物物化到 `.keel/project-build/<kernel>/` 并写出 `project_build.json`（schema `keel.m13.projectbuild.v1`）。
  - 每个内核产物通过 `CoreLibrary.load` 复核 ABI manifest/哈希/符号；编译失败、ABI 不匹配（无可导出纯函数/不支持签名）、产物非法分别映射为 `project.build.compile_failed` / `project.build.abi_mismatch` / `project.build.invalid_artifact`，包含内核名、源文件路径与改法提示。
  - 构建产物使用源码哈希区分库文件名（`libkeelcore1_<source12>.dylib/.so`，仅项目构建副本），避免长驻进程覆盖同名动态库时被 macOS `dlopen` 路径缓存返回旧代码；共享库编译在 macOS 加 `-Wl,-install_name,@rpath/libkeelcore1.dylib`，使相同输入在不同构建目录下生成字节一致的库。
  - `clean=True` 清空项目构建目录并绕过缓存从源码重编；常规构建命中缓存、源码变更自动重编、已移除内核的旧产物会被清理。
- **统一运行/测试**（`python/src/keel/project/runner.py`、CLI `keel project run/test`）
  - `run_project()` 先构建/复用缓存，再在 Batch 沙箱内执行：Host 项目运行 `host.entry` 并转发 `args`/设置 `KEEL_PROJECT_ROOT`、`KEEL_PROJECT_BUILD_DIR`；纯 Core-1 项目执行经原生缓存编译的内核可执行文件；多内核纯 Core-1 需 `--kernel`（否则 `project.run.ambiguous_kernel`）。默认沿用 `Policy()` 的最小权限（网络 deny、workspace ro、wall/cpu/mem 配额），支持 `--network allow`、`--workspace rw`、配额参数。
  - `test_project()` 先构建，再在 Batch 沙箱中执行项目 `tests`（目录用 `unittest` 发现，文件按路径加载），设置相同环境变量并汇总 tests/failures/errors；无测试路径报 `project.test.no_tests`，失败返回非零且输出可定位测试名。
- **文档**：`docs/PROJECT_M13.md` 记录清单 schema、错误码、构建/运行/测试契约；本文件记录验收与限制。

## 2. 测试结果

- `tests/test_m13_project.py`：**23 tests OK**（5.315s）
  - 发现/清单错误 8 项：纯 Host、纯 Core-1、混合多内核、自动发现、子目录向上、TOML 等价、结构化错误 15 种、未找到、自动发现同名冲突；
  - 构建 8 项：纯 Host 不调用编译器、缓存命中/源码变更失效/clean 重编、混合多内核、clean 清理陈旧产物、编译失败定位、ABI 不匹配（仅 main 与 enum 签名）、CLI `--json`、干净重建库哈希可重复；
  - 运行/测试 7 项：纯 Host 参数透传/环境变量/退出码传播、缺失清单可读错误、纯 Core-1 原生运行、混合项目结果与纯 Python 参考一致、默认最小权限拒绝工作区写入且 `--workspace rw` 放行、Host 异常非零、项目测试通过与失败摘要。
- 回归：
  - `tests.test_m13_project` 全量 23 tests OK（`/tmp/m13_p23_all.log`）；
  - P2.2 后 `tests.test_m13_core_abi` 21 tests OK（4.084s，`/tmp/m13_p22_abi_reg.log`）；
  - P2.3 后旧路径回归 9 模块（`test_m9_core_native`、`test_m9_core_cli`、`test_m12_core_cli`、`test_m12_core1_array_boundary`、`test_m9_core_data`、`test_m9_core_ir`、`test_m9_core_types`、`test_m10_permissions`、`test_m5_cli_surface`）共 **79 tests OK**（39.139s，`/tmp/m13_p23_reg.log`），`keel core check/migrate/build/run`、`keel run/build/optimize/bench/internal` 与沙箱权限行为未回归。

## 3. 已知限制 / 后续

- `keel.toml` 的 Python 3.10 `tomli` 回退路径未在 3.10 实机测试（本机 3.13 走 `tomllib`）；后续 CI 三版本矩阵验证。
- 项目构建与运行的跨平台差异（Linux `.so`、`bwrap`）仍按 Phase 1 已知限制，本机 macOS 仅验证 `sandbox-exec`；Linux 隔离需后续实机/CI。
- 项目测试驱动目前面向标准库 `unittest` 测试文件和目录；`pytest` 等第三方测试框架留待后续依赖/测试策略扩展。
- `keel project run` 为 Batch 模式（前台执行、配额、退出码）；长驻服务生命周期、端口/日志管理仍属 Phase 4 Service Runtime。
- Phase 2 出口门：P2.1–P2.3 全部完成，纯 Host/纯 Core-1/混合项目可统一 build/run/test，旧路径回归通过，可进入 Phase 3（Host 应用开发能力）。
