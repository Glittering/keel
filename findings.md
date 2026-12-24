# Findings（实现发现与证据）

> 外部/实测证据都记在这里；影响规划的结论再进 `docs/DECISIONS.md`。

## 2026-12-24 M1 准备

### F001 `hello_hotloop.py` 原样例的热点不是 `dot`（需修正样例）

- 证据：`.venv/bin/python` 用 cProfile 跑原样例，按 tottime 排序：
  - `make_vec` 0.028s（self），`Random.random` 0.019s，`dot` 0.003s。
  - 原因：`make_vec` 生成 40 万个随机数，属于 Python + 随机数开销，比 20 万次点积循环更热。
- 与规划冲突：M1 验收 #4 要求报告指出热点是向量点积循环 `dot`；M2 验收也要求加速 `dot`。
- 处理：把样例的输入构造改为低开销确定性列表（`[1.5] * n`、`[0.5] * n`），保留 `dot` 函数与 20 万规模不变。修复后 cProfile：`dot` 0.003s 为唯一显著热点。
- 性质：属于修正 M0 样例偏差，不改变 M1/M2 目标与范围。

### F002 macOS 27 上 `RLIMIT_AS` / `RLIMIT_DATA` 无法调低

- 证据：Python 3.13 中 `resource.setrlimit(RLIMIT_AS, (512MB, 512MB))` 报
  `ValueError: current limit exceeds maximum limit`（即使 8GB 也报错；RLIM_INFINITY 设置成功但无约束）。
  进程当前虚拟地址空间在 `ps` 中约 488GB（dyld 共享缓存/ASLR 映射），降低地址空间上限不可行。
- 影响：M1 内存配额不能靠 `RLIMIT_AS`/`RLIMIT_DATA`，必须用**父进程轮询子进程 RSS，超限时 SIGKILL**，并在报告中标记 `memory_limit`。
- `RLIMIT_CPU` 可用：`setrlimit(RLIMIT_CPU, (1, 2))` 后忙等进程约 1s 收到 SIGXCPU 退出（returncode -24）。
- `os.wait4(pid, ...)` 可拿到子进程 `ru_maxrss`（macOS 单位为字节，Linux 为 KB）与 CPU 时间；用 `ps -o rss= -p <pid>` 可采样存活进程 RSS（KB）。实测子进程 64MB 时 wait4 与 ps 一致（76.8MB RSS）。

### F003 `sandbox-exec` 在本机可用，且会 exec 目标进程（同 PID）

- 证据：`sandbox-exec -f profile python ...`：
  - `(deny default)` + 最小 allow（process-exec/process-fork/file-read*/写临时目录/sysctl-read/mach-lookup）可启动 Python 3.13。
  - 写工作区文件：`PermissionError [Errno 1]`（denied）。
  - 写允许的临时目录：成功。
  - 连接 `127.0.0.1:1`：`PermissionError [Errno 1]`（denied）。
- 启动后子进程 PID 与 `Popen.pid` 相同（`sandbox-exec` exec 成 Python），RSS 采样可直接按 PID 进行。
- 沙箱强度：macOS 记为 `partial`（sandbox-exec）；`sandbox-exec` 缺失时降级 `none` 并在报告警告。

### F004 环境

- 系统 `/usr/bin/python3` 是 3.9，不满足 `requires-python >= 3.10`；本项目开发 venv 用 Homebrew Python 3.13（`.venv`）。
- 测试沿用 Python 标准库 `unittest`，不引入额外测试依赖；运行方式：`.venv/bin/python -m unittest discover -s tests -v`。

## 2026-12-24 M1 收尾

### F005 macOS 不允许嵌套 `sandbox-exec`；离线验证改用 socket 注入禁用

- 尝试用外层 `sandbox-exec`（deny network）包住 `keel run` 来做整进程离线复核，内层 `sandbox-exec` 启动时报
  `sandbox-exec: sandbox_apply: Operation not permitted`（macOS 不支持嵌套沙箱）。
- 结论：不是 Keel 缺陷；无法用嵌套沙箱做离线复核。替代证据：`tests/test_run_basic.py::test_works_with_network_disabled_in_process`
  通过 `sitecustomize.py` 把父/子 Python 进程的 `socket.connect/connect_ex/create_connection/getaddrinfo` 全部替换为抛错，
  `keel run examples/hello_hotloop.py` 仍正常完成（exit 0、热点 dot）。
- 补充证据：M1 全部实现仅依赖 Python 标准库；`python/src/keel/` 无网络模块调用；沙箱对子进程网络拒绝已由集成测试验证。

### F006 验收覆盖补齐

- `test_write_outside_workspace_is_denied`：写工作区外路径被 `PermissionError` 拒绝（对应 M1 验收 #3 的“工作区外”）。
- `test_infinite_loop_example_times_out`：直接对 `examples/infinite_loop.py --wall-ms 800` 验收超时（验收 #2）。
- `test_works_with_network_disabled_in_process`：离线验收（验收 #5）。
- 全量测试：26 条通过（4.36s）。
