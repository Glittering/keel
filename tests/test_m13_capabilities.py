"""M13 Phase 4.2: capability permission model and real platform isolation tests."""

from __future__ import annotations

import json
import os
import shutil
import socket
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
from tests.helpers import EXAMPLES, REPO, run_keel

SERVICE_APP = EXAMPLES / "m13_service_app"


def _write_project(root: Path, script: str) -> None:
    (root / "host").mkdir(parents=True, exist_ok=True)
    (root / "host" / "main.py").write_text(script, encoding="utf-8")
    (root / "host" / "dependencies.txt").write_text("# stdlib only\n", encoding="utf-8")
    (root / "keel.json").write_text(
        json.dumps(
            {
                "schema": "keel.project.v1",
                "name": "capability_probe",
                "host": {"entry": "host/main.py", "dependencies": "host/dependencies.txt"},
            }
        ),
        encoding="utf-8",
    )


class CapabilityModelTests(unittest.TestCase):
    def test_policy_capability_defaults_and_validation(self):
        policy = Policy()
        self.assertEqual(policy.network, "deny")
        self.assertEqual(policy.workspace, "ro")
        self.assertEqual(policy.subprocess, "deny")
        self.assertEqual(tuple(policy.read_paths), ())
        self.assertEqual(tuple(policy.write_paths), ())
        self.assertEqual(tuple(policy.ports), ())
        self.assertEqual(tuple(policy.network_targets), ())
        self.assertEqual(tuple(policy.dependency_sources), ("local",))
        cap = policy.capabilities_dict()
        self.assertEqual(cap["network"], "deny")
        self.assertEqual(cap["workspace"], "ro")
        self.assertEqual(cap["subprocess"], "deny")
        self.assertEqual(cap["read_paths"], [])
        self.assertEqual(cap["write_paths"], [])
        self.assertEqual(cap["ports"], [])
        self.assertEqual(cap["network_targets"], [])
        self.assertEqual(cap["dependency_sources"], ["local"])
        self.assertEqual(cap["quota"]["mem_mb"], 512)

        with self.assertRaises(ValueError):
            Policy(subprocess="maybe")
        with self.assertRaises(ValueError):
            Policy(ports=(0,))
        with self.assertRaises(ValueError):
            Policy(ports=(70000,))
        with self.assertRaises(ValueError):
            Policy(network_targets=("",))
        with self.assertRaises(ValueError):
            Policy(dependency_sources=("unknown",))

        explicit = Policy(
            read_paths=("/data/read",),
            write_paths=("/data/out",),
            ports=(18080,),
            network_targets=("127.0.0.1",),
            subprocess="allow",
            dependency_sources=("local", "pypi"),
        )
        cap = explicit.capabilities_dict()
        self.assertEqual(cap["read_paths"], ["/data/read"])
        self.assertEqual(cap["write_paths"], ["/data/out"])
        self.assertEqual(cap["ports"], [18080])
        self.assertEqual(cap["network_targets"], ["127.0.0.1"])
        self.assertEqual(cap["subprocess"], "allow")
        self.assertEqual(cap["dependency_sources"], ["local", "pypi"])

    def test_macos_profile_capabilities_and_legacy_default(self):
        # Legacy profile API remains available for existing callers.
        legacy = macos_profile(Path("/tmp/run"))
        self.assertIn("(allow file-read*)", legacy)
        self.assertIn("(allow process-fork)", legacy)
        self.assertIn("(allow process-exec)", legacy)

        restricted = macos_profile(
            Path("/tmp/run"),
            read_paths=(Path("/work"), Path("/tmp/run")),
            write_paths=(Path("/data/out"),),
            allow_subprocess=False,
        )
        self.assertIn("(allow file-read*", restricted)
        self.assertIn('(allow file-read* (subpath "/work"))', restricted)
        self.assertIn('(allow file-read* (subpath "/data/out"))', restricted)
        self.assertIn("(deny process-fork)", restricted)
        self.assertIn("(allow process-exec)", restricted)

    def test_build_sandbox_restricted_macos_and_linux(self):
        def which_darwin(name):
            return "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None

        plan = build_sandbox(
            ["python", "script.py"],
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="darwin",
            which=which_darwin,
            read_paths=(),
            write_paths=(Path("/data/out"),),
            allow_subprocess=False,
        )
        profile = plan.argv[2]
        self.assertIn('(subpath "/work")', profile)
        self.assertIn('(subpath "/tmp/run")', profile)
        self.assertIn('(subpath "/data/out")', profile)
        self.assertIn("(deny process-fork)", profile)
        self.assertIn('(allow file-read* (subpath "/work"))', profile)

        def which_linux(name):
            return "/usr/bin/bwrap" if name == "bwrap" else None

        with tempfile.TemporaryDirectory(prefix="keel-m13-sandbox-") as td:
            base = Path(td)
            ws = base / "work"
            run = base / "run"
            out = base / "out"
            for path in (ws, run, out):
                path.mkdir()
            missing = base / "missing-read-root"
            linux = build_sandbox(
                ["python", "script.py"],
                workspace=ws,
                writable_dir=run,
                platform="linux",
                which=which_linux,
                read_paths=(missing,),
                write_paths=(out,),
                allow_subprocess=False,
            )
        argv = list(linux.argv)
        self.assertIn("--unshare-net", argv)
        self.assertIn("--tmpfs", argv)
        pairs = list(zip(argv, argv[1:]))
        self.assertNotIn(("/", "/"), pairs)
        self.assertIn((str(ws), str(ws)), pairs)
        self.assertIn((str(out), str(out)), pairs)
        self.assertNotIn((str(missing), str(missing)), pairs)
        self.assertEqual(argv[-2:], ["python", "script.py"])

    def test_linux_runtime_roots_exist_and_unusable_bwrap_falls_back(self):
        from keel.sandbox import _runtime_read_roots

        roots = _runtime_read_roots()
        missing = [root for root in roots if not Path(root).exists()]
        self.assertEqual(missing, [], f"bwrap would fail to bind missing roots: {missing}")

        def which_linux(name):
            return "/usr/bin/bwrap" if name == "bwrap" else None

        fallback = build_sandbox(
            ["python", "script.py"],
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="linux",
            which=which_linux,
            read_paths=(),
            bwrap_probe=lambda exe: (False, "bwrap: setting up uid map: Permission denied"),
        )
        self.assertEqual(fallback.strength, "none")
        self.assertEqual(fallback.kind, "none")
        self.assertEqual(fallback.argv, ("python", "script.py"))
        self.assertIn("bwrap unusable", fallback.warn)
        self.assertIn("Permission denied", fallback.warn)

        working = build_sandbox(
            ["python", "script.py"],
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="linux",
            which=which_linux,
            read_paths=(),
            bwrap_probe=lambda exe: (True, ""),
        )
        self.assertEqual(working.strength, "full")
        self.assertEqual(working.kind, "linux-bwrap")


