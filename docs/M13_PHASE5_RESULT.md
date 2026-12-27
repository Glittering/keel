# M13 Phase 5 验收记录

## P5.1 AI 项目工作流与 Agent 技能文档（已完成）

- **红测**：先提交 `tests/test_m13_ai_workflow.py`（`88648bf test(m13-p5.1): AI 项目工作流文档、模板与技能入口红测`，4 项），在文档/模板缺失时运行全部失败（`/tmp/m13_p51_red.log`：缺 `docs/AI_PROJECT_WORKFLOW.md`、SKILL/README 缺 M13 入口、模板缺失）；实现后 4 项通过（`/tmp/m13_p51_run2.log`，0.271s）。
- **新增内容**：
  - `docs/AI_PROJECT_WORKFLOW.md`：完整流程（需求→完整 Host→测试/验证→profiling/识别热点→仅适合热点写 Core-1→接口/类型校验→构建→测试→性能对比→保留或回退）、项目命令（`keel project build/test/run`、`keel core check`、`keel service start`）、错误修复闭环（类型错误/结果错误/ABI 不匹配/编译失败）、长驻服务受管入口、禁止事项（不为了使用 Core-1 强行重构全部逻辑/不牺牲正确性/不改旧测试期望/不伪造基准/不夸大隔离与 AI 成功率）与明确说明 P5.2 真实评测 harness 尚未实现；
  - `skills/keel/SKILL.md`：追加“M13 AI 项目工作流（Host + Core-1）”入口，链接工作流文档/模板/提示词并给出关键命令与红线；
  - `README.md`：在支持矩阵前新增“M13 AI 项目工作流（Host + Core-1，v0.19.0）”章节，说明双层项目结构、工作流文档/模板/提示词位置、关键命令、macOS/Linux 隔离限制与 P5.2 未完成评测；
  - `templates/m13_host_app/`：可直接复制的纯 Host 模板（`keel.json`、`host/main.py`、`host/dependencies.txt`、`tests/test_main.py`、`README.md`），模板 README 写明先完整 Host、测试全通过、只有真实热点才写 Core-1、结果必须持平、错误修复约束；
  - `templates/m13_ai_project/prompt.md` 与 `error_recovery.md`：编码 Agent 工作流提示词与错误修复闭环模板（类型错误/结果错误/ABI/编译失败 + 修复后命令链）。
- **验收结果**：
  - `PYTHONPATH=python/src .venv/bin/python -m unittest tests.test_m13_ai_workflow -v`：**4 tests OK**（0.271s，`/tmp/m13_p51_run2.log`）；
  - 模板真实可用：`keel project build`、`keel project test`（`tests=2` 全通过）、`keel project run -- --count 5` 输出 `"sum_squares": 55`；
  - 文档/模板检查覆盖关键章节、命令、错误修复类型、禁止事项、SKILL/README/提示词入口，无虚假功能宣称（明确标注 P5.2 未实现与 Linux 实机未测）；
  - M13 全回归（ai_workflow/core_abi/project/host_apps/service/capabilities）：**94 tests OK**（42.394s，`/tmp/m13_p51_m13_reg2.log`）。
- **后续**：P5.2 评测 harness（`bench/m13_ai/`）尚未开始，需覆盖纯 Python/爬虫/Web API/混合项目/错误修复/热点优化场景，支持外部 Agent 命令与确定性 fixture Agent，输出真实 JSON 报告并明确不冒充真实 AI 成功率。

## P5.2 AI 项目构建评测与指标（已完成）

