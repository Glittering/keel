# M13 AI 项目错误修复闭环模板

原则：不修改已有测试/期望或降低门槛，不牺牲正确性；先回退到正确 Host 基线，再按类别修复，修复后重跑完整流程。

- **类型错误**：查看 `keel core check` / `keel project build` 的类型诊断；修正 Core-1 参数/返回/record 字段或 Host 调用边界；重新 `keel core check` + `keel project test`。
- **结果错误**：先停用/回退 Core-1 内核，保留正确 Host；补差分测试并缩小输入定位边界/溢出/索引问题；修复后 `keel project test` 全通过且与 Host 结果逐项一致，再复测性能。
- **ABI 不匹配**：对照 `docs/ABI_M13.md` 检查导出函数、参数/返回类型、record 布局与 Host 绑定；重建 `keel project build`，不得手改生成产物绕过校验。
- **编译失败**：读取 `keel project build` 的错误码与日志，修正 Core-1 语法/语义或编译器问题；无法修复则保留 Host 并在报告中记录未优化原因，不伪造已优化。

每次修复后依次执行：

```sh
keel core check <kernel.core>   # 涉及 Core-1 时
keel project build DIR
keel project test DIR
keel project run DIR -- <args>  # 结果与性能复核
```
