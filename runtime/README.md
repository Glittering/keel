# runtime/

Go 执行守护进程 `keeld` 的占位目录。**D011：M1 用 Python 标准库 runner 交付；D016：M2 评估后仍不抽离 Go daemon（无 Go 工具链、无并发/IPC/性能瓶颈证据）。**

当前运行时与 M2 优化全部在 `python/src/keel/`：
- `sandbox.py`、`policy.py`、`runner.py`、`_bootstrap.py`、`record.py`、`report.py`、`cli.py`
- `optimizer.py`、`codegen.py`、`runtime_opt.py`、`cache.py`、`_verify.py`、`optflow.py`

以后若有并发运行、常驻服务或跨进程缓存共享的实测需求，再按同一 CLI / JSON / JSONL 契约抽离：

```text
runtime/
├── go.mod
├── cmd/keeld/main.go
└── internal/
    ├── sandbox/   # 受限进程启动（默认无网络、只读工作区）
    ├── policy/    # 平台默认策略与管理员升级
    ├── quota/     # wall / CPU / 内存 / IO 上限
    ├── runner/    # 启动 python 入口，收集退出信息
    ├── tracer/    # 热点与调用数据接收
    └── record/    # RunRecord 追加写入（JSONL）
```

抽离的触发条件（写入 docs/PLAN.md / DECISIONS.md 再动手）：需要并发运行多个任务、需要常驻服务/跨进程共享缓存，或 Python 监控开销成为瓶颈且有实测证据。
