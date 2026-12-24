# Keel 规划

> 状态（2026-12-24）：**M0 骨架完成（发布前事项待办）→ M1 安全运行与观察完成 → 下一步 M2**。
> 执行记录与测试证据见 `progress.md` / `findings.md`；测试代号见 `tests/`。

## 里程碑总览

| 阶段 | 目标 | 产出 | 状态 |
|---|---|---|---|
| M0 | 规划与骨架 | 文档、CLI 骨架、示例 | 完成（LICENSE/PyPI 名发布前再定） |
| M1 | 安全运行与观察 | `keel run` 沙箱 + 配额 + 运行记录 + 热点报告 | **完成**（26 条测试通过） |
| M2 | 自适应原生加速 | 热点特化 → 原生内核 → 守卫 → 回退 → 缓存 → 基准 | 下一步 |
| M3 | 自动证据与验收 | 测试套件接入、差分、fuzz、证据包与 verdict | 未开始 |
| M4 | Agent 闭环 | 报告 → Agent 诊断/补丁/PR → 三档权限 → Skill | 未开始 |
| 以后 | 可选扩展 | C/Rust/Triton 后端、形式合同/证明插件、类型子集 DSL、自有 IR | — |

---

## M0：规划与骨架（完成；发布前项待办）

- [x] 项目命名与仓库初始化
- [x] `README.md` / `docs/VISION.md` / `docs/ARCHITECTURE.md` / `docs/DECISIONS.md`
- [x] `keel` CLI（`status` / `plan` / `run`）
- [x] `examples/hello_hotloop.py` 验收样例（输入构造已修正，使 `dot` 为真实热点，D013）
- [ ] 发布前补齐 LICENSE、PyPI 包名检查（不阻塞 M1–M4 开发）

**验收**：`pip install -e python && keel status` 可运行（已用 Python 3.13 venv 验证）。

---

## M1：安全运行与观察（完成，2026-12-24）

**目标**：`keel run <script.py>` 能在默认沙箱和配额下运行普通 Python，结束产出机器可读的运行记录与热点报告；不改代码、不做自动加速。

实现范围（全部完成）：
- [x] 沙箱启动：macOS `sandbox-exec` 默认拒绝 SBPL（strength `partial`）；Linux `bwrap` 命令构造（strength `full`，见风险）；无后端时 `none` + 记录/报告警告。
- [x] 默认策略：无网络、工作区只读、仅本次运行的临时目录可写；`TMPDIR` 指向该目录，关闭字节码写入。
- [x] 配额：墙钟（父进程超时 `SIGKILL` 进程组）、CPU（`RLIMIT_CPU`，SIGXCPU/硬限 SIGKILL）、内存（父进程每 ~20ms 采样 RSS，超限 SIGKILL；macOS 27 无法调低 `RLIMIT_AS`/`RLIMIT_DATA`，D012）。
- [x] 采集：退出码/信号、耗时、CPU 时间、峰值 RSS、cProfile 热点 top-N、异常摘要（类型/消息/traceback）。
- [x] 记录：每次追加 `$KEEL_HOME/runs.jsonl`（默认 `~/.keel/runs.jsonl`）或 `--out DIR/runs.jsonl`；`report.md`、`profile.json`、`trace_digest`。
- [x] 报告：终端摘要 + `report.md`，显式标注沙箱强度、配额用量、热点、异常、证据路径。
- [x] 管理员/平台配额覆盖：`--wall-ms/--cpu-ms/--mem-mb`（不是开发者代码合同；超出默认由平台/管理员控制，非法值拒绝）。
- [x] M1 运行时实现为纯 Python 标准库 runner；Go daemon 抽离延后（D011）。

### M1 验收（docs 原始五条）

1. [x] `keel run examples/hello_hotloop.py` 在 30s 配额内完成，退出码正确：
   - 证据：`tests/test_run_basic.py::test_hello_hotloop_records_and_reports_dot_hotspot`；手工 wall ~46ms，exit 0。
