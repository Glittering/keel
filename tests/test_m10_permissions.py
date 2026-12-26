"""M10-S1 tests: explicit permission profiles and long-running mode for real Python projects."""

from __future__ import annotations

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
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from keel.policy import Policy
from keel.sandbox import build_sandbox, macos_profile
from tests.helpers import PYTHON_SRC, REPO, read_records, run_keel



class PermissionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m10-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
        }

    def test_policy_accepts_explicit_network_and_workspace_profiles(self):
        policy = Policy(network="allow", workspace="rw")
        self.assertEqual(policy.network, "allow")
        self.assertEqual(policy.workspace, "rw")
        self.assertEqual(policy.wall_ms, 30000)
        self.assertEqual(policy.cpu_ms, 10000)
        self.assertEqual(
            policy.to_dict()["fs"],
            {"workspace": "rw", "tmp": "rw"},
        )
        self.assertEqual(policy.to_dict()["network"], "allow")

    def test_defaults_stay_deny_and_read_only(self):
        policy = Policy()
        self.assertEqual(policy.network, "deny")
        self.assertEqual(policy.workspace, "ro")
        self.assertFalse(policy.long_running)

    def test_long_running_disables_wall_and_cpu_limits_but_keeps_memory(self):
        policy = Policy(long_running=True)
        self.assertTrue(policy.long_running)
        self.assertIsNone(policy.wall_ms)
        self.assertIsNone(policy.cpu_ms)
        self.assertEqual(policy.mem_mb, 512)
        quota = policy.to_dict()["quota"]
        self.assertEqual(quota["wall_ms"], 0)
        self.assertEqual(quota["cpu_ms"], 0)
        self.assertEqual(quota["mem_mb"], 512)

    def test_invalid_profiles_are_still_rejected(self):
        with self.assertRaises(ValueError):
            Policy(network="maybe")
        with self.assertRaises(ValueError):
            Policy(workspace="rx")
        with self.assertRaises(ValueError):
            Policy(wall_ms=0)
        with self.assertRaises(ValueError):
            Policy(cpu_ms=-1)
        with self.assertRaises(ValueError):
            Policy(long_running=True, wall_ms=0)

    def test_macos_profile_allows_network_and_workspace_when_requested(self):
        run_tmp = Path("/tmp/keel-run-abc")
        workspace = Path('/work/a"b')
        profile = macos_profile(
            run_tmp,
            allow_network=True,
            extra_writable=[workspace],
        )
        self.assertNotIn("(deny network*)", profile)
        self.assertIn("(allow network*)", profile)
        self.assertIn('(subpath "/work/a\\"b")', profile)
        self.assertEqual(profile.count("(allow file-write*"), 1)
        default = macos_profile(run_tmp)
        self.assertIn("(deny network*)", default)
        self.assertNotIn("(allow network*)", default)
        self.assertNotIn("/work", default)

    def test_build_sandbox_macos_forwards_permissions(self):
        def which(name):
            return "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None

        plan = build_sandbox(
            ["python", "script.py"],
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="darwin",
            which=which,
            allow_network=True,
            allow_workspace_write=True,
        )
        self.assertIn("(allow network*)", plan.argv[2])
        self.assertIn('(subpath "/work")', plan.argv[2])

    def test_linux_bwrap_network_and_workspace_flags(self):
        def which(name):
            return "/usr/bin/bwrap" if name == "bwrap" else None

        command = ["python", "script.py"]
        plan = build_sandbox(
            command,
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="linux",
            which=which,
            allow_network=True,
            allow_workspace_write=True,
        )
        argv = list(plan.argv)
        self.assertNotIn("--unshare-net", argv)
        self.assertIn("--bind", argv)
        pairs = []
        for index, item in enumerate(argv):
            if item == "--bind":
                pairs.append((argv[index + 1], argv[index + 2]))
        self.assertIn(("/tmp/run", "/tmp/run"), pairs)
        self.assertIn(("/work", "/work"), pairs)
        default = build_sandbox(
            command,
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="linux",
            which=which,
        )
        self.assertIn("--unshare-net", list(default.argv))
        self.assertEqual(list(default.argv).count("--bind"), 1)

    def test_invalid_permission_cli_values_exit_2(self):
        result = run_keel(
            ["run", "tests/fixtures/ok.py", "--out", str(self.tmp / "out"), "--network", "maybe"],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.tmp / "out" / "runs.jsonl").exists())
        result = run_keel(
            ["run", "tests/fixtures/ok.py", "--out", str(self.tmp / "out"), "--workspace", "rx"],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.tmp / "out" / "runs.jsonl").exists())


