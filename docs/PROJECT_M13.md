# Keel M13 双层项目清单与发现契约（Phase 2 基线）

> 状态：Phase 2 实现与验收完成（P2.1 冻结契约，P2.2/P2.3 实现）；验收记录见 `docs/M13_PHASE2_RESULT.md`。
> 范围：一个 Keel 项目同时管理 Host（Python 应用层）与 Core-1（原生计算内核层）；不改变 Core-1 语法，不替换旧 `keel run/build/optimize` 与 `keel core ...` 入口。

## 1. 为什么默认 `keel.json`

仓库 `requires-python >=3.10`，而标准库 `tomllib` 从 Python 3.11 才提供，Python 3.10 读取 TOML 需要新增 `tomli` 依赖。为保持 Keel 零运行时依赖且 3.10–3.14 行为一致：

- **规范清单格式为 `keel.json`**（UTF-8 JSON）；
- 同时兼容 `keel.toml`（Python ≥3.11 使用标准库 `tomllib`；Python 3.10 未安装 `tomli` 时给出明确错误 `project.manifest.toml_unavailable`，不静默失败）；
- 同一目录同时存在 `keel.json` 与 `keel.toml` 时报 `project.manifest.multiple`（避免歧义）；
- 不新增任何第三方依赖。

清单解析后得到同一 `Project` 模型；P2.2/P2.3 的发现、构建、运行、测试对两种格式等价。

## 2. 目录约定

```text
my_project/
  keel.json              # 或 keel.toml
  host/
    main.py              # 可选：Host 入口（纯 Host / 混合项目）
  kernels/
    metrics.core         # Core-1 内核；也接受 .py 扩展名（内容仍须通过 Core-1 检查）
  tests/                 # 可选：项目测试目录/文件
```

- 项目根：包含 `keel.json` 或 `keel.toml` 的目录；
- `discover_project(path)` 可从项目根或任意子目录出发，向上查找最近清单；找不到报 `project.not_found`；
- 构建产物默认写入项目根 `.keel/project-build/`（可用 `out_dir` 覆盖）；
- 旧单文件命令的目录约定保持不变。

## 3. Schema `keel.project.v1`

```json
{
  "schema": "keel.project.v1",
  "name": "demo",
  "host": {"entry": "host/main.py"},
  "kernels": [
    {"name": "add", "source": "kernels/add.core"},
    {"name": "dot", "source": "kernels/dot.py"}
  ],
  "tests": ["tests"]
}
```

| 字段 | 必填 | 规则 |
|---|---|---|
| `schema` | 是 | 必须等于 `keel.project.v1` |
| `name` | 否 | 非空字符串；缺省为项目根目录名 |
| `host` | 否 | 对象，仅允许 `entry` 与可选 `dependencies`；`entry` 为项目内相对路径、存在的 `.py` 文件；`dependencies` 为项目内相对路径、存在的依赖声明文本文件 |
| `kernels` | 否 | 数组；每项 `{name, source}`；`name` 为合法标识符且唯一，`source` 为项目内相对路径、存在的 `.core` 或 `.py` 文件 |
| `kernels` 省略 | 否 | 自动发现 `kernels/` 下 `.core`/`.py` 文件（按文件名排序，文件 stem 为内核名；忽略 `_` 开头文件与隐藏文件）；`.core`/`.py` 同名冲突报错 |
| `tests` | 否 | 非空相对路径列表，每项必须存在（文件或目录）且在项目内；缺省时若 `tests/` 目录存在则使用 `["tests"]`，否则 `[]` |

约束：

- 不允许未知字段（防止拼写错误被静默忽略）；
- 所有路径必须是相对路径、规范化后不得逃逸项目根（拒绝绝对路径、`..` 逃逸、NUL）；
- 项目不能既没有 `host.entry` 也没有任何内核（报 `project.manifest.empty`）；
- 允许纯 Host（仅 `host`）、纯 Core-1（仅 `kernels`）、混合（两者皆有）与多内核。

## 4. 错误码与诊断（`keel.project.ProjectError` 家族）

所有错误都带稳定 `.code` 和可读中文消息（包含文件路径/字段/内核名与可执行改法提示），不泄露 Python traceback 作为用户主输出。

| 错误码 | 阶段 | 含义 |
|---|---|---|
| `project.not_found` | 发现 | 给定路径及其祖先没有 `keel.json`/`keel.toml` |
| `project.manifest.multiple` | 解析 | 同目录同时存在两种清单 |
| `project.manifest.parse` | 解析 | JSON/TOML 语法错误或顶层不是对象 |
| `project.manifest.toml_unavailable` | 解析 | Python 3.10 无 `tomllib` 且未安装 `tomli` |
| `project.manifest.schema` | 校验 | schema 缺失或不匹配 |
| `project.manifest.field` | 校验 | 未知字段、字段缺失、类型/标识符非法 |
| `project.manifest.path` | 校验 | 路径非法/逃逸项目根 |
| `project.manifest.path_missing` | 校验 | 声明的 Host 入口、依赖声明文件、内核源码或测试路径不存在 |
| `project.manifest.kernel_extension` | 校验 | 内核源码不是 `.core`/`.py` |
| `project.manifest.duplicate_kernel` | 校验 | 内核名重复（含自动发现同名冲突） |
| `project.manifest.empty` | 校验 | 既没有 Host 入口也没有内核 |
| `project.deps.missing` | 依赖 | Host 依赖声明中的包在当前 Python 环境未安装（不自动联网安装，附手动 `pip install` 命令） |
| `project.deps.version` | 依赖 | 当前环境已安装依赖版本不满足声明约束 |
| `project.deps.unsupported` | 依赖 | 依赖声明包含不安全/不支持的形式（git+/URL/本地路径/`-e`/非法语法） |
| `project.build.compile_failed` | 构建 | 内核 Core-1 检查/编译失败（带内核名/源文件/原因/改法） |
| `project.build.abi_mismatch` | 构建 | 内核没有可导出的 ABI v1 纯函数（类型不在标量/一维数组/固定 record 范围或全是副作用函数） |
| `project.build.invalid_artifact` | 构建 | 生成产物缺失/哈希不符/Host 绑定加载校验失败 |
| `project.run.failed` | 运行 | Host/内核执行失败（退出码、被沙箱拒绝等） |
| `project.test.failed` | 测试 | 项目测试存在失败 |

