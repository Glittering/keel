# M13 AI 项目工作流（Host + Core-1）

> 适用对象：使用 Keel 构建/优化项目的编码 Agent 与开发者。本文定义“先完整 Host、再按证据决定是否下沉 Core-1”的工作流；不改变 Core-1 语言，不要求所有代码使用 Core-1，不承诺未实现的自动化能力。

## 1. 总流程

```text
需求 → 选择 Host 完成完整应用 → 测试/验证 → profiling/识别热点
     → 仅对适合热点写 Core-1 → 接口/类型校验 → 构建 → 测试
     → 性能对比 → 决定是否保留优化（否则回退）
```

## 2. 第 1 步：需求与 Host 完整应用

- 先明确输入/输出、边界条件、错误行为与验收标准；用 Python 标准库或成熟依赖实现**完整可运行**的 Host 应用。
- 项目结构使用 `keel.json` 声明 `host.entry`、可选 `host.dependencies` 与 `tests`；从模板 `templates/m13_host_app` 开始，或参考 `examples/m13_web_api`、`examples/m13_mixed_analytics`。
- 默认最小权限：网络/写入/子进程/额外路径需显式参数（`--network allow`、`--workspace rw`、`--allow-read`、`--allow-write`、`--subprocess` 等），长驻服务使用 `keel service start`。

```sh
keel project build DIR
keel project test DIR
keel project run DIR -- [host args]
```

## 3. 第 2 步：测试/验证

- 在 `tests/` 写自动化测试，运行 `keel project test DIR`，必须全部通过后再进入热点分析。
- 测试保护已有行为：后续任何 Core-1 优化都不得修改既有测试期望来变绿；结果与纯 Python 参考必须一致。

## 4. 第 3 步：profiling 与识别热点

- 对普通脚本用 `keel run script.py --out .keel-out --verbose` 或 `keel build script.py --out .keel-out` 查看热点、回退原因与加速比；对项目用 `keel project build DIR` / `keel project run DIR` 查看宿主机与内核构建结果。
- profiling/热点证据必须来自真实运行；区分 Host 逻辑（I/O、HTTP、数据库、字符串、控制流）与纯计算热点。
- 只有**纯计算、输入输出边界清晰、数值占主导**的热点才适合下沉到 Core-1；不要为了用 Core-1 强制重写全部逻辑。

## 5. 第 4 步：仅对适合热点写 Core-1

- Core-1 是有限核心语言：标量/数组/record/enum/Result/Option/受限 match/循环与 `main` 输入输出边界；不是完整 Python。
- 必须在 `kernels/*.core` 写候选并用 `keel core check kernels/foo.core` 做语法+语义+IR 可编译校验（接口/类型校验门禁），非法候选不得进入构建或合并。
- 明确记录选择 Core-1 的证据：热点函数、数据规模、调用边界；不适合的热点保留 Host，并注明原因（如 dict/字符串/HTTP/闭包）。

## 6. 第 5 步：构建、测试与性能对比

```sh
keel core check kernels/foo.core
keel project build DIR
keel project test DIR
keel project run DIR -- [args]
```

- 构建后必须重跑完整测试，不只测试被优化函数。
- 性能对比使用可复现命令与真实数据，记录小/大数据规模、重复次数、Host 参考结果 vs 混合结果（结果必须一致）、耗时与启动/内存开销；短时间小数据可能因跨层调用开销更慢，必须如实记录。
- 只有“结果正确 + 完整测试通过 + 性能实测有收益（或明确满足目标）”才保留优化；否则回退（删除/不接 Core-1 内核，保留 Host 路径），不得牺牲正确性或用虚假基准宣称成功。

## 7. 第 6 步：长驻服务

完整 Host 应用若需后台运行，使用受管的 `keel service start`（状态/日志/健康/停止/重启、资源限制与能力准入），不要用 `keel run --long-running` 绕过 Service Runtime：

```sh
keel service start DIR --name api --network allow --health-url "http://127.0.0.1:{port}/health" --json
keel service status DIR --name api --json
keel service logs DIR --name api --lines 50
keel service stop DIR --name api --json
```

## 8. 错误修复闭环

遇到失败不得修改旧测试或降低门槛，按错误类别定位并重跑完整测试：

- **类型错误**：Core-1 类型/参数/返回不匹配 → 对照 `keel core check` 输出修正内核签名或调用边界；Host 侧 Python 类型问题修正 Host 并补测试。
- **结果错误**：与纯 Python 参考结果不一致 → 先停用/回退 Core-1 内核保留正确 Host，缩小数据规模并补差分测试，定位边界/溢出/索引/record 布局问题；修复前不得保留优化。
- **ABI 不匹配**：导出函数、参数/返回布局、record 字段与 Host 绑定或构建清单不一致 → 重新对齐 `docs/ABI_M13.md` 与绑定，运行 `keel project build`/`keel project test`，不得手改产物绕过校验。
- **编译失败**：C 编译器或 Core-1 codegen 错误 → 读 `keel project build` 错误码/日志，先修复语法/语义/编译器问题；无法修复时保留 Host 实现并如实记录，不静默降级成“已完成优化”。

每次修复后：`keel core check`（如涉及 Core-1）→ `keel project build` → `keel project test` → 性能复测与结果一致性确认。提示词与修复模板见 `templates/m13_ai_project/prompt.md`、`templates/m13_ai_project/error_recovery.md`。

## 9. 明确禁止

- 不为了使用 Core-1 强行重构全部逻辑或把 I/O/HTTP/字符串/数据库塞进 Core-1。
- 不牺牲正确性换取性能；不修改已有测试/期望/策略来让结果变绿；不伪造基准或跳过完整测试。
- 不宣称 macOS/Linux 沙箱等价隔离；不把未验证的 Linux 能力测试写成已通过。
- 不把 AI 工作流文档或 CI fixture 当评测结果：`bench/m13_ai/run_ai_eval.py` 支持外部 `--agent-cmd` 与确定性 fixture Agent，输出真实 build/test/run 证据；fixture 仅用于 CI 确定性检查，真实 AI Agent 尚未接入/未测，不得把 fixture 通过率当成真实 AI 成功率。

## 10. 模板与示例

- `templates/m13_host_app/`：可直接复制并运行 `keel project build/test/run` 的纯 Host 模板（含测试与 README）。
- `templates/m13_ai_project/prompt.md`：给编码 Agent 的项目工作流提示词模板。
- `templates/m13_ai_project/error_recovery.md`：类型/结果/ABI/编译错误修复闭环模板。
- 示例项目：`examples/m13_web_api`（纯 Host Web API）、`examples/m13_mixed_analytics`（Host+Core-1 混合计算）、`examples/m13_crawler`（显式网络/写入权限）、`examples/m13_service_app`（受管服务 fixture）。