class RealProjectPermissionE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m10-e2e-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.workspace = self.tmp / "project"
        self.workspace.mkdir()
        self.out = self.tmp / "out"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
        }

    def _start_http_server(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"crawler-ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server.server_address[1]

    def _write_fetch_script(self, url: str):
        script = self.workspace / "fetch.py"
        script.write_text(
            f"""\
import urllib.request

URL = {url!r}

def main() -> int:
    try:
        with urllib.request.urlopen(URL, timeout=5) as resp:
            data = resp.read().decode("utf-8")
    except Exception as exc:
        print("FETCH_DENIED:" + type(exc).__name__)
        return 0
    with open("crawled.txt", "w", encoding="utf-8") as fh:
        fh.write(data)
    print("FETCH_ALLOWED:" + data)
    return 0


raise SystemExit(main())
""",
            encoding="utf-8",
        )
        return script

    def test_crawler_needs_explicit_network_and_workspace_permissions(self):
        port = self._start_http_server()
        script = self._write_fetch_script(f"http://127.0.0.1:{port}/")
        result = run_keel(
            ["run", "fetch.py", "--out", str(self.out)],
            cwd=self.workspace,
            env_extra=self.env,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("FETCH_DENIED", result.stdout)
        self.assertFalse((self.workspace / "crawled.txt").exists())
        rec = read_records(self.out)[0]
        self.assertEqual(rec["sandbox"]["network"], "deny")
        self.assertEqual(rec["sandbox"]["workspace"], "ro")

        result = run_keel(
            [
                "run",
                "fetch.py",
                "--out",
                str(self.out),
                "--network",
                "allow",
                "--workspace",
                "rw",
            ],
            cwd=self.workspace,
            env_extra=self.env,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("FETCH_ALLOWED:crawler-ok", result.stdout)
        self.assertEqual((self.workspace / "crawled.txt").read_text(encoding="utf-8"), "crawler-ok")
        rec = read_records(self.out)[-1]
        self.assertEqual(rec["sandbox"]["network"], "allow")
        self.assertEqual(rec["sandbox"]["workspace"], "rw")
        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("network `allow`", report)
        self.assertIn("workspace `rw`", report)
        self.assertIn("network=allow", result.stdout)
        self.assertIn("workspace=rw", result.stdout)

    def test_build_supports_same_permission_flags(self):
        port = self._start_http_server()
        self._write_fetch_script(f"http://127.0.0.1:{port}/")
        out = self.tmp / "out-build"
        result = run_keel(
            [
                "build",
                "fetch.py",
                "--out",
                str(out),
                "--network",
                "allow",
                "--workspace",
                "rw",
            ],
            cwd=self.workspace,
            env_extra=self.env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rec = read_records(out)[-1]
        self.assertEqual(rec["sandbox"]["network"], "allow")
        self.assertEqual(rec["sandbox"]["workspace"], "rw")
        self.assertEqual((self.workspace / "crawled.txt").read_text(encoding="utf-8"), "crawler-ok")
        self.assertIn("network=allow", result.stdout)

    def test_long_running_web_server_can_bind_serve_and_stop(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        (self.workspace / "server.py").write_text(
            """\
import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"pong"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main() -> int:
    server = HTTPServer(("127.0.0.1", int(os.environ["KEEL_TEST_PORT"])), Handler)
    with open("ready.txt", "w", encoding="utf-8") as fh:
        fh.write("ready")
    print("SERVER_READY", flush=True)
    server.handle_request()
    server.server_close()
    print("SERVER_DONE", flush=True)
    return 0


raise SystemExit(main())
""",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PYTHON_SRC) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        env.update(self.env)
        env["KEEL_TEST_PORT"] = str(port)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "keel",
                "run",
                "server.py",
                "--out",
                str(self.out),
                "--network",
                "allow",
                "--workspace",
                "rw",
                "--long-running",
            ],
            cwd=str(self.workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready = self.workspace / "ready.txt"
        try:
            deadline = time.time() + 60
            while time.time() < deadline:
                if ready.exists():
                    break
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    self.fail(f"server exited early rc={proc.returncode}\n{out}\n{err}")
                time.sleep(0.05)
            self.assertTrue(ready.exists(), "server did not become ready")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.read(), b"pong")
            out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertIn("SERVER_DONE", out)
        rec = read_records(self.out)[-1]
        self.assertEqual(rec["sandbox"]["network"], "allow")
        self.assertEqual(rec["sandbox"]["workspace"], "rw")
        self.assertEqual(rec["quota"]["wall_ms"], 0)
        self.assertEqual(rec["quota"]["cpu_ms"], 0)
        self.assertIn("长驻", out)
        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("长驻", report)

    def test_long_running_cli_records_unlimited_quota(self):
        (self.workspace / "hello.py").write_text("print('hello-long-running')\n", encoding="utf-8")
        out = self.tmp / "out-lr"
        result = run_keel(
            ["run", "hello.py", "--out", str(out), "--long-running"],
            cwd=self.workspace,
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rec = read_records(out)[-1]
        self.assertEqual(rec["quota"]["wall_ms"], 0)
        self.assertEqual(rec["quota"]["cpu_ms"], 0)
        self.assertEqual(rec["quota"]["mem_mb"], 512)
        self.assertIn("长驻", result.stdout)


if __name__ == "__main__":
    unittest.main()