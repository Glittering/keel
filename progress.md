# Progress（执行日志）

## 2026-12-24

### S0 准备（进行中）

- 建立 M1 工作分解（task_plan.md）、发现记录（findings.md）。
- 发现 F001：原 `hello_hotloop.py` 热点是向量构造而非 `dot`，修正样例输入构造为低开销确定性列表。
- 发现 F002：macOS 27 无法调低 RLIMIT_AS/DATA → 内存配额改用 RSS 轮询。
- 发现 F003：本机 sandbox-exec 可用（partial），禁网/只读工作区/仅临时目录可写已验证。
- 下一步：写 S1 单元测试并跑红。