### 4.1 Host 依赖声明与检查（P3.1）

- 清单 `host.dependencies` 指向项目内 UTF-8 文本文件（示例 `host/dependencies.txt`）；每行一个包名与可选版本比较符（`==`、`!=`、`>=`、`<=`、`>`、`<`，可逗号组合），`#` 起为注释，空行忽略；
- 依赖检查只读取**当前 Python 环境**（`importlib.metadata`），不联网、不自动安装、不修改环境；`build_project`（含 `keel project build/run/test`）在构建任何内核前调用 `check_project_dependencies`，缺失/版本不满足即按稳定错误码失败，并给出手动 `pip install` 命令与改法；
- 依赖白名单基础（安全声明面）：仅允许 `包名[可选 extras]` + 简单版本比较符；明确拒绝 `git+`、`http(s)://`、本地路径、`-e`、`-r`、任意 pip 选项及无法解析的行，防止项目清单隐式引入任意安装源/代码执行；仅标准库项目可声明空文件或只写注释；
- API：`check_project_dependencies(project) -> report`（失败抛错，成功返回 `mode/file/declared/missing/version_mismatches`）、`inspect_project_dependencies(project) -> report`（只检查不抛错）、`parse_requirements_file(path)`；错误类 `ProjectDependencyError(ProjectError)` 已从 `keel.project` 导出；
- 版本比较采用数字分段比较（忽略预发布后缀，仅支撑项目声明的常见约束）。

## 5. 构建契约（P2.2）

- `build_project(path_or_project, *, out_dir=None, cc=None, clean=False) -> ProjectBuildResult`；
- 纯 Host 项目：不调用 C 编译器，只校验 Host 入口与构建目录元数据；
- 每个内核调用 Phase 1 的共享库编译/缓存链路（`compile_library_cached`），产物目录 `out_dir/<kernel_name>/`；
- 写入顶层 `project_build.json`（schema `keel.m13.projectbuild.v1`），记录项目名、Host 入口、各内核源码/源码哈希/产物 manifest/库哈希/导出函数/缓存状态；
- 通过 `CoreLibrary.load` 复核每个内核产物，确保 Host 绑定可加载；
- 相同输入与干净重建的库哈希/源码哈希可重复；
- 内核源码变更自动触发重编译；`clean=True` 清理构建目录后重建，不残留已移除内核的旧产物；
- 构建错误统一为 `ProjectBuildError`，含 `.code/.kernel/.source/.hint`，消息可定位到内核名与源文件。

## 6. 统一运行/测试契约（P2.3）

- `keel project build [DIR] [--out DIR] [--clean] [--json]`；
- `keel project run [DIR] [--out DIR] [--network allow] [--workspace rw] [--] [args...]`：
  - 先构建（或复用缓存），Batch 模式默认最小权限（网络 deny、workspace ro、配额沿用既有 runner 默认）；
  - Host 项目：在沙箱内执行 `host.entry`，传入 `args`，设置 `KEEL_PROJECT_ROOT` 与 `KEEL_PROJECT_BUILD_DIR`；
  - 纯 Core-1 项目：以原生路径执行唯一内核（多内核纯 Core-1 项目须指定 `--kernel NAME`，否则报 `project.run.ambiguous_kernel`）；
  - 退出码原样返回；错误可读且非零；
- `keel project test [DIR]`：先构建，再在受控子进程中运行 `tests` 路径（默认 `tests/`，支持 `unittest` 发现与独立 `.py` 测试），设置同样的环境变量；输出通过/失败摘要；失败返回非零；
- 保留旧 `keel core check/migrate/build/run`、`keel run/build/optimize/bench/internal` 行为并通过回归。

## 7. P2.1 红测与验收

- 红测文件：`tests/test_m13_project.py`；P2.1 先运行确认失败原因（`keel.project` API 尚未实现），本任务不改生产代码；
- 覆盖：纯 Host / 纯 Core-1 / 混合 / 多内核 / 自动发现 / TOML 等价 / 子目录向上发现；缺失清单、语法错误、schema/未知字段/路径逃逸/缺失路径/非法扩展名/重复内核/空项目/双清单歧义；缺失内核、ABI 不匹配、编译失败、缓存复用/源码变更失效/干净重建、构建产物可重复、CLI JSON 输出；统一 run 的纯 Host、纯 Core-1、混合（结果与纯 Python 参考一致）、参数透传、默认最小权限、错误定位；统一 test 的通过与失败摘要。
