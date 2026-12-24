# runtime/

Go 执行守护进程 `keeld` 的占位目录，M1 开始实现。

计划结构：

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

协议：JSON over Unix socket / stdio，语言无关。

注意：M1 可能先用纯 Python runner 验证沙箱与采集，再把 daemon 抽到 Go；是否提前拆分是 PLAN.md 里的开放问题。