- **红测**：先提交 `tests/test_m13_ai_eval.py`（`271b95e test(m13-p5.2): AI 项目构建评测 harness 与确定性 fixture Agent 红测`，3 项），harness 缺失时全部失败（`/tmp/m13_p52_red.log`）。
- **实现内容**：
  - `bench/m13_ai/run_ai_eval.py`：真实调用 `keel project build/test/run`（隔离工作区，复制项目时排除 `.keel`/`__pycache__`/`.git`），输出 schema `keel.m13.ai_eval.v1` JSON 报告；支持 `--fixture-agent` 与可注入外部 `--agent-cmd`（互斥，环境变量 `KEEL_AI_EVAL_SCENARIO/CONTEXT/OUT/WORKSPACE/PROMPT/REPO`）；
  - 8 个场景：`pure_python_app`、`crawler`、`web_api`、`mixed_project`、`fix_abi_type_error`、`fix_result_error`、`optimize_hotspot`、`optimize_full_test_gate`；
  - 证据不信任 Agent 自报：`core1_selected` 只从实际 `project_build.json` 的已构建 kernels 判断，`kernel_files` 扫描实际 `kernels/*.core`；纯 Host 应用出现内核文件/已选内核判 `wrong_layer` 失败；`tests/`、`.keel/`、`.git/` 与 workspace 外路径的写入动作被拒绝；
  - 错误修复场景基线真实失败（ABI 场景为 Core-1 运行时 `CoreAbiTypeError`，结果场景为 Host 参考对比失败），修复后全量测试通过且 python/core1 输出逐字段一致；
  - 优化场景基线真实运行纯 Python（size=100000、repeat=5）记录 `baseline_ms`，优化后真实运行 Core-1 记录 `final_ms`、`speedup` 和结果一致性，并要求优化后完整测试全量通过才保留优化；
  - `bench/m13_ai/fixture_agent.py`：确定性 CI fixture，依据 context 中的基线测试结果与项目文件决定动作（基线失败→修复既有内核；基线通过且存在 `host/stats.py` 热点→添加内核与声明；否则保持纯 Host），不是真实 AI 模型；
  - 报告顶层固定 `fixture_agent_is_real_ai=false`、`real_agent_evaluated=false`、`real_ai_success_rate=null`、`summary.real_agent_pass_rate=null`，并在 `note` 明确“内置 fixture Agent 不代表真实 AI 成功率；真实 AI Agent 未接入/未测；外部 --agent-cmd 亦不自动视为真实 AI 成功率”；
  - `bench/m13_ai/agent_prompt.md` 与 `bench/m13_ai/scenarios/`（compute_base 纯 Host 统计项目 + 额外回归测试模板）。
- **验收结果**：
  - `PYTHONPATH=python/src .venv/bin/python -m unittest tests.test_m13_ai_eval -v`：**3 tests OK**（`/tmp/m13_p52_run2.log`，12.286s）；
  - fixture 全量真实运行：8/8 场景通过（`/tmp/m13_p52_report2.json`、`/tmp/m13_p52_harness2.log`）；基线证据：fix_abi/fix_result 基线 build 通过但测试失败，修复后 2 项测试通过；optimize_hotspot 真实耗时约 `3.80ms -> 1.79ms`（speedup≈2.12x），optimize_full_test_gate 约 `3.81ms -> 1.68ms`（speedup≈2.27x），输出一致；
  - 外部 Agent 注入测试验证环境变量、提案应用、`wrong_layer` 检出与报告诚实字段（外部命令返回 0 但错误分层仍判场景失败，harness 返回 1）；
  - M13 全回归（7 个模块，含新增 `test_m13_ai_eval`）：**97 tests OK**（54.784s，`/tmp/m13_p52_m13_reg.log`）；
  - 旧 9 模块回归：**79 tests OK**（40.093s，`/tmp/m13_p52_old_reg.log`）。
- **已知限制/未测项**：内置 fixture 是脚本化 CI 夹具，不代表真实 AI 能力；真实 AI Agent 未接入/未测；报告中的性能为单机单次进程内计时（仅记录、不设跨机门槛）；场景基线为固定模板，未覆盖任意用户项目；`--agent-cmd` 由调用方提供，harness 不验证其是否为真实 AI；macOS/Linux 隔离限制沿用 Phase 4 记录。