2. [x] 无限循环示例在墙钟配额到点被杀，退出码非零，记录 `timeout: true`：
   - 证据：`tests/test_quotas.py::test_infinite_loop_example_times_out`（`examples/infinite_loop.py --wall-ms 800`）；`tests/test_quotas.py::test_wall_quota_kills_and_marks_timeout`；手工 `--wall-ms 1200` → 1205ms 被杀、exit 137、`timeout: true`。
3. [x] 尝试写工作区/工作区外/联网被默认策略拒绝（至少 partial）：
   - 证据：`tests/test_isolation.py` 三条（`write_workspace.py`、`write_outside.py`、`network_connect.py`），均 `PermissionError`，`sandbox.strength=partial`。
4. [x] 报告指出 `hello_hotloop.py` 的热点是向量点积循环 `dot`：
   - 证据：`test_hello_hotloop_records_and_reports_dot_hotspot` 断言 `top[0].func == "dot"`，报告/终端含 `dot`；手工 self 2.765ms、占 71.2%。
5. [x] 关掉网络也能完整工作：
   - 证据：M1 实现只用 Python 标准库（无第三方依赖、无外网调用）；子进程网络被沙箱拒绝；测试仅用 127.0.0.1 本地监听验证拒绝，不依赖外部网络。离线测试 `test_works_with_network_disabled_in_process` 用 sitecustomize 禁用父/子 Python 的 socket，`hello_hotloop.py` 仍正常完成。

测试命令：`.venv/bin/python -m unittest discover -s tests -v`（26 条通过）。

### M1 风险/局限（透明记录）

- **Linux `full` 沙箱路径只做了命令构造单元测试**，未在 Linux 实机验证（当前开发机为 macOS 27）。已知待修：bwrap 下 Python 是 bwrap 的子进程而不是同 PID，当前 RSS 采样只读根 PID，Linux 实机验证时必须改为按进程组聚合 RSS 并复测。M2 前/部署到 Linux 时补实机验证；未验证前 Linux 上对外只能称“待验证的 bwrap 路径”。
- macOS 沙箱强度为 `partial`（不是内核级强隔离）；内存配额靠 20ms 轮询 RSS，极端瞬间峰值可能略超配额后才被杀（M1 可接受，记录峰值）。
- cProfile 会带来开销，只用于 M1 观察；它不改变脚本语义，但不用于精确性能结论。
- 默认 `profile.json`/`report.md` 只保留最近一次；历史记录在 `runs.jsonl` 追加。

---

## M2：自适应原生加速（下一步）

**目标**：对 M1 找到的热点自动编译原生内核、加守卫、失败回退、实测有效才启用。

范围（做）：
- 优化器骨架（Python）：读 RunRecord/profile，选热点（函数/循环），记录“为什么没快起来”；
- Numba/LLVM 后端：数组/标量数值循环特化（首先验证 `hello_hotloop.py` 的 `dot`）；
- 守卫：入口检查类型/形状/标志；失败直接走原 Python；
- 基准：同机、同输入、比对输出；加速比低于阈值（如 1.2x）丢弃；
- 缓存：`code_hash + 类型形状 + 平台` 键，落盘 `.keel/cache/`；
- 版本对照：加速路径与解释路径输出逐项一致才算通过；
- 评估 Go daemon 抽离（见 D011；有并发/IPC 需求或性能收益证据再做，否则 Python runner 继续演进）。

不做：任意 Python 代码的自动加速承诺；C 扩展/副作用/并发语义的特殊优化；GPU；改测试/期望值。

**验收**（保持原规划）：
1. `hello_hotloop.py` 的循环在同机测得稳定加速（目标 ≥ 3x，且输出与基线一致；`hello_hotloop` 输入已改为低成本构造，D013）；
2. 传入不同 dtype/形状/非连续输入时守卫失败 → 回退，结果正确；
3. 删除缓存或更换硬件指纹后自动重建；
4. 不支持的代码（如动态属性操作）自动保持解释执行，报告写明原因；
5. 优化后整体运行时间不高于基线（编译开销计入缓存后摊薄）。

