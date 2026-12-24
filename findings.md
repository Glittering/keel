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

## 2026-12-24 M2 可行性探测（S0）

### F007 Python 列表不适合作为 Numba 原生加速入口；数组才可实测加速

- 环境：Python 3.13.15，`numba==0.68.1`、`numpy==2.5.5`、`llvmlite==0.50.0` 安装成功（系统 `/usr/bin/python3` 仍为 3.9）。
- 20 万元素纯 Python `dot`（列表 `[1.5]*n` / `[0.5]*n`）：中位 ~2.72ms。
- `@njit` 接收 Python `list[float]`：首次编译+运行 286ms；热调用中位 **106.4ms**（比纯 Python 慢约 39 倍，反射列表逐元素装箱/拆箱）。
- Python 列表→`np.asarray` 转换：两个 20 万列表约 **6.1ms**（单数组 ~3.0ms），已大于纯 Python 循环 2.72ms；转换后 `np.dot` 极快也补不回来。
- `np.ndarray(float64, 1-D, 200k)` 上纯 Python `zip` 循环：中位 **13.65ms**；`@njit` 同一循环 0.11–0.14ms（>90x）；`np.dot` 0.005ms。
- `array.array('d')`：纯 Python 循环 3.79ms；`np.asarray(array)` 零拷贝，但 Numba AOT 包装不接受 `array.array` 直接调用（`SystemError`）；仍需 numpy。
- 结论：要满足“同机 ≥3x 且不改语义”，热点入口必须是连续 `float64` 数组；Python 列表输入应走回退，而不是假装加速。

### F008 Numba 运行时导入/缓存加载开销大于 `hello_hotloop` 整体运行时间

- 全新进程 `import numpy` ~29ms；`import numba` ~111ms（再加首次 `njit` 编译 140–286ms）。
- `@njit(cache=True)` 第二次进程：`import` 约 0.10–0.12s，首次调用（加载缓存）约 53–88ms。
- M1 `keel run examples/hello_hotloop.py` 整体 wall 约 43–50ms（列表版）；numpy 数组脚本基线约 80–90ms（含 numpy 导入）。
- 结论：在子进程里 `import numba` + 缓存加载（>160ms）会直接违反 M2 验收 #5（优化后整体不超过基线）。需要运行时零 Numba/低开销的原生内核加载方式。
- 旁证：Numba `pycc` AOT 需额外 `setuptools`，生成的扩展模块仍需 `import numpy`（~29ms）才能调用，不能解决整体时间问题。
- 方案证据：系统有 `/usr/bin/cc`（Apple clang，LLVM）；把识别出的数值循环生成 C，由 clang `-O2 -ffp-contract=off` 编译为动态库，`ctypes.CDLL` 直接按 C ABI 调用，热调用中位 **0.106ms**，与纯 Python ndarray 循环 13.65ms 比约 **129x**，且无 numpy/numba 额外导入（脚本自身本来就要 import numpy）。该内核在 macOS `sandbox-exec` 内可正常 `dlopen` 与调用。
- 风险/限制：macOS 对**新路径**动态库首次 `dlopen` 有一次性校验开销（观察值 60–274ms，之后同路径进程 ~0.2–0.3ms）；因此缓存验证进程先加载，后续同路径运行走热路径；更换缓存路径后的首次运行可能承担一次性开销，报告需记录。

### F009 安全边界：优化器不在父进程执行用户代码

- 基线观察与验证基准都必须在沙箱子进程内执行用户脚本/函数；父进程只做 AST 解析、C 生成与 clang 编译，不 `import` 用户代码。
- 验证基准用与真实调用相同的 `float64` 1-D 连续数组和确定性输入，在子进程内比较解释路径与原生内核输出并计时；通过后写缓存。

### F010 Go daemon 抽离评估

- 当前环境无 `go` 工具链（`command -v go` 无结果）；M2 无并发运行、常驻服务或跨进程缓存共享需求；优化编排（AST、编译、验证）与 Python 子进程绑定紧密。
- 结论：M2 不抽 Go daemon，继续 Python runner（见 D016）；接口仍为 CLI/JSONL/JSON。

### F011 M2 S3 端到端实测（2026-12-24）

- 环境：macOS 27（arm64），Python 3.13.15，`/usr/bin/cc`（Apple clang），`numpy==2.5.5`。
- 缓存冷运行 `examples/hello_hotloop.py`（`keel run`，临时 `KEEL_CACHE_DIR`）：
  - 子进程 wall 101.08ms；`profile.top[0].func == "dot"`；`verification.cases == 3` 且 `outputs_equal: true`；
  - 同机基准 `baseline_median_ms` 约 13.2ms，`kernel_median_ms` 约 0.117ms，`speedup` **102.75x**（不同次运行 102–113x，稳定 ≥ 3x 验收目标）；
  - 状态 `prepared`，写入 `.keel/cache/<32-hex>/`（`meta.json`、`kernel.c`、`kernel.dylib`）。
- 缓存热运行（同一脚本第二次/第三次）：
  - 状态 `applied`，`cache.hit: true`，`runtime` 为 `calls=1, kernel_calls=1, fallback_calls=0, guard_passed=1, guard_failed=0`；
  - 子进程 wall 84.54ms / 80.77ms，低于基线观察运行的 101.08ms（验收 #5）；`benchmark` 与 `verification` 直接复用缓存元数据，不重新编译/基准。
- 守卫回退（先冷运行 `tests/fixtures/guarded_dot.py` 生成缓存，再切换输入）：
  - dtype：`arg0: dtype float32 != float64`，输出仍为 `dot=150000.000000`；
  - shape：`arg0: shape (100000,) != (200000,)`，输出 `dot=75000.000000`；
  - 非连续：`arg0: not contiguous`，输出 `dot=150000.000000`；
  - list：`arg0: type list != numpy.ndarray`，输出 `dot=150000.000000`；
  - 均为 `status=fallback`、`cache.hit=true`、`kernel_calls=0`、`guard_failed=1`，原因写入记录/报告/终端摘要。
- 缓存失效：删除缓存目录或更改 `KEEL_HW_FINGERPRINT`（`hw-A` → `hw-B`）后下一次运行自动 `prepared` 重建；新指纹生成不同 key，旧条目保留；再次运行 `applied`。
- 收益不足：`tests/fixtures/tiny_dot.py`（n=1）测得 speedup 0.199x < 1.2x，状态 `discarded`，原因含 `threshold`，不写缓存。
- 不支持代码：`tests/fixtures/dynamic_attr.py` 状态 `not_supported`，原因含 `attribute`/`interpreted`，不写缓存，输出正确。
- 验证器伪造内核（返回常数 42.0）：在子进程对比 3 组确定性输入时检出 `output_mismatch`，不写缓存（测试覆盖）。
- 测试：全量 **49/49 通过**（`.venv/bin/python -m unittest discover -s tests -v`，约 16.4s）；M1 26 条回归全部通过。
- 实现要点：`cache.py`（确定性 32-hex key、原子落盘 `pending`→`verified`、失效校验）；`_verify.py`（父进程仅准备配置，子进程沙箱内 `runpy` 加载函数、比对输出并用中位数计时，阈值 1.2x、5 次交替重复、3 组输入）；`optflow.py`（冷/热运行编排）；`_bootstrap.py`（AST 内存注入观察/守卫包装，不改源文件，过滤 Keel 包自身帧）；`runtime_opt.py`（懒加载 numpy/ctypes，保持热路径轻量）；`report.py`（Optimization 段与摘要）。
