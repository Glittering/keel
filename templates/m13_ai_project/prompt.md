# M13 AI 项目工作流提示词模板

你正在用 Keel 构建一个项目。严格按以下顺序推进，不为了使用 Core-1 强行重构全部逻辑，不牺牲正确性：

1. 先理解需求与验收标准，用 Python Host 实现完整可运行应用（必要时复制 `templates/m13_host_app`）。
2. 写 `tests/` 并用 `keel project test DIR` 确认全部通过；在默认最小权限下运行 `keel project run DIR`。
3. 用 `keel run ... --verbose` / `keel project build DIR` 做 profiling，记录真实热点与回退原因。
4. 仅对证据表明适合的纯计算热点写 Core-1 候选，并运行 `keel core check <file>`；I/O/HTTP/字符串/数据库留在 Host。
5. 运行 `keel project build DIR`、`keel project test DIR`、结果一致性与性能对比（小/大数据、重复次数、命令、环境）。
6. 只有测试全通过、结果一致且性能有真实收益才保留优化，否则回退并如实报告；长驻服务使用 `keel service start`。

禁止：修改旧测试/期望来变绿、伪造基准、跳过完整测试、把未验证能力写成已完成。错误处理见 `templates/m13_ai_project/error_recovery.md`。