class _MacRealCapabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if sys.platform != "darwin" or shutil.which("sandbox-exec") is None:
            raise unittest.SkipTest("real macOS sandbox-exec capability tests only run on macOS")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m13-cap-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "app"
        self.extra_read = self.tmp / "extra_read"
        self.allowed_write = self.tmp / "allowed_write"
        self.secret = self.tmp / "secret"
        for d in (self.project, self.extra_read, self.allowed_write, self.secret):
            d.mkdir(parents=True, exist_ok=True)
        (self.extra_read / "data.txt").write_text("allowed-extra", encoding="utf-8")
        (self.secret / "data.txt").write_text("top-secret", encoding="utf-8")

    def test_path_read_write_whitelist_real_enforcement(self):
        (self.project / "local.txt").write_text("workspace-data", encoding="utf-8")
        script = f"""\
import pathlib, sys
root = pathlib.Path({str(self.project)!r})
secret = pathlib.Path({str(self.secret)!r})
extra = pathlib.Path({str(self.extra_read)!r})
out = pathlib.Path({str(self.allowed_write)!r})

def attempt(name, fn):
    try:
        fn()
        print(name + "_OK")
    except Exception as exc:
        print(name + "_DENIED:" + type(exc).__name__ + ":" + str(getattr(exc, "errno", "")))

attempt("READ_WORKSPACE", lambda: root.joinpath("local.txt").read_text())
attempt("READ_ALLOWED", lambda: extra.joinpath("data.txt").read_text())
attempt("READ_SECRET", lambda: secret.joinpath("data.txt").read_text())
attempt("WRITE_WORKSPACE", lambda: root.joinpath("written.txt").write_text("x"))
attempt("WRITE_SECRET", lambda: secret.joinpath("written.txt").write_text("x"))
attempt("WRITE_ALLOWED", lambda: out.joinpath("written.txt").write_text("ok"))
"""
        _write_project(self.project, script)
        result = run_keel(
            [
                "project",
                "run",
                str(self.project),
                "--allow-read",
                str(self.extra_read),
                "--allow-write",
                str(self.allowed_write),
            ],
            timeout=30,
        )
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("READ_WORKSPACE_OK", out)
        self.assertIn("READ_ALLOWED_OK", out)
        self.assertIn("READ_SECRET_DENIED:", out)
        self.assertIn("WRITE_WORKSPACE_DENIED:", out)
        self.assertIn("WRITE_SECRET_DENIED:", out)
        self.assertIn("WRITE_ALLOWED_OK", out)
        self.assertFalse((self.project / "written.txt").exists())
        self.assertFalse((self.secret / "written.txt").exists())
        self.assertEqual((self.allowed_write / "written.txt").read_text(), "ok")

        # Default project run without explicit allow-read must also deny the extra read path.
        shutil.rmtree(self.allowed_write)
        (self.allowed_write).mkdir()
        (self.project / "written.txt").unlink(missing_ok=True)
        default = run_keel(["project", "run", str(self.project)], timeout=30)
        default_out = default.stdout + default.stderr
        self.assertEqual(default.returncode, 0, default_out)
        self.assertIn("READ_ALLOWED_DENIED:", default_out)
        self.assertIn("READ_SECRET_DENIED:", default_out)
        self.assertIn("WRITE_ALLOWED_DENIED:", default_out)

    def test_subprocess_denied_by_default_and_allowed_explicitly(self):
        script = """\
import subprocess, sys
try:
    r = subprocess.run([sys.executable, "-c", "print('child-ok')"], capture_output=True, text=True, timeout=10)
    print("SUBPROCESS_ALLOWED:" + (r.stdout or "").strip())
except Exception as exc:
    print("SUBPROCESS_DENIED:" + type(exc).__name__)
"""
        _write_project(self.project, script)
        denied = run_keel(["project", "run", str(self.project)], timeout=30)
        out = denied.stdout + denied.stderr
        self.assertEqual(denied.returncode, 0, out)
        self.assertIn("SUBPROCESS_DENIED:", out)
        self.assertNotIn("SUBPROCESS_ALLOWED", out)

        allowed = run_keel(
            ["project", "run", str(self.project), "--subprocess", "allow"],
            timeout=30,
        )
        out2 = allowed.stdout + allowed.stderr
        self.assertEqual(allowed.returncode, 0, out2)
        self.assertIn("SUBPROCESS_ALLOWED:child-ok", out2)

    def test_network_deny_and_allow_real(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"net-ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = int(server.server_address[1])
        script = f"""\
import urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:{port}/", timeout=3) as resp:
        print("FETCH_ALLOWED:" + resp.read().decode())
except Exception as exc:
    print("FETCH_DENIED:" + type(exc).__name__)
"""
        _write_project(self.project, script)
        denied = run_keel(["project", "run", str(self.project)], timeout=30)
        self.assertIn("FETCH_DENIED:", denied.stdout + denied.stderr)
        allowed = run_keel(
            ["project", "run", str(self.project), "--network", "allow", "--network-target", "127.0.0.1"],
            timeout=30,
        )
        out = allowed.stdout + allowed.stderr
        self.assertEqual(allowed.returncode, 0, out)
        self.assertIn("FETCH_ALLOWED:net-ok", out)


class ServiceCapabilityAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m13-svc-cap-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "app"
        if SERVICE_APP.is_dir():
            shutil.copytree(SERVICE_APP, self.project)
        else:
            self.project.mkdir(parents=True)
        self.state_path = self.project / ".keel" / "services" / "svc" / "state.json"

    def tearDown(self):
        try:
            run_keel(["service", "stop", str(self.project), "--name", "svc", "--json"], timeout=10)
        except Exception:
            pass

    def _free_port(self) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        sock.close()
        return port

    def test_service_port_whitelist_and_conflict(self):
        allowed = self._free_port()
        other = self._free_port()
        while other == allowed:
            other = self._free_port()
        bad = run_keel(
            [
                "service",
                "start",
                str(self.project),
                "--name",
                "svc",
                "--network",
                "allow",
                "--allow-port",
                str(allowed),
                "--port",
                str(other),
                "--health-url",
                "http://127.0.0.1:{port}/health",
                "--json",
            ],
            timeout=20,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("service.port_not_allowed", bad.stderr)
        self.assertNotIn("Traceback", bad.stderr)
        self.assertFalse(self.state_path.exists())

        ok = run_keel(
            [
                "service",
                "start",
                str(self.project),
                "--name",
                "svc",
                "--network",
                "allow",
                "--allow-port",
                str(allowed),
                "--port",
                "0",
                "--health-url",
                "http://127.0.0.1:{port}/health",
                "--json",
            ],
            timeout=20,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
        data = json.loads(ok.stdout)
        self.assertEqual(data["port"], allowed)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["capabilities"]["ports"], [allowed])
        stop = run_keel(["service", "stop", str(self.project), "--name", "svc", "--json"], timeout=10)
        self.assertEqual(stop.returncode, 0, stop.stderr)

        # Allowed port occupied -> clear port conflict.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", allowed))
        sock.listen(1)
        try:
            conflict = run_keel(
                [
                    "service",
                    "start",
                    str(self.project),
                    "--name",
                    "svc2",
                    "--network",
                    "allow",
                    "--allow-port",
                    str(allowed),
                    "--port",
                    str(allowed),
                    "--health-url",
                    "http://127.0.0.1:{port}/health",
                    "--json",
                ],
                timeout=20,
            )
        finally:
            sock.close()
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("service.port_conflict", conflict.stderr)

    def test_service_network_target_admission_and_recorded_capabilities(self):
        extra_read = self.tmp / "read"
        extra_write = self.tmp / "write"
        extra_read.mkdir()
        extra_write.mkdir()
        bad = run_keel(
            [
                "service",
                "start",
                str(self.project),
                "--name",
                "svc",
                "--network",
                "allow",
                "--network-target",
                "example.com",
                "--health-url",
                "http://127.0.0.1:{port}/health",
                "--json",
            ],
            timeout=20,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("service.network_target_not_allowed", bad.stderr)
        self.assertNotIn("Traceback", bad.stderr)
        self.assertFalse(self.state_path.exists())

        ok = run_keel(
            [
                "service",
                "start",
                str(self.project),
                "--name",
                "svc",
                "--network",
                "allow",
                "--network-target",
                "127.0.0.1",
                "--allow-read",
                str(extra_read),
                "--allow-write",
                str(extra_write),
                "--subprocess",
                "deny",
                "--health-url",
                "http://127.0.0.1:{port}/health",
                "--json",
            ],
            timeout=20,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        caps = state["capabilities"]
        self.assertEqual(caps["network"], "allow")
        self.assertEqual(caps["network_targets"], ["127.0.0.1"])
        self.assertEqual(caps["subprocess"], "deny")
        self.assertIn(str(extra_read), caps["read_paths"])
        self.assertIn(str(extra_write), caps["write_paths"])
        self.assertEqual(state["status"], "running")
        stop = run_keel(["service", "stop", str(self.project), "--name", "svc", "--json"], timeout=10)
        self.assertEqual(stop.returncode, 0, stop.stderr)


if __name__ == "__main__":
    unittest.main()