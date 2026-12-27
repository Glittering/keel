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
