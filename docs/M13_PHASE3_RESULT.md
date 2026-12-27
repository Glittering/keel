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

## P3.2 纯 Host Web API 示例与生命周期验收（已完成）

- **红测**：`tests/test_m13_host_apps.py::WebApiExampleTests` 4 项在示例未创建时全部报错（`/tmp/m13_p32_red.log`：`examples/m13_web_api` 不存在），提交 `f62629d`。
- **示例** `examples/m13_web_api/`（纯 Host、只用标准库、不依赖 Core-1，未修改 Core-1 语法）：
  - `keel.json` 声明 `host.entry=host/main.py`、`host.dependencies=host/dependencies.txt`（注释说明仅标准库）；`build_project` 确认 `kernels=[]` 且不调用 C 编译器；
  - `host/api.py`：`ThreadingHTTPServer` + JSON API：
    - `GET /health` → `{"status":"ok","service":"m13-web-api"}`；
    - `GET /items[?limit=N]` → `{"items":[...],"count":N}`，`limit` 必须为 1..100 整数否则 400 `invalid_parameter`；
    - `GET /items/<id>` → `{"item":...}`，不存在 404 `not_found`；
    - `POST /items` → 校验 JSON 对象/`name` 非空字符串/`value` 有限数字（拒绝 bool）/未知字段，成功 201 + `Location`，错误 400 `invalid_json` 或 `validation_error`（带 `details.field`）；请求体 >1MiB 返回 413 `payload_too_large` 并关闭连接；
    - 未知路由 404 `not_found`；PUT/PATCH/DELETE 405 `method_not_allowed` + `Allow: GET, POST`；未捕获异常统一 500 `internal_error` 不泄露 traceback；
  - `host/main.py`：`--host`（默认 `127.0.0.1`）、`--port`（0 表示临时端口）、`--port-file`（原子写入实际 host/port JSON）；启动成功输出 `{"event":"listening",...}`，正常停止输出 `{"event":"stopped",...}`；SIGTERM/SIGINT 置停止事件并以 `handle_request()` 超时轮询优雅退出（退出码 0）；监听失败（如端口占用）输出 `webapi.bind_failed: ...` 到 stderr、退出码 2、无 traceback；启动时用 `pthread_sigmask(SIG_UNBLOCK,{SIGTERM,SIGINT})`，避免被上层信号掩码屏蔽导致无法优雅停止；
  - 示例自带 `tests/test_api.py`（3 项单元测试：校验函数、store ID/limit/get）。
- **测试**：`tests/test_m13_host_apps.py::WebApiExampleTests` **4 tests OK**（`/tmp/m13_p32_all.log`），覆盖：
  - `keel project test` 成功（示例 3 tests OK），项目无内核；`build_project` 不调用编译器；
  - 外部 subprocess 启动服务（`--port 0 --port-file`）→ 外部 HTTP 客户端连续多次请求 `/health`、GET/POST/JSON/路由/参数校验/错误响应（invalid_json、6 种 validation_error、404、405+Allow、limit 参数、413）全部符合预期 → `SIGTERM` 后退出码 0、stdout 含 listening/stopped 生命周期事件、端口不再监听；
  - 端口被占用时启动退出码 2，stderr 含 `webapi.bind_failed` 且无 traceback；
  - `kill()` 模拟异常崩溃后外部 supervisor 可观察到非零退出码且客户端连接失败。
- **整体回归**：`tests.test_m13_host_apps` **16 tests OK**（6.312s，`/tmp/m13_p32_host_all.log`）。
- **限制/事实**：当前仅测试外部 subprocess 管理生命周期（Phase 4 Service Runtime 尚未实现）；示例为内存存储、单进程回环监听，不含 TLS/鉴权/持久化；本机代理执行环境默认屏蔽了 SIGTERM 等信号（实测子进程继承信号掩码），因此服务入口显式取消对 SIGTERM/SIGINT 的屏蔽以确保测试与真实 supervisor 行为一致。
