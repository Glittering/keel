# M13 Host 项目模板

先写完整 Host：复制本目录后先运行：

```sh
keel project build .
keel project test .
keel project run . -- --count 5
```

流程约束：测试全部通过后再做 profiling 找热点；只有真实纯计算热点才写 Core-1，并用 `keel core check` 校验接口/类型。优化后结果必须与 Host 参考持平（结果必须持平）且完整测试通过，再根据真实性能数据决定保留或回退。不要为了使用 Core-1 重写全部逻辑。遇到类型错误、结果错误、ABI 不匹配或编译失败，按 `docs/AI_PROJECT_WORKFLOW.md` 的错误修复闭环处理，不修改已有测试期望。
