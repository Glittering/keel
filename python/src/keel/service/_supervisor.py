"""Detached supervisor process for a Keel managed service.

The supervisor is launched by `keel service start` in its own session. It:
- launches the project Host entry inside the Batch-equivalent sandbox;
- captures stdout/stderr into a size-bounded rotating log;
- records lifecycle state atomically in state.json;
- probes configured health checks periodically;
- detects child exit/crash, performs bounded on-failure restarts;
- handles graceful stop requests (SIGTERM to supervisor) with timeout + kill.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .health import probe_health, resolve_health_spec
from .state import read_json, utc_now_iso, write_json_atomic


class _LogWriter:
    """Thread-safe rotating log writer with bounded size and backups."""

    def __init__(self, path: Path, *, max_bytes: int, backups: int) -> None:
        self.path = path
        self.max_bytes = max(128, int(max_bytes))
        self.backups = max(0, int(backups))
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self._open_for_append()

    def _open_for_append(self):
        try:
            current = self.path.stat().st_size if self.path.exists() else 0
        except OSError:
            current = 0
        if current >= self.max_bytes:
            self._rotate_locked()
        return open(self.path, "ab")

    def _rotate_locked(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass
        if self.backups <= 0:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            self._fh = open(self.path, "wb")
            return
        oldest = self.path.with_name(f"{self.path.name}.{self.backups}")
        try:
            oldest.unlink()
        except FileNotFoundError:
            pass
        for index in range(self.backups - 1, 0, -1):
            src = self.path.with_name(f"{self.path.name}.{index}")
            dst = self.path.with_name(f"{self.path.name}.{index + 1}")
            if src.exists():
                os.replace(src, dst)
        if self.path.exists():
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))
        self._fh = open(self.path, "wb")

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            # Bound oversize chunks to the configured per-file limit.
            if len(data) > self.max_bytes:
                data = data[-self.max_bytes :]
            try:
                size = self._fh.tell()
            except Exception:
                size = self.path.stat().st_size if self.path.exists() else 0
            if size + len(data) > self.max_bytes:
                self._rotate_locked()
            self._fh.write(data)
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            try:
                self._fh.flush()
            except Exception:
                pass
            try:
                self._fh.close()
            except Exception:
                pass


class _Supervisor:
    def __init__(self, spec_path: Path) -> None:
        self.spec_path = spec_path
        self.spec = read_json(spec_path)
        self.service_dir = spec_path.parent
        self.state_path = self.service_dir / "state.json"
        self.log_path = self.service_dir / "service.log"
        self.tmp_dir = self.service_dir / "tmp"
        self.stop_requested = threading.Event()
        self.version = 0
        self.log_writer = _LogWriter(
            self.log_path,
            max_bytes=int(self.spec.get("log_max_bytes", 1_000_000)),
            backups=int(self.spec.get("log_backups", 2)),
        )
        self.child: subprocess.Popen[bytes] | None = None
        self.wrapper_pid: int | None = None
        self.service_pid: int | None = None
        self._pending_plan: Any = None
        self._pending_pass_fds: tuple[int, ...] = ()
        self.child_threads: list[threading.Thread] = []
        self._watchdog_proc: subprocess.Popen[bytes] | None = None
        self._watchdog_fd: int | None = None
        self.port = int(self.spec["port"])
        self.restart_count = 0
        self.healthy_since: float | None = None
        self.phase = "starting"
        self.started_at = utc_now_iso()
        self.child_started_at = time.monotonic()
        self.wall_ms: int | None = (
            int(self.spec["wall_ms"]) if self.spec.get("wall_ms") is not None else None
        )
        self.mem_mb: int | None = (
            int(self.spec["mem_mb"]) if self.spec.get("mem_mb") is not None else None
        )
        self.peak_rss_mb: float | None = None
        self.next_mem_check = 0.0
        self.last_exit_code: int | None = None
        self.health: dict[str, Any] = {
            "ok": False,
            "healthy": False,
            "status": "unknown",
            "error": "not checked yet",
        }
        self.health_spec = resolve_health_spec(self.spec.get("healthcheck"), self.port)

    def _install_signals(self) -> None:
        try:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
        except (AttributeError, OSError):
            pass

        def _request_stop(signum, frame):
            self.stop_requested.set()

        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)

    def _state_payload(
        self,
        *,
        status: str,
        pid: int | None,
        exit_code: int | None,
        stop_reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "schema": "keel.m13.service.v1",
            "name": self.spec["name"],
            "project_root": self.spec["project_root"],
            "status": status,
            "pid": pid,
            "supervisor_pid": os.getpid(),
            "port": self.port,
            "started_at": self.started_at,
            "updated_at": utc_now_iso(),
            "exit_code": exit_code,
            "restart_count": self.restart_count,
            "restart_policy": self.spec.get("restart_policy", "never"),
            "max_restarts": int(self.spec.get("max_restarts", 0)),
            "graceful_timeout_ms": int(self.spec.get("graceful_timeout_ms", 3000)),
            "log_path": str(self.log_path),
            "log_max_bytes": int(self.spec.get("log_max_bytes", 1_000_000)),
            "log_backups": int(self.spec.get("log_backups", 2)),
            "wall_ms": self.wall_ms,
            "mem_mb": self.mem_mb,
            "peak_rss_mb": self.peak_rss_mb,
            "healthcheck": self.health_spec,
            "health": dict(self.health),
            "capabilities": {
                "network": self.spec.get("network", "deny"),
                "workspace": self.spec.get("workspace", "ro"),
                "read_paths": list(self.spec.get("read_paths", [])),
                "write_paths": list(self.spec.get("write_paths", [])),
                "network_targets": list(self.spec.get("network_targets", [])),
                "ports": list(self.spec.get("ports", [])),
                "subprocess": self.spec.get("subprocess", "deny"),
                "dependency_sources": list(self.spec.get("dependency_sources", ["local"])),
            },
            "stop_reason": stop_reason,
        }

    def _write_state(
        self,
        *,
        status: str,
        pid: int | None,
        exit_code: int | None,
        stop_reason: str | None = None,
    ) -> None:
        self.version += 1
        payload = self._state_payload(
            status=status, pid=pid, exit_code=exit_code, stop_reason=stop_reason
        )
        payload["version"] = self.version
        write_json_atomic(self.state_path, payload)

    def _build_argv(self) -> list[str]:
        from ..project import discover_project
        from ..policy import Policy
        from ..sandbox import build_sandbox

        project = discover_project(self.spec["project_root"])
        host_entry = project.host_entry
        if host_entry is None:
            raise RuntimeError("project has no Host entry")
        argv = [sys.executable, "-B", str(host_entry), *[str(a) for a in self.spec.get("args", [])]]
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        plan = build_sandbox(
            argv,
            workspace=project.root,
            writable_dir=self.tmp_dir,
            allow_network=self.spec.get("network", "deny") == "allow",
            allow_workspace_write=self.spec.get("workspace", "ro") == "rw",
            read_paths=tuple(self.spec.get("read_paths", [])),
            write_paths=tuple(self.spec.get("write_paths", [])),
            allow_subprocess=self.spec.get("subprocess", "deny") == "allow",
        )
        self._pending_plan = plan
        self._pending_pass_fds = plan.pass_fds
        return list(plan.argv)

    def _child_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "KEEL_PROJECT_ROOT": str(self.spec["project_root"]),
                "KEEL_PROJECT_BUILD_DIR": str(self.spec.get("build_dir", "")),
                "KEEL_SERVICE_NAME": str(self.spec["name"]),
                "KEEL_SERVICE_HOST": "127.0.0.1",
                "KEEL_SERVICE_PORT": str(self.port),
                "TMPDIR": str(self.tmp_dir),
                "TEMP": str(self.tmp_dir),
                "TMP": str(self.tmp_dir),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return env

    def _pipe_reader(self, stream, name: str) -> None:
        try:
            while True:
                chunk = stream.read(512)
                if not chunk:
                    break
                self.log_writer.write(chunk)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    @staticmethod
    def _resolve_service_pid(wrapper_pid: int) -> int:
        """Resolve the actual Host pid when a sandbox wrapper (Linux bwrap) forks.

        bwrap keeps a parent process and runs COMMAND as its child; state/health
        contract reports the Host pid. On macOS sandbox-exec execs in place, so
        no child appears and the wrapper pid is already the Host pid.
        """
        children_path = Path(f"/proc/{wrapper_pid}/task/{wrapper_pid}/children")
        if not children_path.exists():
            return wrapper_pid
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            try:
                raw = children_path.read_text(encoding="utf-8").strip()
            except OSError:
                return wrapper_pid
            if raw:
                try:
                    return int(raw.split()[0])
                except ValueError:
                    return wrapper_pid
            time.sleep(0.01)
        return wrapper_pid

    def _state_pid(self) -> int | None:
        if self.service_pid is not None:
            return self.service_pid
        if self.child is not None:
            return self.child.pid
        return None

    def _launch_child(self) -> None:
        argv = self._build_argv()
        try:
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(self.spec["project_root"]),
                    env=self._child_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    close_fds=True,
                    pass_fds=self._pending_pass_fds,
                )
            finally:
                plan = self._pending_plan
                self._pending_plan = None
                self._pending_pass_fds = ()
                if plan is not None:
                    plan.close()
        except BaseException:
            raise
        self.child = proc
        self.wrapper_pid = proc.pid
        self.service_pid = self._resolve_service_pid(proc.pid)
        self.child_threads = []
        self.child_started_at = time.monotonic()
        self.next_mem_check = 0.0
        self.peak_rss_mb = None
        for stream, name in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
            if stream is None:
                continue
            thread = threading.Thread(
                target=self._pipe_reader,
                args=(stream, name),
                name=f"keel-service-log-{name}",
                daemon=True,
            )
            thread.start()
            self.child_threads.append(thread)
        self._start_watchdog(proc.pid)

    def _start_watchdog(self, child_pid: int) -> None:
        self._retire_watchdog()
        read_fd, write_fd = os.pipe()
        try:
            self._watchdog_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "keel.service._watchdog",
                    str(child_pid),
                    str(read_fd),
                    str(os.getpid()),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(read_fd,),
                close_fds=True,
                start_new_session=True,
                env=os.environ.copy(),
            )
            self._watchdog_fd = write_fd
        except Exception:
            self._watchdog_proc = None
            self._watchdog_fd = None
            try:
                os.close(write_fd)
            except OSError:
                pass
        finally:
            try:
                os.close(read_fd)
            except OSError:
                pass

    def _retire_watchdog(self) -> None:
        fd = self._watchdog_fd
        self._watchdog_fd = None
        if fd is not None:
            try:
                os.write(fd, b"q")
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        proc = self._watchdog_proc
        self._watchdog_proc = None
        if proc is not None:
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    @staticmethod
    def _process_rss_mb(pid: int) -> float | None:
        """Sum RSS (MiB) for a process and all of its descendants.

        On Linux the sandbox adds the bwrap parent process; monitoring only the
        wrapper would see ~2 MiB and miss the Host's real memory usage.
        """
        try:
            out = subprocess.check_output(
                ["ps", "-axo", "pid=,ppid=,rss="],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
            )
        except Exception:
            return None
        rows: dict[int, tuple[int, float]] = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            try:
                pid_i = int(parts[0])
                ppid_i = int(parts[1])
                rss = float(parts[2]) / 1024.0
            except ValueError:
                continue
            rows[pid_i] = (ppid_i, rss)
        if pid not in rows:
            return None
        children: dict[int, list[int]] = {}
        for child_pid, (parent_pid, _rss) in rows.items():
            children.setdefault(parent_pid, []).append(child_pid)
        total = 0.0
        stack = [pid]
        seen: set[int] = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            total += rows.get(current, (0, 0.0))[1]
            stack.extend(children.get(current, ()))
        return total

    def _join_log_threads(self) -> None:
        for thread in self.child_threads:
            thread.join(timeout=1.0)
        self.child_threads = []

    def _signal_child_group(self, sig: int) -> None:
        child = self.child
        if child is None:
            return
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                child.send_signal(sig)
            except Exception:
                pass

    def _terminate_child(self, *, force: bool = False) -> int | None:
        child = self.child
        if child is None:
            return self.last_exit_code
        if child.poll() is None:
            if force:
                self._signal_child_group(signal.SIGKILL)
                try:
                    child.wait(timeout=3.0)
                except Exception:
                    pass
            else:
                # Signal the real Host pid first so wrappers (bwrap) observe the
                # Host's graceful exit code instead of dying from SIGTERM first.
                target = self.service_pid or child.pid
                try:
                    os.kill(target, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except Exception:
                    self._signal_child_group(signal.SIGTERM)
                deadline = time.monotonic() + int(self.spec.get("graceful_timeout_ms", 3000)) / 1000.0
                while child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.03)
                if child.poll() is None:
                    self._signal_child_group(signal.SIGKILL)
                    try:
                        child.wait(timeout=3.0)
                    except Exception:
                        pass
        # Best-effort cleanup of any remaining descendants in the child group.
        self._signal_child_group(signal.SIGKILL)
        rc = child.returncode
        self.service_pid = None
        self._join_log_threads()
        return rc

    def _finish_limit_exceeded(self, kind: str, *, force: bool) -> int:
        rc = self._terminate_child(force=force)
        self.child = None
        self.last_exit_code = rc
        self._retire_watchdog()
        self._write_state(
            status="stopped",
            pid=None,
            exit_code=rc,
            stop_reason=f"limit_exceeded:{kind}",
        )
        return 0

    def run(self) -> int:
        self._install_signals()
        self._write_state(status="starting", pid=None, exit_code=None)
        try:
            self._launch_child()
        except Exception as exc:
            self._write_state(
                status="crashed",
                pid=None,
                exit_code=127,
                stop_reason=f"launch_failed: {type(exc).__name__}: {exc}",
            )
            self.log_writer.close()
            return 1

        assert self.child is not None
        if self.health_spec is None:
            self.phase = "running"
            self._write_state(status="running", pid=self._state_pid(), exit_code=None)
        else:
            self.phase = "starting"
            self.healthy_since = None
            self._write_state(status="starting", pid=self._state_pid(), exit_code=None)
        health_interval = max(0.05, int(self.spec.get("health_interval_ms", 300)) / 1000.0)
        # Give the Host a short startup window before the first probe and
        # require the first healthy observation to stay up briefly before
        # reporting ready; a process that exits right after binding is then
        # deterministically reported as crashed rather than ready.
        next_health = time.monotonic() + min(0.2, health_interval)
        try:
            while True:
                if self.stop_requested.is_set():
                    self._write_state(status="stopping", pid=self._state_pid(), exit_code=None)
                    rc = self._terminate_child()
                    self.last_exit_code = rc
                    self.child = None
                    self._retire_watchdog()
                    self._write_state(
                        status="stopped",
                        pid=None,
                        exit_code=rc,
                        stop_reason="requested",
                    )
                    return 0

                child = self.child
                if child is None:
                    break
                rc = child.poll()
                if rc is not None:
                    self.last_exit_code = rc
                    self._join_log_threads()
                    self.child = None
                    self.service_pid = None
                    self._retire_watchdog()
                    # Unexpected exit: perform bounded on-failure restart or record crash.
                    if (
                        self.spec.get("restart_policy", "never") == "on-failure"
                        and rc != 0
                        and self.restart_count < int(self.spec.get("max_restarts", 0))
                    ):
                        self.restart_count += 1
                        self.phase = "restarting"
                        self.healthy_since = None
                        self._write_state(
                            status="restarting",
                            pid=None,
                            exit_code=rc,
                            stop_reason="crashed_restarting",
                        )
                        time.sleep(0.05)
                        if self.stop_requested.is_set():
                            continue
                        try:
                            self._launch_child()
                        except Exception as exc:
                            self._write_state(
                                status="crashed",
                                pid=None,
                                exit_code=rc,
                                stop_reason=f"relaunch_failed: {type(exc).__name__}: {exc}",
                            )
                            return 1
                        assert self.child is not None
                        if self.health_spec is None:
                            self.phase = "running"
                            self._write_state(status="running", pid=self._state_pid(), exit_code=None)
                        else:
                            self._write_state(
                                status="restarting", pid=self._state_pid(), exit_code=None
                            )
                        next_health = time.monotonic() + min(0.2, health_interval)
                        continue
                    status = "crashed" if rc != 0 else "stopped"
                    reason = "crashed" if rc != 0 else "unexpected_exit"
                    # Cleanup any lingering descendants in the child's process group.
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except Exception:
                        pass
                    self._write_state(status=status, pid=None, exit_code=rc, stop_reason=reason)
                    return 0

                now = time.monotonic()
                if (
                    self.health_spec is not None
                    and self.phase != "running"
                    and self.healthy_since is not None
                    and now - self.healthy_since >= 0.18
                ):
                    self.phase = "running"
                    self._write_state(status="running", pid=self._state_pid(), exit_code=None)
                if self.wall_ms is not None and (now - self.child_started_at) * 1000.0 > self.wall_ms:
                    return self._finish_limit_exceeded("wall", force=False)
                if self.mem_mb is not None and now >= self.next_mem_check:
                    self.next_mem_check = now + 0.1
                    rss_mb = self._process_rss_mb(self.wrapper_pid or child.pid)
                    if rss_mb is not None:
                        if self.peak_rss_mb is None or rss_mb > self.peak_rss_mb:
                            self.peak_rss_mb = round(rss_mb, 2)
                        if rss_mb > float(self.mem_mb):
                            return self._finish_limit_exceeded("mem", force=True)
                if self.health_spec is not None and now >= next_health:
                    result = probe_health(self.health_spec, timeout_ms=min(800, int(self.spec.get("health_interval_ms", 300)) * 2))
                    self.health = {
                        "ok": result["ok"],
                        "healthy": result["healthy"],
                        "status": result["status"],
                        "type": result["type"],
                        "target": result["target"],
                        "latency_ms": result["latency_ms"],
                        "checked_at": result["checked_at"],
                        "error": result["error"],
                    }
                    if result["ok"]:
                        if self.healthy_since is None:
                            self.healthy_since = now
                    else:
                        self.healthy_since = None
                    status = "running" if self.phase == "running" else self.phase
                    self._write_state(status=status, pid=self._state_pid(), exit_code=None)
                    next_health = now + health_interval

                self.stop_requested.wait(timeout=0.04)
        except Exception as exc:  # pragma: no cover - defensive supervisor failure
            try:
                self._terminate_child()
            except Exception:
                pass
            self._write_state(
                status="crashed",
                pid=None,
                exit_code=1,
                stop_reason=f"supervisor_error: {type(exc).__name__}: {exc}",
            )
            return 1
        finally:
            self._retire_watchdog()
            self.log_writer.close()
        return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        return 2
    try:
        return _Supervisor(Path(args[0])).run()
    except Exception as exc:  # pragma: no cover - last resort
        print(f"keel service supervisor failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())