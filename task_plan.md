# Task Plan（执行工作记忆）

> 规范来源：`docs/PLAN.md`（规划）、`docs/ARCHITECTURE.md`（架构）、`docs/DECISIONS.md`（决策）。
> 本文件只记录当前执行状态和工作分解；规划冲突时以 `docs/PLAN.md` 为准，任何偏离先写 DECISIONS.md 再改。

## 当前目标

**M1：安全运行与观察** —— 完成并验收后再进入 M2。

M1 验收标准（docs/PLAN.md）：
1. `keel run examples/hello_hotloop.py` 在 30s 配额内完成，退出码正确；
2. 无限循环示例在墙钟配额到点被杀，退出码非零，记录 `timeout: true`；
3. 尝试写工作区外/联网的示例被默认策略拒绝（至少 partial）；
4. 报告指出 `hello_hotloop.py` 的热点是向量点积循环 `dot`；
5. 关掉网络也能完整工作。

## 工作协议

- 每个切片：**先写测试 → 跑出红 → 写实现 → 跑绿 → 更新 progress.md/findings.md → commit**。
- 不扩大 M1 范围：不做自动改代码、不做原生编译、不接 Agent、不做网络升级 UI。
- 发现必须偏离规划的问题：先把证据写进 `findings.md`，决定写进 `docs/DECISIONS.md`，再改。

## M1 切片

- [x] **S0 准备**：修复验收样例热点偏差（random 生成比 dot 更热）；建立工作记忆文件。
- [ ] **S1 策略与沙箱构造**（单元测试先行）
  - Policy 默认值/覆盖/校验；macOS socket 沙箱 profile（默认拒绝、禁网、只写临时目录、工作区只读）；Linux bwrap 路径；无沙箱能力时降级 none + 警告。
- [ ] **S2 运行、观察与隔离**（集成测试先行）
  - `keel run` 在沙箱内启动普通 Python；cProfile 观察热点；异常摘要；退出码；RunRecord JSONL 追加；report.md + 终端摘要；工作区写入被拒；联网被拒；`--out` 与 `KEEL_HOME` 默认目录。
- [ ] **S3 配额强制**（集成测试先行）
  - 墙钟超限 kill 并记 `timeout: true`；CPU 配额（RLIMIT_CPU）；内存配额（轮询 RSS，超限 kill）；退出码与记录字段。
- [ ] **S4 验收与收尾**
  - 跑全量测试 + 人工复核 M1 五条验收；更新 docs/PLAN.md、README、ARCHITECTURE（如实现细节有偏差）、DECISIONS（如决策）；决定 Go daemon 抽取时点（开放问题）。

## 阶段状态

- M0：完成（骨架提交 `06e21a2`）
- M1：进行中（S0）
- M2–M4：未开始

## Errors Encountered

（见 progress.md 的日志）
