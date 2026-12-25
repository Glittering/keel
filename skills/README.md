# skills/

编码 Agent（Claude Code / Trae 等）使用的 Keel 入口说明书。

- [`keel/SKILL.md`](keel/SKILL.md)：教编码 Agent 怎么用 Keel —— `keel run` 读报告、
  `keel agent --mode advisory|pr|auto`、写 `keel.m4.proposal.v1` 提案（完整文件内容 +
  可选 evaluation）、白名单变换范围、测试/策略红线、产物与退出码、何时找人。

Skill 是入口说明书，不是产品本体；运行时（安全执行、特化、守卫、回退、证据、Agent
权限门）完全不依赖它，也不依赖网络或 LLM 在热路径上。
