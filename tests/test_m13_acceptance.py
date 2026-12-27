"""M13-P6.2 acceptance: three real final tasks, release contract, and package hygiene.

Red tests written before the P6.2 implementation/release bump:
- crawler final task runs as a real subprocess against a real local HTTP server
  and persists verified crawl results;
- long-running Web API is managed by Service Runtime, serves a real external
  HTTP client over time, keeps one stable process, and stops gracefully;
- mixed Host+Core-1 Web app starts as a managed service on an auto-allocated
  port, serves real HTTP /analyze with Core-1 and Python results matching a
  reference computation, and stops cleanly;
- release metadata/docs agree on v0.20.0 and describe M13 implementation and
  honest limits; CI keeps the six-matrix targets; stale distribution names
  are not presented as install targets.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.helpers import EXAMPLES, REPO, run_keel

CRAWLER_EXAMPLE = EXAMPLES / "m13_crawler"
WEB_API_EXAMPLE = EXAMPLES / "m13_web_api"
MIXED_ANALYTICS_EXAMPLE = EXAMPLES / "m13_mixed_analytics"
EXPECTED_VERSION = "0.20.0"


def _isolated_env(tmp: Path) -> dict[str, str]:
    return {
        "KEEL_HOME": str(tmp / "home"),
        "KEEL_CACHE_DIR": str(tmp / "cache"),
        "KEEL_AOT_DIR": str(tmp / "aot"),
        "KEEL_CC": "",
        "CC": "",
    }


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _urlopen(base: str, method: str, path: str, payload=None, timeout: float = 5.0):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class _CrawlState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.paths: list[str] = []

    def hit(self, path: str) -> None:
        with self.lock:
            self.paths.append(path)


class _CrawlFixture:
    def __init__(self) -> None:
        self.state = _CrawlState()
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                state.hit(path)
                pages = {
                    "/": (b"<html><head><title>Accept Home</title></head><body><p>root</p><a href='/page2'>next</a></body></html>", "text/html; charset=utf-8"),
                    "/page2": (b"<html><head><title>Accept Page 2</title></head><body><p>two</p><a href='/page3'>next</a></body></html>", "text/html; charset=utf-8"),
                    "/page3": (b"<html><head><title>Accept Page 3</title></head><body><p>three</p></body></html>", "text/html; charset=utf-8"),
                }
                if path in pages:
                    body, ctype = pages[path]
                    self.send_response(200)
                else:
                    body, ctype = b"missing", "text/plain; charset=utf-8"
                    self.send_response(404)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _ServiceCase(unittest.TestCase):
    def _stop_service(self, project: Path, name: str, env: dict[str, str]) -> dict:
        proc = run_keel(
            ["service", "stop", str(project), "--name", name, "--json"],
            env_extra=env,
            cwd=project,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        return json.loads(proc.stdout)


class FinalTaskAcceptanceTests(_ServiceCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-accept-")
        self.tmp = Path(self._tmp.name)
        self.env = _isolated_env(self.tmp)
        self._managed: list[tuple[Path, str]] = []
        self._pids: list[int] = []

    def tearDown(self):
        for project, name in reversed(self._managed):
            proc = run_keel(
                ["service", "stop", str(project), "--name", name, "--json"],
                env_extra=self.env,
                cwd=project,
                timeout=20,
            )
            if proc.returncode != 0 and not proc.stderr.strip():
                self.fail(f"最佳努力停止服务失败：{project} {name}: {proc.stdout} {proc.stderr}")
        for pid in self._pids:
            if _pid_alive(pid):
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
        self._tmp.cleanup()

    def _copy_example(self, source: Path, name: str) -> Path:
        dest = self.tmp / name
        shutil.copytree(source, dest)
        shutil.rmtree(dest / ".keel", ignore_errors=True)
        return dest

    def test_final_task_crawler_real_process_and_external_http_result(self):
        project = self._copy_example(CRAWLER_EXAMPLE, "crawler")
        with _CrawlFixture() as fixture:
            proc = run_keel(
                [
                    "project", "run", str(project),
                    "--network", "allow", "--network-target", "127.0.0.1",
                    "--workspace", "rw", "--",
                    "--url", fixture.base_url + "/", "--follow", "--max-pages", "3",
                    "--timeout", "3", "--retries", "1", "--out", "out/acceptance.json",
                ],
                env_extra=self.env,
                cwd=project,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertGreaterEqual(len(fixture.state.paths), 3, fixture.state.paths)
            self.assertEqual(set(fixture.state.paths), {"/", "/page2", "/page3"})

        out = project / "out" / "acceptance.json"
        self.assertTrue(out.is_file(), proc.stdout + proc.stderr)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], "keel.m13.crawler.v1")
        self.assertEqual(payload["errors"], [])
        self.assertEqual(len(payload["pages"]), 3)
        titles = {p["title"] for p in payload["pages"]}
        self.assertEqual(titles, {"Accept Home", "Accept Page 2", "Accept Page 3"})
        self.assertEqual(len({p["url"] for p in payload["pages"]}), 3)
        self.assertIn('"pages": 3', proc.stdout)

    def test_final_task_long_running_web_api_real_http_stability_and_graceful_stop(self):
        project = self._copy_example(WEB_API_EXAMPLE, "webapi")
        name = "accept-web"
        proc = run_keel(
            [
                "service", "start", str(project), "--name", name,
                "--port", "0", "--network", "allow", "--network-target", "127.0.0.1",
                "--health-url", "http://127.0.0.1:{port}/health",
                "--restart-policy", "never", "--json",
            ],
            env_extra=self.env,
            cwd=project,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        start = json.loads(proc.stdout)
        self._managed.append((project, name))
        self.assertEqual(start["status"], "running")
        port = int(start["port"])
        pid = int(start["pid"])
        self._pids.append(pid)
        base = f"http://127.0.0.1:{port}"

        self.assertEqual(_urlopen(base, "GET", "/health")[0], 200)
        for index in range(3):
            code, body = _urlopen(base, "POST", "/items", {"name": f"item-{index}", "value": index + 0.5})
            self.assertEqual(code, 201, body)
        code, listed = _urlopen(base, "GET", "/items")
        self.assertEqual((code, listed["count"]), (200, 3))

        # Keep the service running across real wall time with repeated external requests.
        started = time.monotonic()
        checks = 0
        while time.monotonic() - started < 1.2:
            code, health = _urlopen(base, "GET", "/health")
            self.assertEqual((code, health.get("status")), (200, "ok"))
            checks += 1
            time.sleep(0.15)
        self.assertGreaterEqual(checks, 3)
        self.assertGreaterEqual(time.monotonic() - started, 1.2)
        self.assertTrue(_pid_alive(pid), "长驻 Web API 进程应持续存活")
        code, listed_after = _urlopen(base, "GET", "/items")
        self.assertEqual((code, listed_after["count"]), (200, 3))

        status = run_keel(
            ["service", "status", str(project), "--name", name, "--json"],
            env_extra=self.env,
            cwd=project,
            timeout=15,
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        state = json.loads(status.stdout)
        self.assertEqual((state["status"], int(state["pid"])), ("running", pid))

        stopped = self._stop_service(project, name, self.env)
        self.assertEqual(stopped["status"], "stopped")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.05)
        self.assertFalse(_pid_alive(pid), f"服务停止后进程 {pid} 仍存活")
        with self.assertRaises((urllib.error.URLError, ConnectionError, TimeoutError)):
            urllib.request.urlopen(base + "/health", timeout=1)

    @unittest.skipIf(
        shutil.which("clang") is None and shutil.which("cc") is None and shutil.which("gcc") is None,
        "no C compiler for mixed Core-1 service",
    )
    def test_final_task_mixed_web_app_service_auto_port_and_real_http(self):
        project = self._copy_example(MIXED_ANALYTICS_EXAMPLE, "mixed")
        build = run_keel(
            ["project", "build", str(project)],
            env_extra=self.env,
            cwd=project,
            timeout=120,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertTrue((project / ".keel" / "project-build" / "summarize" / "manifest.json").is_file())

        name = "accept-mixed"
        proc = run_keel(
            [
                "service", "start", str(project), "--name", name,
                "--port", "0", "--network", "allow", "--network-target", "127.0.0.1",
                "--health-url", "http://127.0.0.1:{port}/health",
                "--restart-policy", "never", "--json",
            ],
            env_extra=self.env,
            cwd=project,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        start = json.loads(proc.stdout)
        self._managed.append((project, name))
        self.assertEqual(start["status"], "running")
        port = int(start["port"])
        pid = int(start["pid"])
        self._pids.append(pid)
        base = f"http://127.0.0.1:{port}"

        code, health = _urlopen(base, "GET", "/health")
        self.assertEqual(code, 200)
        self.assertEqual((health.get("service"), health.get("kernel")), ("m13-mixed-analytics", "summarize"))

        values = [round(math.sin(i * 0.03) * 10.0 + (i % 7) * 0.5, 6) for i in range(900)]
        total = sum(values)
        mean = total / len(values)
        expected = {
            "count": len(values),
            "total": total,
            "mean": mean,
            "variance": sum(x * x for x in values) / len(values) - mean * mean,
            "third_moment": sum(x * x * x for x in values) / len(values),
            "min": min(values),
            "max": max(values),
        }
        for _ in range(3):
            code, result = _urlopen(base, "POST", "/analyze", {"values": values})
            self.assertEqual(code, 200, result)
            self.assertEqual(result["engine"], "core1")
            self.assertEqual(result["schema"], "keel.m13.mixed_analytics.v1")
            for key, exp in expected.items():
                self.assertAlmostEqual(result[key], exp, places=9, msg=key)

        code, py_result = _urlopen(base, "POST", "/analyze", {"values": values, "engine": "python"})
        self.assertEqual(code, 200, py_result)
        self.assertEqual(py_result["engine"], "python")
        for key, exp in expected.items():
            self.assertAlmostEqual(py_result[key], exp, places=9, msg=key)

        code, bad = _urlopen(base, "POST", "/analyze", {"values": [1, False]})
        self.assertEqual((code, bad["error"]["code"]), (400, "validation_error"))

        stopped = self._stop_service(project, name, self.env)
        self.assertEqual(stopped["status"], "stopped")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.05)
        self.assertFalse(_pid_alive(pid), f"混合服务停止后进程 {pid} 仍存活")


class ReleaseContractTests(unittest.TestCase):
    def test_version_0200_consistent_and_m13_docs_cover_delivery_and_limits(self):
        import tomllib

        import keel
        from keel import cli

        pyproject = tomllib.loads((REPO / "python" / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["name"], "keel-rt")
        self.assertEqual(pyproject["project"]["version"], EXPECTED_VERSION)
        self.assertEqual(keel.__version__, EXPECTED_VERSION)
        self.assertIn(EXPECTED_VERSION, cli.STAGE)
        proc = run_keel(["--version"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"keel {EXPECTED_VERSION}", proc.stdout + proc.stderr)

        readme = (REPO / "README.md").read_text(encoding="utf-8")
        for needle in (
            EXPECTED_VERSION,
            "M13",
            "docs/AI_PROJECT_WORKFLOW.md",
            "keel project build",
            "keel project test",
            "keel project run",
            "keel service start",
            "docs/RELEASE_v0.20.0.md",
            "支持矩阵",
            "已知限制",
            "真实 AI",
            "bench/m13_ai/",
        ):
            self.assertIn(needle, readme, needle)

        release = REPO / "docs" / "RELEASE_v0.20.0.md"
        self.assertTrue(release.is_file(), "docs/RELEASE_v0.20.0.md missing")
        release_text = release.read_text(encoding="utf-8")
        for needle in (
            EXPECTED_VERSION,
            "keel-rt",
            "M13",
            "twine check",
            "keel project build",
            "keel service start",
            "全量回归",
            "真实 AI",
        ):
            self.assertIn(needle, release_text, needle)

        phase6 = (REPO / "docs" / "M13_PHASE6_RESULT.md").read_text(encoding="utf-8")
        for needle in ("P6.2", "爬虫", "Web API", "混合", "0.20.0"):
            self.assertIn(needle, phase6, needle)

        plan = (REPO / "docs" / "PLAN_M13_HOST_CORE.md").read_text(encoding="utf-8")
        self.assertIn("M13-P6.2 三大真实任务总验收与发布收尾（已完成）", plan)
        self.assertIn("- [x] Phase 6", plan)

    def test_package_name_hygiene_and_ci_six_matrix_targets(self):
        import tomllib

        pyproject = tomllib.loads((REPO / "python" / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["name"], "keel-rt")
        self.assertEqual(pyproject["project"]["scripts"], {"keel": "keel.cli:main"})
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        self.assertIn("pip install keel-rt", readme)
        self.assertIn("旧发行名 `keel-runtime-py` 只发布到 0.4.0", readme)
        self.assertNotIn("pip install keel-runtime-py", readme)
        self.assertNotIn("pip install keel-py", readme)
        self.assertNotIn("pip install keel-runtime ", readme)

        ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        for needle in ("macos-latest", "ubuntu-latest", '"3.12"', '"3.13"', '"3.14"', "unittest discover -s tests"):
            self.assertIn(needle, ci)
        self.assertIn("python -m pip install -e \"python[optimize]\"", ci)


if __name__ == "__main__":
    unittest.main()