**风险**：Numba 只覆盖数值子集；若 Numba 不可用，M2 退化为“只报告 + 建议”。需在 M2 开始前确认本机 Python 3.13 可用的 Numba 版本（或调整验证环境并记录决策）。

---

## M3：自动证据与验收

**目标**：把“怎么算对”的来源自动化，产出证据包与 verdict。

范围（做）：
- 发现并运行项目已有测试（pytest/unittest），结果纳入证据；
- 差分：新旧版本 / 特化与解释路径在采样输入上对比；
- fuzz/属性测试：对推断出的边界值、类型形状自动生成用例（MVP 可先有限组合）；
- 基准：重复运行、中位数、离群剔除；
- 证据包 `EvidenceBundle` 与 `verdict`（通过 / 失败 / 证据不足）；
- 测试保护：记录测试文件哈希，任何修改测试的行为被标记。

不做：形式合同、定理证明、覆盖率强门禁。

**验收**：
1. 对任一候选补丁/内核，能生成完整 `EvidenceBundle` JSON 与 markdown 摘要；
2. 人为制造一个输出不一致的内核 → 差分捕获 → verdict 为 fail；
3. 人为削弱测试 → 被测试保护规则标记，不参与判定或直接拒绝；
4. 报告中的加速比与手动基准误差在可接受范围（如 ±15%）。

---

## M4：Agent 闭环

**目标**：Agent 读报告，提出补丁/优化，按权限模式走审核；人只在需要决策时出现。

范围（做）：
- 诊断/补丁提示与工具：Agent 拿到报告、verdict、相关代码片段；
- 三种模式：`advisory`（只报告）、`pr`（默认，开 PR/分支等人审）、`auto`（白名单低风险自动合 + 可回滚）；
- 白名单示例：加本地注解、循环不变量外提、独立纯函数的 Numba 特化标记；
- 禁止改测试/期望值/策略；所有 Agent 产物带证据包与审计日志；
- Skill：`skills/keel/SKILL.md`，教编码 Agent 运行、读报告、提 PR。

不做：让 LLM 进执行热路径；无人值守自动改核心逻辑/公共 API/数据布局/并发代码。

**验收**：
1. 运行 `keel run` → Agent 产出可读诊断，并生成一个带证据包的 PR；
2. 任何模式下 Agent 不会静默修改工作区（`git status` 干净或仅分支改动）；
3. 尝试改测试时被拒绝并记录原因；
4. `auto` 模式只接受白名单变换，越界即回退到 PR 模式；
5. 无 Agent/无网络环境下 M1–M3 功能不受影响。

---

## 以后（明确不在当前路线图）

- C/Rust 手写内核后端、Triton/GPU 后端；
- 高风险模块可选的形式合同/证明插件；
- 可选类型子集或带标注的 DSL；
- 自有 IR / 新语言（只有当前路线撞到硬天花板时才重新评估）；
- 自定义 VM / 重写解释器。

---

## 优先级与砍需求原则

1. **正确性 > 速度**：任何加速若不能证明语义一致，就保留解释执行；
2. **使用成本 > 功能多**：默认零声明、零配置；需要声明的东西一律降级为可选；
3. **确定性 > 智能**：执行路径不引入 LLM 和随机性；
4. **可回滚 > 自动化程度**：先能安全退回，再谈自动合入。

## 开放问题

- ~~Go daemon 从 M1 就拆分，还是先纯 Python runner、再抽 daemon？~~ 已决定（D011）：M1 纯 Python runner，Go daemon 延后到 M2 评估；接口保持 CLI / JSONL / JSON 语言无关。
- Numba 作为 M2 唯一后端是否足够验证闭环？倾向：先证明一条路，再加后端；实施前先验证 Python 3.13 环境兼容性。
- 包名 `keel-runtime` 是否与 PyPI 现有包冲突，发布前查询。
- Linux `full` 沙箱（bwrap）需要 Linux 实机验证后才能作为已证实的隔离能力。
