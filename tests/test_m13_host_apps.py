"""M13 Phase 3: Host application capability (dependencies, crawler, web API, mixed analytics)."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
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

SCHEMA = "keel.project.v1"
CRAWLER_EXAMPLE = EXAMPLES / "m13_crawler"
WEB_API_EXAMPLE = EXAMPLES / "m13_web_api"


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def write_manifest(root: Path, data: dict) -> Path:
    path = root / "keel.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def api():
    try:
        import keel.project as project
    except Exception as exc:  # pragma: no cover - red path
        raise AssertionError(f"keel.project API 未实现：{exc}") from exc
    return project


def _installed_distribution() -> tuple[str, str] | None:
    for name in ("pip", "setuptools", "wheel", "keel-rt", "numpy"):
        try:
            version = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        return name, version
    return None


# ---------------------------------------------------------------------------
# Local deterministic HTTP fixture for crawler / mixed API tests
# ---------------------------------------------------------------------------

class _FixtureState:
    def __init__(self):
        self.lock = threading.Lock()
        self.counts: dict[str, int] = {}
        self.requests: list[tuple[str, float]] = []

    def hit(self, path: str) -> int:
        with self.lock:
            self.counts[path] = self.counts.get(path, 0) + 1
            self.requests.append((path, time.monotonic()))
            return self.counts[path]


def _make_handler(state: _FixtureState):
    home_html = b"""<!doctype html>
<html><head><title>Keel Crawl Home</title>
<meta name="description" content="Local fixture home page"></head>
<body><h1>Hello crawler</h1>
<p>First paragraph with <a href="/page2">second page</a>.</p>
<script>var hidden = "ignore-me";</script>
<a href="https://example.invalid/outside">external</a>
</body></html>"""
    page2_html = b"""<!doctype html>
<html><head><title>Second Page</title></head>
<body><p>More content on page two.</p><a href="/">home</a></body></html>"""
    flaky_html = b"""<html><head><title>Recovered</title></head><body><p>after retry</p></body></html>"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # silence test output
            return

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            attempt = state.hit(path)
            if path == "/":
                self._send(200, "text/html; charset=utf-8", home_html)
            elif path == "/page2":
                self._send(200, "text/html; charset=utf-8", page2_html)
            elif path == "/flaky":
                if attempt <= 2:
                    self._send(503, "text/plain; charset=utf-8", b"try again")
                else:
                    self._send(200, "text/html; charset=utf-8", flaky_html)
            elif path == "/slow":
                time.sleep(0.5)
                self._send(200, "text/html; charset=utf-8", b"<html><title>Slow</title><body>slow</body></html>")
            else:
                self._send(404, "text/plain; charset=utf-8", b"not found")

        def _send(self, code: int, ctype: str, body: bytes):
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


class _FixtureServer:
    def __init__(self):
        self.state = _FixtureState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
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


class ProjectDependencyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-deps-")
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir()
        write_tree(self.root, {"host/main.py": 'print("deps-ok")\n'})

    def tearDown(self):
        self._tmp.cleanup()

    def _manifest(self, dependencies: str = "host/dependencies.txt") -> None:
        write_manifest(
            self.root,
            {
                "schema": SCHEMA,
                "host": {"entry": "host/main.py", "dependencies": dependencies},
            },
        )

    def test_stdlib_only_dependencies_and_installed_dependency_pass(self):
        proj = api()
        self._manifest()
        write_tree(self.root, {"host/dependencies.txt": "# stdlib only\n\n"})
        project = proj.discover_project(self.root)
        self.assertEqual(project.host_dependencies, (self.root / "host/dependencies.txt").resolve())
        report = proj.check_project_dependencies(project)
        self.assertEqual(report["missing"], [])
        built = proj.build_project(project, cc="/nonexistent-cc-should-not-run")
        self.assertEqual(built.kernels, [])

        picked = _installed_distribution()
        if picked is None:
            self.skipTest("no installed distribution available to test dependency success")
        name, version = picked
        write_tree(self.root, {"host/dependencies.txt": f"{name}>={version}\n"})
        report2 = proj.check_project_dependencies(proj.discover_project(self.root))
        self.assertEqual(report2["missing"], [])
        self.assertEqual(report2["version_mismatches"], [])
        self.assertIn(name.lower(), {d["name"].lower() for d in report2["declared"]})

    def test_missing_dependency_is_clear_at_build_and_run(self):
        proj = api()
        self._manifest()
        write_tree(self.root, {"host/dependencies.txt": "definitely-not-installed-keel-xyz>=1.0\n"})
        project = proj.discover_project(self.root)
        with self.assertRaises(proj.ProjectError) as ctx:
            proj.check_project_dependencies(project)
        err = ctx.exception
        self.assertEqual(err.code, "project.deps.missing")
        self.assertIn("definitely-not-installed-keel-xyz", str(err))
        self.assertIn("pip install", str(err))

        built = run_keel(["project", "build", str(self.root)], cwd=self.root, timeout=60)
        self.assertNotEqual(built.returncode, 0)
        self.assertIn("project.deps.missing", built.stderr)
        self.assertIn("definitely-not-installed-keel-xyz", built.stderr)
        self.assertNotIn("Traceback (most recent call last)", built.stderr)

        ran = run_keel(["project", "run", str(self.root)], cwd=self.root, timeout=60)
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("project.deps.missing", ran.stderr)
        self.assertNotIn("Traceback (most recent call last)", ran.stderr)

    def test_dependency_version_mismatch_and_unsafe_specs_rejected(self):
        proj = api()
        picked = _installed_distribution()
        if picked is None:
            self.skipTest("no installed distribution available")
        name, _version = picked
        self._manifest()
        write_tree(self.root, {"host/dependencies.txt": f"{name}<0.0\n"})
        with self.assertRaises(proj.ProjectError) as ctx:
            proj.check_project_dependencies(proj.discover_project(self.root))
        self.assertEqual(ctx.exception.code, "project.deps.version")

        bad_specs = [
            "git+https://example.com/pkg.git\n",
            "-e .\n",
            "../local-package\n",
            "http://example.com/pkg.whl\n",
            "not a valid requirement\n",
        ]
        for spec in bad_specs:
            with self.subTest(spec=spec.strip()):
                write_tree(self.root, {"host/dependencies.txt": spec})
                with self.assertRaises(proj.ProjectError) as bad_ctx:
                    proj.check_project_dependencies(proj.discover_project(self.root))
                self.assertEqual(bad_ctx.exception.code, "project.deps.unsupported")

    def test_dependencies_path_missing_or_invalid(self):
        proj = api()
        self._manifest()
        with self.assertRaises(proj.ProjectError) as ctx:
            proj.discover_project(self.root)
        self.assertEqual(ctx.exception.code, "project.manifest.path_missing")

        write_tree(self.root, {"host/dependencies.txt": ""})
        data = {"schema": SCHEMA, "host": {"entry": "host/main.py", "dependencies": 123}}
        write_manifest(self.root, data)
        with self.assertRaises(proj.ProjectError) as ctx2:
            proj.discover_project(self.root)
        self.assertEqual(ctx2.exception.code, "project.manifest.field")


class CrawlerExampleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-crawler-")
        self.tmp = Path(self._tmp.name)
        self.project = self.tmp / "crawler"
        shutil.copytree(CRAWLER_EXAMPLE, self.project)
        # Drop any generated build dirs if someone built the example in-tree.
        shutil.rmtree(self.project / ".keel", ignore_errors=True)
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
            "KEEL_AOT_DIR": str(self.tmp / "aot"),
            "KEEL_CC": "",
            "CC": "",
        }
        self.server = _FixtureServer()
        self.server.__enter__()

    def tearDown(self):
        self.server.__exit__(None, None, None)
        self._tmp.cleanup()

    def _run(self, *args: str, timeout: float = 120.0):
        return run_keel(["project", "run", str(self.project), *args], env_extra=self.env, cwd=self.project, timeout=timeout)

    def test_example_is_a_valid_project_with_declared_stdlib_dependencies(self):
        proj = api()
        project = proj.discover_project(CRAWLER_EXAMPLE)
        self.assertIsNotNone(project.host_entry)
        self.assertEqual(project.host_entry.name, "main.py")
        self.assertIsNotNone(project.host_dependencies)
        self.assertTrue(project.host_dependencies.is_file())
        built = proj.build_project(self.project)
        self.assertEqual(built.kernels, [])
        result_manifest = Path(built.manifest_path)
        self.assertTrue(result_manifest.is_file())
        self.assertEqual(result_manifest.name, "project_build.json")

    def test_crawl_success_extracts_content_and_persists_json(self):
        url = self.server.base_url + "/"
        proc = self._run(
            "--network", "allow", "--workspace", "rw", "--",
            "--url", url, "--out", "out/result.json", "--timeout", "3", "--retries", "1",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = self.project / "out" / "result.json"
        self.assertTrue(out.is_file(), proc.stdout + proc.stderr)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], "keel.m13.crawler.v1")
        self.assertEqual(payload["errors"], [])
        self.assertEqual(len(payload["pages"]), 1)
        page = payload["pages"][0]
        self.assertEqual(page["url"], url)
        self.assertEqual(page["status"], 200)
        self.assertEqual(page["title"], "Keel Crawl Home")
        self.assertEqual(page["description"], "Local fixture home page")
        self.assertIn("Hello crawler", page["text"])
        self.assertIn("Second page" if "Second page" in page["text"] else "second page", page["text"])
        self.assertNotIn("ignore-me", page["text"])
        self.assertIn(self.server.base_url + "/page2", page["links"])
        self.assertEqual(page["attempts"], 1)

    def test_follow_links_dedupes_and_rate_limits(self):
        url = self.server.base_url + "/"
        proc = self._run(
            "--network", "allow", "--workspace", "rw", "--",
            "--url", url, "--follow", "--max-pages", "2", "--delay", "0.02",
            "--out", "out/follow.json",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads((self.project / "out" / "follow.json").read_text(encoding="utf-8"))
        urls = [p["url"] for p in payload["pages"]]
        self.assertEqual(len(urls), 2)
        self.assertIn(self.server.base_url + "/page2", urls)
        self.assertEqual(len(urls), len(set(urls)))
        # External link should never be fetched when follow stays on same host.
        self.assertFalse(any("example.invalid" in u for u in urls))

    def test_retry_recovers_from_transient_503(self):
        url = self.server.base_url + "/flaky"
        proc = self._run(
            "--network", "allow", "--workspace", "rw", "--",
            "--url", url, "--retries", "2", "--timeout", "2", "--out", "out/flaky.json",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads((self.project / "out" / "flaky.json").read_text(encoding="utf-8"))
        page = payload["pages"][0]
        self.assertEqual(page["title"], "Recovered")
        self.assertEqual(page["attempts"], 3)

    def test_timeout_and_404_are_reported_and_exit_nonzero(self):
        proc = self._run(
            "--network", "allow", "--workspace", "rw", "--",
            "--url", self.server.base_url + "/missing",
            "--url", self.server.base_url + "/slow",
            "--timeout", "0.15", "--retries", "0", "--out", "out/errors.json",
        )
        self.assertNotEqual(proc.returncode, 0)
        out = self.project / "out" / "errors.json"
        self.assertTrue(out.is_file(), proc.stdout + proc.stderr)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["pages"], [])
        self.assertEqual(len(payload["errors"]), 2)
        errors = {e["url"]: e for e in payload["errors"]}
        self.assertEqual(errors[self.server.base_url + "/missing"]["code"], "http_error")
        self.assertIn("timeout", errors[self.server.base_url + "/slow"]["code"])

    def test_rate_limiter_is_deterministic_with_fake_clock(self):
        module = _load_crawler_module(self.project)
        clock = [0.0]
        sleeps: list[float] = []

        def fake_clock():
            return clock[0]

        def fake_sleep(seconds: float):
            sleeps.append(seconds)
            clock[0] += seconds

        limiter = module.RateLimiter(0.5, clock=fake_clock, sleep=fake_sleep)
        limiter.wait()
        limiter.wait()
        limiter.wait()
        self.assertEqual(sleeps, [0.5, 0.5])

    def test_permissions_deny_network_and_deny_workspace_write(self):
        before = len(self.server.state.requests)
        denied = self._run(
            "--workspace", "rw", "--",
            "--url", self.server.base_url + "/", "--out", "out/denied.json", "--retries", "0", "--timeout", "1",
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(len(self.server.state.requests), before, "denied network must not reach fixture")
        out = self.project / "out" / "denied.json"
        if out.is_file():
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(payload["errors"])

        # Network allowed but workspace read-only: fetch works, persistence must fail clearly.
        ro = self._run(
            "--network", "allow", "--",
            "--url", self.server.base_url + "/", "--out", "out/ro.json", "--retries", "0", "--timeout", "2",
        )
        self.assertNotEqual(ro.returncode, 0)
        self.assertFalse((self.project / "out" / "ro.json").exists())
        self.assertRegex(ro.stdout + ro.stderr, r"(?i)(permission|denied|error|无法写入|输出)")

    def test_missing_dependency_blocks_crawler_build(self):
        write_tree(self.project, {"host/dependencies.txt": "definitely-not-installed-keel-xyz\n"})
        proc = run_keel(["project", "build", str(self.project)], env_extra=self.env, cwd=self.project, timeout=60)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("project.deps.missing", proc.stderr)


class WebApiExampleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-webapi-")
        self.tmp = Path(self._tmp.name)
        self.project = self.tmp / "webapi"
        shutil.copytree(WEB_API_EXAMPLE, self.project)
        shutil.rmtree(self.project / ".keel", ignore_errors=True)
        self.env = {
            **os.environ,
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
            "KEEL_AOT_DIR": str(self.tmp / "aot"),
            "KEEL_CC": "",
            "CC": "",
        }
        self.procs: list[subprocess.Popen] = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
        self._tmp.cleanup()

    def _start_server(self, project: Path | None = None):
        project = project or self.project
        port_file = self.tmp / f"port-{len(self.procs)}.json"
        proc = subprocess.Popen(
            [sys.executable, str(project / "host" / "main.py"), "--port", "0", "--port-file", str(port_file)],
            cwd=str(project),
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.procs.append(proc)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                self.fail(f"server exited early rc={proc.returncode}: stdout={out!r} stderr={err!r}")
            if port_file.is_file():
                try:
                    info = json.loads(port_file.read_text(encoding="utf-8"))
                    return proc, f"http://{info['host']}:{info['port']}"
                except (OSError, ValueError, KeyError):
                    pass
            time.sleep(0.05)
        self.fail("server did not publish port file in time")

    def _request(self, base_url: str, method: str, path: str, payload=None, raw_body: bytes | None = None):
        data = None
        headers = {"Accept": "application/json"}
        if raw_body is not None:
            data = raw_body
            headers["Content-Type"] = "application/json"
        elif payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(base_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                body = response.read().decode("utf-8")
                return response.status, dict(response.headers), json.loads(body)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8")
            return exc.code, dict(exc.headers), json.loads(body)

    def test_project_builds_and_tests_without_core1(self):
        proj = api()
        project = proj.discover_project(WEB_API_EXAMPLE)
        self.assertIsNotNone(project.host_entry)
        self.assertEqual(project.kernels, [])
        built = proj.build_project(self.project, cc="/nonexistent-cc-should-not-run")
        self.assertEqual(built.kernels, [])
        tested = run_keel(["project", "test", str(self.project)], cwd=self.project, timeout=120)
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)

    def test_lifecycle_and_http_contract(self):
        proc, base = self._start_server()

        status, headers, body = self._request(base, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok", "service": "m13-web-api"})
        self.assertEqual(headers.get("Content-Type", "").split(";")[0], "application/json")

        # Multiple sequential requests to same running server.
        for _ in range(5):
            self.assertEqual(self._request(base, "GET", "/health")[0], 200)

        status, _, body = self._request(base, "GET", "/items")
        self.assertEqual((status, body), (200, {"items": [], "count": 0}))

        status, headers, created1 = self._request(base, "POST", "/items", {"name": "alpha", "value": 2.5})
        self.assertEqual(status, 201)
        self.assertEqual(created1["item"]["id"], 1)
        self.assertEqual(created1["item"]["name"], "alpha")
        self.assertEqual(created1["item"]["value"], 2.5)
        self.assertEqual(headers.get("Location"), "/items/1")

        status, _, created2 = self._request(base, "POST", "/items", {"name": "beta", "value": 3})
        self.assertEqual(status, 201)
        self.assertEqual(created2["item"]["id"], 2)

        status, _, listed = self._request(base, "GET", "/items")
        self.assertEqual(status, 200)
        self.assertEqual(listed["count"], 2)
        self.assertEqual([i["name"] for i in listed["items"]], ["alpha", "beta"])

        status, _, one = self._request(base, "GET", "/items/1")
        self.assertEqual((status, one["item"]["name"]), (200, "alpha"))
        status, _, limited = self._request(base, "GET", "/items?limit=1")
        self.assertEqual((status, limited["count"], limited["items"][0]["id"]), (200, 1, 1))

        # Validation and error responses.
        status, _, body = self._request(base, "POST", "/items", raw_body=b"{bad json")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_json")

        cases = [
            ({"name": "", "value": 1}, "validation_error", "name"),
            ({"name": "x", "value": True}, "validation_error", "value"),
            ({"name": "x", "value": "nan"}, "validation_error", "value"),
            ({"name": "x"}, "validation_error", "value"),
            ({"name": "x", "value": 1, "extra": 2}, "validation_error", "extra"),
            ([1, 2], "validation_error", "body"),
        ]
        for payload, code, field in cases:
            with self.subTest(payload=payload):
                status, _, body = self._request(base, "POST", "/items", payload)
                self.assertEqual(status, 400)
                self.assertEqual(body["error"]["code"], code)
                self.assertEqual(body["error"].get("details", {}).get("field"), field)

        status, _, body = self._request(base, "GET", "/items/999")
        self.assertEqual((status, body["error"]["code"]), (404, "not_found"))
        status, _, body = self._request(base, "GET", "/nope")
        self.assertEqual((status, body["error"]["code"]), (404, "not_found"))
        status, headers, body = self._request(base, "DELETE", "/items/1")
        self.assertEqual((status, body["error"]["code"]), (405, "method_not_allowed"))
        self.assertIn("GET", headers.get("Allow", ""))
        status, _, body = self._request(base, "GET", "/items?limit=abc")
        self.assertEqual((status, body["error"]["code"]), (400, "invalid_parameter"))
        status, _, body = self._request(base, "GET", "/items?limit=0")
        self.assertEqual((status, body["error"]["code"]), (400, "invalid_parameter"))
        status, _, body = self._request(base, "POST", "/items", raw_body=b"x" * (1024 * 1024 + 1))
        self.assertEqual((status, body["error"]["code"]), (413, "payload_too_large"))

        # Graceful SIGTERM shutdown is observable by external supervisor.
        proc.terminate()
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertNotIn("Traceback", err)
        events = [json.loads(line) for line in out.splitlines() if line.strip().startswith("{")]
        self.assertTrue(any(e.get("event") == "listening" for e in events), out)
        self.assertTrue(any(e.get("event") == "stopped" for e in events), out)
        with self.assertRaises((urllib.error.URLError, ConnectionError, TimeoutError)):
            urllib.request.urlopen(base + "/health", timeout=1)

    def test_port_conflict_reports_clear_error_without_traceback(self):
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        try:
            proc = subprocess.run(
                [sys.executable, str(self.project / "host" / "main.py"), "--port", str(port)],
                cwd=str(self.project),
                env=self.env,
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            holder.close()
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("webapi.bind_failed", proc.stderr)
        self.assertIn("已被占用" if "已被占用" in proc.stderr else "bind", proc.stderr)
        self.assertNotIn("Traceback (most recent call last)", proc.stderr)

    def test_abrupt_crash_is_detectable_by_external_supervisor(self):
        proc, base = self._start_server()
        self.assertEqual(self._request(base, "GET", "/health")[0], 200)
        proc.kill()
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.poll())
        self.assertNotEqual(proc.returncode, 0)
        with self.assertRaises((urllib.error.URLError, ConnectionError, TimeoutError)):
            urllib.request.urlopen(base + "/health", timeout=1)


def _load_crawler_module(project: Path):
    path = project / "host" / "crawler.py"
    if not path.is_file():
        raise AssertionError(f"crawler example module missing: {path}")
    spec = importlib.util.spec_from_file_location("keel_m13_crawler_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    unittest.main()
