# Progress（执行日志）

## 2026-12-24

### S0 准备（进行中）

- 建立 M1 工作分解（task_plan.md）、发现记录（findings.md）。
- 发现 F001：原 `hello_hotloop.py` 热点是向量构造而非 `dot`，修正样例输入构造为低开销确定性列表。
- 发现 F002：macOS 27 无法调低 RLIMIT_AS/DATA → 内存配额改用 RSS 轮询。
- 发现 F003：本机 sandbox-exec 可用（partial），禁网/只读工作区/仅临时目录可写已验证。
- 下一步：写 S1 单元测试并跑红。

### S1 策略与沙箱构造（完成）

- 测试先行：`tests/test_policy_sandbox.py`（12 条）先提交（红：`ModuleNotFoundError: keel.policy`）。
- 实现：`python/src/keel/policy.py`（默认策略、管理员配额覆盖、校验、序列化）；`python/src/keel/sandbox.py`（macOS SBPL profile、Linux bwrap、降级 none + 警告、SBPL 字符串转义）。
- 结果：12/12 通过。
- 下一步：S2 集成测试（hello_hotloop 热报告、异常/退出码、隔离、记录追加）。
