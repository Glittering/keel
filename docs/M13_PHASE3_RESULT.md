# M13 Phase 3 验收记录

本文件记录 Phase 3（Host 应用开发能力）各小任务的真实测试与验收结果。当前完成 P3.1。

## P3.1 Host 依赖/权限与爬虫示例（已完成）

- **红测**：`tests/test_m13_host_apps.py`（依赖 + 爬虫共 12 项）先在未实现时运行，11 errors + 1 failure（`/tmp/m13_p31_red.log`：`host 含未知字段 ['dependencies']`、爬虫示例缺失），提交 `1222d35`。
- **依赖声明/检查**：
  - 清单新增 `host.dependencies`（项目内相对路径、必须存在）；
  - 新增 `keel.project.dependencies`：`parse_requirements_file`、`inspect_project_dependencies`、`check_project_dependencies`；`ProjectDependencyError` 新增 `project.deps.missing` / `project.deps.version` / `project.deps.unsupported`；
  - `build_project` 在编译任何内核前检查依赖，`keel project build/run/test` 统一生效；只检查当前 Python 环境，**不会联网或自动安装**；错误消息包含缺失包名、手动 `pip install` 改法，不输出 traceback；
  - 安全白名单：只允许 `包名[extras]` + 简单版本比较符（`==/!=/>=/<=/</>`）；禁止 `git+`、URL、本地路径、`-e`、`-r` 及 pip 选项。
- **爬虫示例** `examples/m13_crawler/`（纯 Host、只用标准库，未修改 Core-1 语法）：
  - `keel.json` 声明 `host.entry=host/main.py` 与 `host.dependencies=host/dependencies.txt`（注释说明仅标准库）；
  - `host/crawler.py`：`fetch`（超时、5xx/429 与网络错误有限重试、退避）、`extract`（title/description/可见文本/绝对化链接，跳过 script/style/noscript/template）、`RateLimiter`（可注入 clock/sleep 确定性测试）、`crawl`（BFS 同站跟随、去重、`max_pages`、逐页 attempts/错误记录）、`write_json`（创建父目录 + 临时文件原子替换）；
  - `host/main.py`：`--url`（可重复）、`--out`、`--timeout`、`--retries`、`--backoff`、`--delay`、`--follow`、`--max-pages`；有抓取错误时仍写 JSON 并返回 1；写入失败返回 2 并提示需要 `--workspace rw`；
  - 示例自带 `tests/test_crawler.py`（2 项单元测试）。
- **测试**：`tests/test_m13_host_apps.py` **12 tests OK**（5.817s，`/tmp/m13_p31_all.log`），覆盖：
  - 依赖：标准库空声明/已安装依赖通过、缺失依赖在 API/`keel project build`/`keel project run` 清晰报错、版本不满足、5 种不安全声明拒绝、依赖文件缺失/类型非法；
  - 爬虫：本地确定性 HTTP fixture（`ThreadingHTTPServer` 临时端口）真实抓取成功与内容提取、JSON 持久化、同站链接跟随/去重/外部链接不抓、503 两次后重试成功（attempts=3）、404 与超时错误报告并以非零退出、伪时钟 RateLimiter 精确断言、网络拒绝时 fixture 未收到请求、`--network allow` 但 workspace 只读时写入失败明确报错、缺失依赖阻断爬虫构建；
  - 示例项目自身 `keel project test examples/m13_crawler`：**2 tests OK**（`test_crawler.py`）。
- **回归**：`tests.test_m13_project` **23 tests OK**（6.339s，`/tmp/m13_p31_proj_reg.log`）。
- **限制/事实**：依赖检查仅验证已装包存在与简单数字版本比较（非完整 PEP 440）；示例不包含真实公网 smoke（按计划人工/可选）；爬虫请求不含 robots.txt/JS 渲染等高级能力，保持最小完整示例范围。
