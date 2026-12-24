# runtime/

Go 执行守护进程 `keeld` 的占位目录。**D011：M1 已完成全部验收，但实现落在 `python/src/keel/` 的纯标准库 runner；Go daemon 延后到 M2 根据并发/IPC/性能需求评估抽离。**

当前（M1）运行时实现在 `python/src/keel/`：
- `sandbox.py`、`policy.py`、`runner.py`、`_bootstrap.py`、`record.py`、`report.py`、`cli.py`

若 M2 决定抽离 Go daemon，计划结构（接口保持 CLI / JSON / JSONL 语言无关）：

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
