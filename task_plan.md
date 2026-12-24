# Task Plan（执行工作记忆）

> 规范来源：`docs/PLAN.md`（规划）、`docs/ARCHITECTURE.md`（架构）、`docs/DECISIONS.md`（决策）。
> 本文件只记录当前执行状态和工作分解；规划冲突时以 `docs/PLAN.md` 为准，任何偏离先写 DECISIONS.md 再改。

## 当前目标

**M1 已完成（2026-12-24）**；下一个里程碑：**M2（自适应原生加速）**。

M1 验收结果（docs/PLAN.md，全部通过）：
1. [x] `keel run examples/hello_hotloop.py` 在 30s 配额内完成，退出码 0；
2. [x] `examples/infinite_loop.py` 墙钟配额到点被杀，退出码 137，记录 `timeout: true`；
3. [x] 写工作区/工作区外/联网均被默认沙箱拒绝（macOS `partial`）；
4. [x] 报告指出 `hello_hotloop.py` 的热点是 `dot`；
5. [x] 离线（禁用 socket）也能完整运行。
- 测试：26/26 通过（`.venv/bin/python -m unittest discover -s tests -v`）。

## 工作协议

- 每个切片：**先写测试 → 跑出红 → 写实现 → 跑绿 → 更新 progress.md/findings.md → commit**。
- 不扩大当前里程碑范围；发现必须偏离规划的问题：先把证据写进 `findings.md`，决定写进 `docs/DECISIONS.md`，再改。
- 测试夹具里的失控循环/内存分配要带安全上限，避免红测或缺陷导致挂起/孤儿。

## M1 切片（完成）

- [x] **S0 准备**：修复验收样例热点偏差；建立工作记忆文件。
- [x] **S1 策略与沙箱构造**：Policy/覆盖/校验；macOS SBPL；Linux bwrap；none+警告（12 测试）。
- [x] **S2 运行、观察与隔离**：沙箱执行、cProfile 热点、异常/退出码、RunRecord/report、工作区/网络隔离（+7 测试）。
- [x] **S3 配额强制**：wall/CPU/memory 配额与归因、非法配额拒绝（+4 测试）。
- [x] **S4 验收与收尾**：补齐工作区外/无限循环示例/离线 3 条验收测试（+3 测试）；更新规划、架构、决策、README；版本 0.1.0。
  - 偏差已记录：D011（Go daemon 延后，M1 用 Python runner）、D012（macOS 内存配额改 RSS 轮询）、D013（样例输入修正）。

## M2 切片（进行中）

- [x] **S0 可行性探测**（2026-12-24）：确认 Python 3.13 下 Numba 0.68.1 可用但热路径开销/列表性能不满足验收；决定 clang/LLVM AOT C 内核 + ctypes（D014），样例输入改为 numpy float64 数组（D015），不抽 Go daemon（D016）。证据 F007–F010。
- [ ] **S1 优化器选择与报告**：从 RunRecord/profile 选热点（`dot`）、给出“为什么慢/是否可特化/不支持原因”；测试先行。
- [ ] **S2 特化内核 + 守卫 + 回退**：clang/LLVM AOT 编译数值归约（`dot` 类）为原生内核 + ctypes；入口守卫 dtype/形状/连续性；失败/不支持走原 Python；测试先行。
- [ ] **S3 实测基准与缓存**：同机同输入新旧输出一致 + 加速比阈值 ≥1.2x；按 code_hash/类型形状/平台/硬件指纹缓存与失效重建；验收 5 条（#5 整体时间）。

## 阶段状态

- M0：完成（发布前 LICENSE/PyPI 名待办）
- M1：**完成**（26/26 测试；五条验收通过）
- M2：下一步（未开始）
- M3/M4：未开始

## Errors Encountered

记录在 `progress.md` 日志；关键失败与修正：F001 样例热点偏差、F002 macOS RLIMIT_AS/DATA 不可用、F005 嵌套 sandbox-exec 不可用。
