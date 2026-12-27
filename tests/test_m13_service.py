"""M13 Phase 4.1: Service Runtime lifecycle management (black-box CLI contract)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tests.helpers import EXAMPLES, run_keel

SERVICE_APP = EXAMPLES / "m13_service_app"
NAME = "svc"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _http_json(port: int, path: str, timeout: float = 3.0) -> tuple[int, dict]:
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"raw": body}


class ServiceRuntimeTests(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-service-")
        self.root = Path(self._tmp.name) / "app"
        if SERVICE_APP.is_dir():
            shutil.copytree(SERVICE_APP, self.root)
        else:
            self.root.mkdir(parents=True)
        self.state_dir = self.root / ".keel" / "services" / NAME
        self.state_path = self.state_dir / "state.json"

    def tearDown(self) -> None:
        try:
            if self.state_path.is_file():
                try:
                    run_keel(
                        ["service", "stop", str(self.root), "--name", NAME, "--json"],
                        timeout=10,
                    )
                except Exception:
                    pass
                state = self._read_state()
                if state:
                    for key in ("supervisor_pid", "pid"):
                        pid = state.get(key)
                        if isinstance(pid, int) and pid > 0 and _is_alive(pid):
                            try:
                                os.killpg(pid, signal.SIGKILL)
                            except Exception:
                                try:
                                    os.kill(pid, signal.SIGKILL)
                                except Exception:
                                    pass
        finally:
            self._tmp.cleanup()

    def _read_state(self) -> dict | None:
        if not self.state_path.is_file():
            return None
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _wait_state(self, predicate, timeout: float = 8.0) -> dict:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self._read_state()
            if last and predicate(last):
                return last
            time.sleep(0.05)
        raise AssertionError(f"state 未达到期望，最后状态：{last}")

    def _start_cmd(self, *extra: str, args: list[str] | None = None) -> list[str]:
        cmd = [
            "service",
            "start",
            str(self.root),
            "--name",
            NAME,
            "--json",
            *extra,
        ]
        if args:
            cmd.extend(["--", *args])
        return cmd

    def _start(self, *extra: str, args: list[str] | None = None, timeout: float = 20.0):
        return run_keel(self._start_cmd(*extra, args=args), timeout=timeout)

    def test_start_status_health_requests_and_graceful_stop(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        start = json.loads(proc.stdout)
        self.assertEqual(start["status"], "running")
        self.assertEqual(start["name"], NAME)
        port = int(start["port"])
        pid = int(start["pid"])
        self.assertGreater(port, 0)
        self.assertGreater(pid, 0)
        self.assertTrue(_is_alive(pid), f"服务进程 {pid} 应存活")

        state = self._wait_state(lambda s: s.get("status") == "running")
        self.assertEqual(state["name"], NAME)
        self.assertEqual(state["port"], port)
        self.assertEqual(state["pid"], pid)
        self.assertIsNone(state.get("exit_code"))
        self.assertEqual(state.get("restart_count"), 0)
        self.assertIsInstance(state.get("started_at"), str)
        self.assertTrue(state.get("started_at"))
        self.assertTrue(Path(state["log_path"]).exists())
        self.assertIsInstance(state.get("supervisor_pid"), int)

        status = run_keel(["service", "status", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(status.returncode, 0, status.stderr)
        status_data = json.loads(status.stdout)
        self.assertEqual(status_data["status"], "running")
        self.assertEqual(status_data["pid"], pid)
        self.assertEqual(status_data["port"], port)

        health = run_keel(["service", "health", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(health.returncode, 0, health.stderr)
        health_data = json.loads(health.stdout)
        self.assertTrue(health_data["ok"])
        self.assertTrue(health_data["healthy"])

        for _ in range(3):
            code, body = _http_json(port, "/echo?msg=hi")
            self.assertEqual(code, 200)
            self.assertEqual(body["msg"], "hi")
            self.assertEqual(body["pid"], pid)
        code, body = _http_json(port, "/health")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ok")

        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop.returncode, 0, stop.stderr)
        stop_data = json.loads(stop.stdout)
        self.assertEqual(stop_data["status"], "stopped")
        self.assertEqual(stop_data["exit_code"], 0)
        self.assertFalse(_is_alive(pid), "stop 后服务进程应退出")
        with self.assertRaises(OSError):
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                pass
        final_state = self._wait_state(lambda s: s.get("status") == "stopped")
        self.assertEqual(final_state["exit_code"], 0)

        logs = run_keel(
            ["service", "logs", str(self.root), "--name", NAME, "--lines", "50", "--json"]
        )
        self.assertEqual(logs.returncode, 0, logs.stderr)
        lines = "\n".join(json.loads(logs.stdout)["lines"])
        self.assertIn("listening", lines)
        self.assertIn("stopped", lines)

        # stop 幂等
        again = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["status"], "stopped")

    def test_default_policy_denies_network_listener(self):
        proc = self._start(
            "--port",
            "0",
            "--health-url",
            "http://127.0.0.1:{port}/health",
            "--start-timeout-ms",
            "2000",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("service.start_failed", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        state = self._read_state()
        self.assertIsNotNone(state)
        self.assertEqual(state.get("status"), "crashed")
        self.assertEqual(state.get("exit_code"), 2)
        self.assertFalse(state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]))

    def test_port_conflict_clear_error(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])
        try:
            proc = self._start(
                "--port",
                str(port),
                "--network",
                "allow",
                "--health-url",
                "http://127.0.0.1:{port}/health",
            )
        finally:
            listener.close()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("service.port_conflict", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        state = self._read_state()
        self.assertTrue(state is None or state.get("status") != "running")

    def test_crash_detection_records_exit_code_and_logs(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        start = json.loads(proc.stdout)
        port, pid = int(start["port"]), int(start["pid"])
        try:
            _http_json(port, "/crash")
        except Exception:
            pass
        state = self._wait_state(lambda s: s.get("status") == "crashed")
        self.assertEqual(state["exit_code"], 9)
        self.assertFalse(_is_alive(pid))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]):
            time.sleep(0.05)
        self.assertFalse(state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]))
        logs = run_keel(["service", "logs", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(logs.returncode, 0, logs.stderr)
        lines = "\n".join(json.loads(logs.stdout)["lines"])
        self.assertIn("serviceapp.crashing", lines)

    def test_crash_loop_start_failure_is_clean(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
            "--start-timeout-ms",
            "4000",
            args=["--exit-after-ms", "120", "--exit-code", "7"],
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("service.start_failed", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        state = self._read_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["status"], "crashed")
        self.assertEqual(state["exit_code"], 7)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]):
            time.sleep(0.05)
        self.assertFalse(state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]))

    def test_auto_restart_on_failure_and_exhaustion(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
            "--restart-policy",
            "on-failure",
            "--max-restarts",
            "2",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        start = json.loads(proc.stdout)
        port1, pid1 = int(start["port"]), int(start["pid"])
        try:
            _http_json(port1, "/crash")
        except Exception:
            pass
        state2 = self._wait_state(
            lambda s: s.get("status") == "running"
            and s.get("pid") != pid1
            and isinstance(s.get("restart_count"), int)
            and s["restart_count"] >= 1
        )
        port2, pid2 = int(state2["port"]), int(state2["pid"])
        self.assertGreaterEqual(state2["restart_count"], 1)
        self.assertTrue(_is_alive(pid2))
        self.assertTrue(_http_json(port2, "/health")[1]["status"] == "ok")
        try:
            _http_json(port2, "/crash")
        except Exception:
            pass
        state3 = self._wait_state(
            lambda s: s.get("status") == "running"
            and s.get("pid") not in (pid1, pid2)
            and isinstance(s.get("restart_count"), int)
            and s["restart_count"] >= 2
        )
        self.assertGreaterEqual(state3["restart_count"], 2)
        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(json.loads(stop.stdout)["status"], "stopped")

        # 自动重启达到上限后应明确失败并保留 crashed/exit_code
        shutil.rmtree(self.root / ".keel" / "services", ignore_errors=True)
        loop = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
            "--restart-policy",
            "on-failure",
            "--max-restarts",
            "1",
            "--start-timeout-ms",
            "5000",
            args=["--exit-after-ms", "150", "--exit-code", "7"],
        )
        self.assertEqual(loop.returncode, 2)
        self.assertIn("service.start_failed", loop.stderr)
        state = self._read_state()
        self.assertEqual(state["status"], "crashed")
        self.assertEqual(state["exit_code"], 7)
        self.assertEqual(state["restart_count"], 1)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]):
            time.sleep(0.05)
        self.assertFalse(state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]))

    def test_logs_capture_and_rotation_bounded(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
            "--log-max-bytes",
            "1024",
            "--log-backups",
            "2",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        port = int(json.loads(proc.stdout)["port"])
        code, body = _http_json(port, "/log?lines=60&size=120")
        self.assertEqual(code, 200)
        self.assertEqual(body["logged"], 60)
        time.sleep(0.4)
        logs = run_keel(
            ["service", "logs", str(self.root), "--name", NAME, "--lines", "8", "--json"]
        )
        self.assertEqual(logs.returncode, 0, logs.stderr)
        lines = json.loads(logs.stdout)["lines"]
        self.assertLessEqual(len(lines), 8)
        self.assertTrue(any("LOG 59" in line for line in lines), lines)
        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop.returncode, 0, stop.stderr)
        time.sleep(0.2)
        files = sorted(self.state_dir.glob("service.log*"))
        self.assertLessEqual(len(files), 3, [p.name for p in files])
        self.assertGreaterEqual(len(files), 1)
        for path in files:
            self.assertLessEqual(path.stat().st_size, 1024, f"{path.name} 超过上限")
        tail = run_keel(
            ["service", "logs", str(self.root), "--name", NAME, "--lines", "5", "--json"]
        )
        self.assertEqual(tail.returncode, 0, tail.stderr)
        self.assertLessEqual(len(json.loads(tail.stdout)["lines"]), 5)

    def test_healthcheck_tcp_and_command(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-tcp",
            "127.0.0.1:{port}",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        start = json.loads(proc.stdout)
        health = run_keel(["service", "health", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(health.returncode, 0, health.stderr)
        self.assertTrue(json.loads(health.stdout)["ok"])
        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop.returncode, 0, stop.stderr)

        shutil.rmtree(self.root / ".keel" / "services", ignore_errors=True)
        cmd = f'{sys.executable} -c "import sys; sys.exit(0)"'
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-command",
            cmd,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        health = run_keel(["service", "health", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(health.returncode, 0, health.stderr)
        self.assertTrue(json.loads(health.stdout)["ok"])
        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(json.loads(stop.stdout)["status"], "stopped")

        # 未配置健康检查时，health 命令返回明确提示
        shutil.rmtree(self.root / ".keel" / "services", ignore_errors=True)
        proc = self._start("--port", "0", "--network", "allow")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        health = run_keel(["service", "health", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(health.returncode, 2)
        self.assertIn("service.no_healthcheck", health.stderr)
        run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])

    def test_validation_not_found_and_already_running(self):
        missing = run_keel(
            ["service", "status", str(self.root), "--name", "nope", "--json"]
        )
        self.assertEqual(missing.returncode, 2)
        self.assertIn("service.not_found", missing.stderr)
        bad = run_keel(
            [
                "service",
                "start",
                str(self.root),
                "--name",
                "../escape",
                "--port",
                "0",
                "--network",
                "allow",
                "--json",
            ]
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("service.invalid_name", bad.stderr)
        self.assertNotIn("Traceback", bad.stderr)

        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        again = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
        )
        self.assertEqual(again.returncode, 2)
        self.assertIn("service.already_running", again.stderr)
        self.assertNotIn("Traceback", again.stderr)
        run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])

    def test_manual_restart_replaces_process_and_preserves_health(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first = json.loads(proc.stdout)
        pid1 = int(first["pid"])
        restarted = run_keel(
            ["service", "restart", str(self.root), "--name", NAME, "--json"],
            timeout=20,
        )
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        data = json.loads(restarted.stdout)
        self.assertEqual(data["status"], "running")
        self.assertNotEqual(data["pid"], pid1)
        self.assertFalse(_is_alive(pid1))
        self.assertTrue(_http_json(int(data["port"]), "/health")[1]["status"] == "ok")
        health = run_keel(["service", "health", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(health.returncode, 0, health.stderr)
        self.assertTrue(json.loads(health.stdout)["ok"])
        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(json.loads(stop.stdout)["status"], "stopped")

    def test_long_run_continuous_requests_and_health_stability(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        start = json.loads(proc.stdout)
        port, pid = int(start["port"]), int(start["pid"])
        for index in range(30):
            code, body = _http_json(port, f"/echo?msg=long-{index}")
            self.assertEqual(code, 200, body)
            self.assertEqual(body["msg"], f"long-{index}")
            self.assertEqual(body["pid"], pid)
            time.sleep(0.04)
        state = self._wait_state(lambda s: s.get("status") == "running")
        self.assertEqual(state["pid"], pid)
        self.assertEqual(state["restart_count"], 0)
        self.assertTrue(state.get("health", {}).get("ok"))
        self.assertTrue(_is_alive(pid))
        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(json.loads(stop.stdout)["status"], "stopped")
        self.assertFalse(_is_alive(pid))

    def test_restart_loop_bounded_no_residual_processes(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
            "--restart-policy",
            "on-failure",
            "--max-restarts",
            "3",
            "--start-timeout-ms",
            "6000",
            args=["--exit-after-ms", "120", "--exit-code", "7"],
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("service.start_failed", proc.stderr)
        state = self._read_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["status"], "crashed")
        self.assertEqual(state["exit_code"], 7)
        self.assertEqual(state["restart_count"], 3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]):
            time.sleep(0.05)
        self.assertFalse(state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]))
        logs = run_keel(["service", "logs", str(self.root), "--name", NAME, "--lines", "200", "--json"])
        self.assertEqual(logs.returncode, 0, logs.stderr)
        lines = "\n".join(json.loads(logs.stdout)["lines"])
        self.assertEqual(lines.count("\"event\": \"listening\""), 4, lines)

    def test_wall_timeout_stops_service_cleanly(self):
        # Shared CI runners can spend >300ms on Python startup plus the first
        # health probe; with a 500ms wall limit that left no room for the 180ms
        # readiness stability window even though the timeout itself is correct.
        # 2000ms still exercises the same launch-time wall limit and cleanup.
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
            "--wall-ms",
            "2000",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        start = json.loads(proc.stdout)
        pid = int(start["pid"])
        state = self._wait_state(
            lambda s: s.get("status") == "stopped"
            and str(s.get("stop_reason", "")).startswith("limit_exceeded:wall"),
            timeout=5,
        )
        self.assertFalse(_is_alive(pid))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]):
            time.sleep(0.03)
        self.assertFalse(state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]))

        bad = self._start(
            "--port", "0", "--network", "allow", "--wall-ms", "0", "--mem-mb", "-1"
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("service.invalid_option", bad.stderr)
        self.assertNotIn("Traceback", bad.stderr)

    def test_memory_limit_stops_service_cleanly(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
            "--mem-mb",
            "96",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        start = json.loads(proc.stdout)
        port, pid = int(start["port"]), int(start["pid"])
        try:
            _http_json(port, "/allocate?mb=160", timeout=1.0)
        except Exception:
            pass
        state = self._wait_state(
            lambda s: s.get("status") == "stopped"
            and str(s.get("stop_reason", "")).startswith("limit_exceeded:mem"),
            timeout=5,
        )
        self.assertFalse(_is_alive(pid))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]):
            time.sleep(0.03)
        self.assertFalse(state.get("supervisor_pid") and _is_alive(state["supervisor_pid"]))

    def test_port_occupied_after_restart_reports_conflict_and_recovers(self):
        port = _free_port()
        proc = self._start(
            "--port",
            str(port),
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        first_pid = int(json.loads(proc.stdout)["pid"])
        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertFalse(_is_alive(first_pid))
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(1)
        try:
            blocked = run_keel(["service", "restart", str(self.root), "--name", NAME, "--json"], timeout=20)
        finally:
            listener.close()
        # Wait until the released port is bindable with SO_REUSEADDR (macOS may
        # keep TIME_WAIT sockets briefly after the previous service/health checks).
        bound = False
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
                bound = True
                probe.close()
                break
            except OSError:
                probe.close()
                time.sleep(0.05)
        self.assertTrue(bound, f"端口 {port} 释放后应可重新绑定")
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("service.port_conflict", blocked.stderr)
        self.assertNotIn("Traceback", blocked.stderr)
        state = self._read_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["status"], "stopped")

        recovered = run_keel(["service", "restart", str(self.root), "--name", NAME, "--json"], timeout=20)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        data = json.loads(recovered.stdout)
        self.assertEqual(data["status"], "running")
        self.assertEqual(data["port"], port)
        self.assertNotEqual(data["pid"], first_pid)
        self.assertEqual(_http_json(port, "/health")[0], 200)
        stop2 = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"])
        self.assertEqual(stop2.returncode, 0, stop2.stderr)

    def test_supervisor_killed_cleans_child_orphan_and_stop_recovers(self):
        proc = self._start(
            "--port",
            "0",
            "--network",
            "allow",
            "--health-url",
            "http://127.0.0.1:{port}/health",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        start = json.loads(proc.stdout)
        pid, supervisor_pid = int(start["pid"]), int(start["supervisor_pid"])
        self.assertTrue(_is_alive(pid))
        self.assertTrue(_is_alive(supervisor_pid))
        os.kill(supervisor_pid, signal.SIGKILL)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and (_is_alive(pid) or _is_alive(supervisor_pid)):
            time.sleep(0.05)
        self.assertFalse(_is_alive(supervisor_pid))
        self.assertFalse(_is_alive(pid), "supervisor 被强杀后子进程不应成为孤儿继续运行")
        stop = run_keel(["service", "stop", str(self.root), "--name", NAME, "--json"], timeout=10)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        final = json.loads(stop.stdout)
        self.assertEqual(final["status"], "stopped")
        self.assertEqual(final.get("stop_reason"), "supervisor_lost")

    def test_service_state_not_created_by_batch_project_run(self):
        # Batch 路径不应在 services 状态目录留下服务记录；Service Runtime 是长驻服务的受管入口。
        proc = run_keel(
            ["project", "run", str(self.root), "--network", "deny", "--workspace", "ro"],
            timeout=20,
        )
        # fixture 默认端口 8080 且默认网络拒绝，应失败；关键是不产生 service 状态。
        self.assertFalse(self.state_path.exists())
        self.assertFalse((self.root / ".keel" / "services").exists())


if __name__ == "__main__":
    unittest.main()