"""M13 Service Runtime: managed long-running services for Keel projects."""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess as _subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .errors import ServiceError
from .health import probe_health, resolve_health_spec
from .state import read_json, utc_now_iso, write_json_atomic

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_service_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name) or ".." in name:
        raise ServiceError(
            "service.invalid_name",
            f"服务名不合法：{name!r}（只允许字母/数字开头，后接字母、数字、点、下划线、短横线，最长 64）",
            hint="传入简单名称，例如 --name api",
        )
    return name


def service_dir(project_root: Path, name: str) -> Path:
    return project_root.resolve() / ".keel" / "services" / validate_service_name(name)


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _allocate_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _check_port_available(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # Allow binding across lingering TIME_WAIT sockets after a previous
        # instance stopped, while still rejecting an active listener.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            raise ServiceError(
                "service.port_conflict",
                f"端口 {port} 已被占用或无法监听：{exc}",
                hint="换一个端口，或省略 --port 让 Service Runtime 自动分配空闲端口",
            ) from exc


def _state_path(project_root: Path, name: str) -> Path:
    return service_dir(project_root, name) / "state.json"


def _spec_path(project_root: Path, name: str) -> Path:
    return service_dir(project_root, name) / "spec.json"


def get_state(project_root: str | Path, name: str | None = None) -> dict[str, Any] | None:
    root = Path(project_root).expanduser().resolve()
    if name is None:
        from ..project import discover_project

        name = discover_project(root).name
    path = _state_path(root, name)
    if not path.is_file():
        return None
    try:
        return read_json(path)
    except Exception:
        return None


def status_service(project_root: str | Path, name: str | None = None) -> dict[str, Any]:
    root = Path(project_root).expanduser().resolve()
    if name is None:
        from ..project import discover_project

        name = discover_project(root).name
    validate_service_name(name)
    state = get_state(root, name)
    if state is None:
        raise ServiceError(
            "service.not_found",
            f"服务 {name} 不存在（未找到 {_state_path(root, name)}）",
            hint=f"先运行 `keel service start {root} --name {name} ...`",
        )
    return state


def _log_tail(project_root: Path, name: str, lines: int = 20) -> str:
    try:
        return "\n".join(read_logs(project_root, name, lines=lines)["lines"])
    except Exception:
        return ""


def _wait_for_start(root: Path, name: str, spec: dict[str, Any], state_path: Path) -> dict[str, Any]:
    timeout_ms = int(spec.get("start_timeout_ms", 5000))
    deadline = time.monotonic() + timeout_ms / 1000.0
    health_configured = bool(spec.get("healthcheck"))
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        if state_path.is_file():
            try:
                state = read_json(state_path)
            except Exception:
                state = None
            if state is not None:
                last = state
                status = state.get("status")
                if status == "running":
                    if not health_configured:
                        return state
                    health = state.get("health") or {}
                    if health.get("status") == "healthy" or health.get("ok") is True:
                        return state
                elif status in ("crashed", "stopped", "failed"):
                    raise ServiceError(
                        "service.start_failed",
                        f"服务 {name} 启动失败：状态 {status}，退出码 {state.get('exit_code')}",
                        hint=f"查看日志：`keel service logs {root} --name {name}`；"
                        f"再按需检查端口/权限/启动参数",
                    )
        time.sleep(0.04)

    # Timeout: make a best effort to stop the supervisor/child we started.
    try:
        stop_service(root, name, timeout_ms=int(spec.get("graceful_timeout_ms", 3000)) + 1000)
    except Exception:
        pass
    raise ServiceError(
        "service.start_timeout",
        f"服务 {name} 在 {timeout_ms} ms 内未就绪（最后状态：{last.get('status') if last else '无'}）",
        hint=f"查看日志：`keel service logs {root} --name {name}`；或增大 --start-timeout-ms",
    )


def start_service(
    project_root: str | Path,
    *,
    name: str | None = None,
    port: int = 0,
    network: str = "deny",
    workspace: str = "ro",
    health_spec: dict[str, Any] | None = None,
    health_interval_ms: int = 300,
    start_timeout_ms: int = 5000,
    graceful_timeout_ms: int = 3000,
    restart_policy: str = "never",
    max_restarts: int = 0,
    log_max_bytes: int = 1_000_000,
    log_backups: int = 2,
    wall_ms: int | None = None,
    mem_mb: int | None = None,
    args: list[str] | None = None,
    wait_ready: bool = True,
    read_paths: list[str] | tuple[str, ...] = (),
    write_paths: list[str] | tuple[str, ...] = (),
    network_targets: list[str] | tuple[str, ...] = (),
    ports: list[int] | tuple[int, ...] = (),
    subprocess: str = "deny",
    dependency_sources: list[str] | tuple[str, ...] = ("local",),
) -> dict[str, Any]:
    from ..policy import Policy
    from ..project import build_project, discover_project

    root = Path(project_root).expanduser().resolve()
    project = discover_project(root)
    svc_name = validate_service_name(name if name is not None else project.name)
    build = build_project(root)
    if project.host_entry is None:
        raise ServiceError(
            "service.no_host",
            f"项目 {project.name} 没有 host.entry，不能作为长驻服务启动",
            hint="在 keel.json 中声明 host.entry，或只对含 Host 的项目使用 keel service",
        )
    if network not in ("deny", "allow"):
        raise ServiceError("service.invalid_option", f"network 只能是 deny 或 allow：{network!r}")
    if workspace not in ("ro", "rw"):
        raise ServiceError("service.invalid_option", f"workspace 只能是 ro 或 rw：{workspace!r}")
    if restart_policy not in ("never", "on-failure"):
        raise ServiceError(
            "service.invalid_option",
            f"restart_policy 只能是 never 或 on-failure：{restart_policy!r}",
        )
    try:
        capability_policy = Policy(
            network=network,
            workspace=workspace,
            read_paths=tuple(read_paths),
            write_paths=tuple(write_paths),
            network_targets=tuple(network_targets),
            ports=tuple(ports),
            subprocess=subprocess,
            dependency_sources=tuple(dependency_sources),
        )
    except ValueError as exc:
        raise ServiceError("service.invalid_option", f"能力配置不合法：{exc}") from exc
    capability_policy = capability_policy.with_permissions(
        network=network,
        workspace=workspace,
        read_paths=tuple(read_paths),
        write_paths=tuple(write_paths),
        network_targets=tuple(network_targets),
        ports=tuple(ports),
        subprocess=subprocess,
        dependency_sources=tuple(dependency_sources),
    )
    if capability_policy.network_targets and network != "allow":
        raise ServiceError(
            "service.invalid_option",
            "--network-target 需要同时显式 --network allow",
            hint="显式开放网络并列出允许目标，或去掉 --network-target",
        )
    if capability_policy.network_targets and health_spec:
        target_host: str | None = None
        kind = health_spec.get("type")
        if kind == "http":
            target_host = urllib.parse.urlparse(str(health_spec.get("url", ""))).hostname
        elif kind == "tcp":
            host_text = str(health_spec.get("address", ""))
            target_host = host_text.rsplit(":", 1)[0] or None
        if target_host:
            allowed_targets = set(capability_policy.network_targets)
            loopback = {"127.0.0.1", "localhost", "::1"}
            allowed = target_host in allowed_targets or (
                target_host in loopback and bool(allowed_targets & loopback)
            )
            if not allowed:
                raise ServiceError(
                    "service.network_target_not_allowed",
                    f"健康检查目标 {target_host} 不在允许网络目标白名单 {sorted(allowed_targets)} 中",
                    hint="在 --network-target 中加入该主机，或修改健康检查地址",
                )
    if int(max_restarts) < 0:
        raise ServiceError("service.invalid_option", "max_restarts 不能为负数")
    if int(log_max_bytes) < 128:
        raise ServiceError("service.invalid_option", "log_max_bytes 不能小于 128")
    if int(log_backups) < 0:
        raise ServiceError("service.invalid_option", "log_backups 不能为负数")
    if int(graceful_timeout_ms) < 1 or int(start_timeout_ms) < 1:
        raise ServiceError("service.invalid_option", "超时时间必须为正整数毫秒")
    if wall_ms is not None and int(wall_ms) <= 0:
        raise ServiceError("service.invalid_option", "wall_ms 必须为正整数毫秒（或省略表示不限制）")
    if mem_mb is not None and int(mem_mb) <= 0:
        raise ServiceError("service.invalid_option", "mem_mb 必须为正整数（或省略表示不限制）")

    svc_dir = service_dir(root, svc_name)
    state_path = svc_dir / "state.json"
    existing = get_state(root, svc_name)
    if existing and existing.get("status") in ("starting", "running", "restarting", "stopping"):
        if _pid_alive(existing.get("supervisor_pid")) or _pid_alive(existing.get("pid")):
            raise ServiceError(
                "service.already_running",
                f"服务 {svc_name} 已在运行（status={existing.get('status')}，pid={existing.get('pid')}）",
                hint=f"先 `keel service stop {root} --name {svc_name}`，或使用 restart",
            )

    requested_port = int(port or 0)
    if requested_port < 0 or requested_port > 65535:
        raise ServiceError("service.invalid_port", f"端口超出范围：{requested_port}")
    allowed_ports = list(capability_policy.ports)
    if allowed_ports:
        if requested_port == 0:
            allocated_port = 0
            for candidate in allowed_ports:
                try:
                    _check_port_available(candidate)
                except ServiceError:
                    continue
                allocated_port = candidate
                break
            if not allocated_port:
                raise ServiceError(
                    "service.port_conflict",
                    f"允许端口白名单 {allowed_ports} 均被占用或无法监听",
                    hint="释放白名单端口，或用 --allow-port 追加可用端口",
                )
        else:
            if requested_port not in allowed_ports:
                raise ServiceError(
                    "service.port_not_allowed",
                    f"端口 {requested_port} 不在允许端口白名单 {allowed_ports} 中",
                    hint="用 --allow-port 显式放行该端口，或改用白名单内端口",
                )
            _check_port_available(requested_port)
            allocated_port = requested_port
    elif requested_port == 0:
        allocated_port = _allocate_free_port()
    else:
        _check_port_available(requested_port)
        allocated_port = requested_port

    svc_dir.mkdir(parents=True, exist_ok=True)
    (svc_dir / "tmp").mkdir(parents=True, exist_ok=True)
    # Fresh start never inherits stale state from an earlier stopped/crashed run.
    try:
        state_path.unlink()
    except FileNotFoundError:
        pass

    spec: dict[str, Any] = {
        "schema": "keel.m13.service-spec.v1",
        "name": svc_name,
        "project_root": str(project.root),
        "build_dir": str(build.build_dir),
        "host_entry": str(project.host_entry),
        "args": [str(a) for a in (args or [])],
        "port_requested": requested_port,
        "port": allocated_port,
        "network": network,
        "workspace": workspace,
        "read_paths": list(capability_policy.read_paths or ()),
        "write_paths": list(capability_policy.write_paths or ()),
        "network_targets": list(capability_policy.network_targets or ()),
        "ports": list(capability_policy.ports or ()),
        "subprocess": capability_policy.subprocess,
        "dependency_sources": list(capability_policy.dependency_sources or ()),
        "healthcheck": health_spec,
        "health_interval_ms": int(health_interval_ms),
        "start_timeout_ms": int(start_timeout_ms),
        "graceful_timeout_ms": int(graceful_timeout_ms),
        "restart_policy": restart_policy,
        "max_restarts": int(max_restarts),
        "log_max_bytes": int(log_max_bytes),
        "log_backups": int(log_backups),
        "wall_ms": None if wall_ms is None else int(wall_ms),
        "mem_mb": None if mem_mb is None else int(mem_mb),
        "created_at": utc_now_iso(),
    }
    spec_path = svc_dir / "spec.json"
    write_json_atomic(spec_path, spec)

    env = os.environ.copy()
    python_src = str(Path(__file__).resolve().parents[2])
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = python_src + ((os.pathsep + existing_pythonpath) if existing_pythonpath else "")
    try:
        proc = _subprocess.Popen(
            [sys.executable, "-m", "keel.service._supervisor", str(spec_path)],
            cwd=str(project.root),
            env=env,
            stdin=_subprocess.DEVNULL,
            stdout=_subprocess.DEVNULL,
            stderr=_subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        raise ServiceError(
            "service.start_failed",
            f"无法启动 Service Runtime 监督进程：{exc}",
            hint="检查 Python 环境与 PYTHONPATH 是否可用",
        ) from exc

    if not wait_ready:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            state = get_state(root, svc_name)
            if state is not None and state.get("supervisor_pid") == proc.pid:
                return state
            time.sleep(0.03)
        raise ServiceError("service.start_failed", f"服务 {svc_name} 监督进程未写入状态")

    try:
        state = _wait_for_start(root, svc_name, spec, state_path)
    except ServiceError as exc:
        if exc.code == "service.start_failed":
            tail = _log_tail(root, svc_name, lines=10)
            if tail:
                exc.hint = (exc.hint + "；日志末尾：" + tail.replace("\n", " | "))[:1200]
        raise
    return state


def stop_service(
    project_root: str | Path,
    name: str | None = None,
    *,
    timeout_ms: int | None = None,
) -> dict[str, Any]:
    root = Path(project_root).expanduser().resolve()
    if name is None:
        from ..project import discover_project

        name = discover_project(root).name
    validate_service_name(name)
    state = get_state(root, name)
    if state is None:
        raise ServiceError(
            "service.not_found",
            f"服务 {name} 不存在",
            hint=f"用 `keel service status {root} --name {name}` 查看可用服务",
        )
    status = state.get("status")
    supervisor_pid = state.get("supervisor_pid")
    if status in ("stopped", "crashed") and not _pid_alive(supervisor_pid):
        return state
    wait_ms = int(
        timeout_ms
        if timeout_ms is not None
        else int(state.get("graceful_timeout_ms", 3000)) + 3000
    )
    if _pid_alive(supervisor_pid):
        try:
            os.kill(int(supervisor_pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as exc:
            raise ServiceError(
                "service.stop_failed",
                f"无法向服务 {name} 监督进程 {supervisor_pid} 发送停止信号：{exc}",
            ) from exc
    deadline = time.monotonic() + max(0.1, wait_ms / 1000.0)
    latest = state
    while time.monotonic() < deadline:
        current = get_state(root, name) or latest
        latest = current
        sup_alive = _pid_alive(current.get("supervisor_pid"))
        child_alive = _pid_alive(current.get("pid"))
        if current.get("status") in ("stopped", "crashed") and not sup_alive:
            return current
        if not sup_alive and not child_alive:
            if current.get("status") in ("stopped", "crashed"):
                return current
            # Supervisor was killed without writing terminal state; no service
            # process remains (watchdog already reaped it). Recover state cleanly.
            recovered = dict(current)
            recovered.update(
                {
                    "status": "stopped",
                    "pid": None,
                    "exit_code": -9,
                    "stop_reason": "supervisor_lost",
                    "updated_at": utc_now_iso(),
                }
            )
            write_json_atomic(_state_path(root, name), recovered)
            return recovered
        time.sleep(0.03)

    # Forced fallback: terminate child process group and supervisor.
    child_pid = latest.get("pid")
    if isinstance(child_pid, int) and child_pid > 0:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(child_pid, sig)
            except Exception:
                try:
                    os.kill(child_pid, sig)
                except Exception:
                    pass
            time.sleep(0.05)
    if _pid_alive(latest.get("supervisor_pid")):
        try:
            os.kill(int(latest["supervisor_pid"]), signal.SIGKILL)
        except Exception:
            pass
    fallback = dict(latest)
    fallback.update(
        {
            "status": "stopped",
            "exit_code": -9,
            "stop_reason": "forced_by_stop_command",
            "updated_at": utc_now_iso(),
        }
    )
    write_json_atomic(_state_path(root, name), fallback)
    return fallback


def restart_service(project_root: str | Path, name: str | None = None) -> dict[str, Any]:
    root = Path(project_root).expanduser().resolve()
    if name is None:
        from ..project import discover_project

        name = discover_project(root).name
    validate_service_name(name)
    spec_path = _spec_path(root, name)
    state_path = _state_path(root, name)
    if not spec_path.is_file() and not state_path.is_file():
        raise ServiceError(
            "service.not_found",
            f"服务 {name} 不存在，无法 restart",
            hint=f"先运行 `keel service start {root} --name {name} ...`",
        )
    if not spec_path.is_file():
        raise ServiceError(
            "service.not_found",
            f"服务 {name} 缺少配置记录 {spec_path}，无法 restart",
            hint="重新运行 `keel service start`",
        )
    spec = read_json(spec_path)
    if get_state(root, name) is not None:
        stop_service(root, name)
    return start_service(
        root,
        name=name,
        port=int(spec.get("port_requested", 0)),
        network=str(spec.get("network", "deny")),
        workspace=str(spec.get("workspace", "ro")),
        health_spec=spec.get("healthcheck"),
        health_interval_ms=int(spec.get("health_interval_ms", 300)),
        start_timeout_ms=int(spec.get("start_timeout_ms", 5000)),
        graceful_timeout_ms=int(spec.get("graceful_timeout_ms", 3000)),
        restart_policy=str(spec.get("restart_policy", "never")),
        max_restarts=int(spec.get("max_restarts", 0)),
        log_max_bytes=int(spec.get("log_max_bytes", 1_000_000)),
        log_backups=int(spec.get("log_backups", 2)),
        wall_ms=spec.get("wall_ms"),
        mem_mb=spec.get("mem_mb"),
        args=list(spec.get("args", [])),
        read_paths=list(spec.get("read_paths", [])),
        write_paths=list(spec.get("write_paths", [])),
        network_targets=list(spec.get("network_targets", [])),
        ports=list(spec.get("ports", [])),
        subprocess=str(spec.get("subprocess", "deny")),
        dependency_sources=list(spec.get("dependency_sources", ["local"])),
    )


def read_logs(project_root: str | Path, name: str | None = None, *, lines: int = 100) -> dict[str, Any]:
    root = Path(project_root).expanduser().resolve()
    if name is None:
        from ..project import discover_project

        name = discover_project(root).name
    validate_service_name(name)
    state = get_state(root, name)
    if state is None:
        raise ServiceError(
            "service.not_found",
            f"服务 {name} 不存在（无日志）",
            hint=f"用 `keel service status {root} --name {name}` 查看服务",
        )
    svc_dir = service_dir(root, name)
    log_path = svc_dir / "service.log"
    backups: list[tuple[int, Path]] = []
    for path in svc_dir.glob("service.log.*"):
        suffix = path.name.rsplit(".", 1)[-1]
        if suffix.isdigit():
            backups.append((int(suffix), path))
    ordered = [path for _, path in sorted(backups, key=lambda item: item[0], reverse=True)]
    ordered.append(log_path)
    collected: list[str] = []
    for path in ordered:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if text:
            collected.extend(text.splitlines())
    tail = collected[-lines:] if lines > 0 else []
    return {"name": name, "lines": tail, "log_path": str(log_path)}


def health_service(project_root: str | Path, name: str | None = None, *, timeout_ms: int = 1000) -> dict[str, Any]:
    root = Path(project_root).expanduser().resolve()
    state = status_service(root, name)
    spec = state.get("healthcheck")
    if not spec:
        raise ServiceError(
            "service.no_healthcheck",
            f"服务 {state.get('name')} 未配置健康检查",
            hint="启动时使用 --health-url、--health-tcp 或 --health-command",
        )
    result = probe_health(spec, timeout_ms=timeout_ms)
    result["name"] = state.get("name")
    result["service_status"] = state.get("status")
    result["pid"] = state.get("pid")
    result["port"] = state.get("port")
    return result


def resolve_config_health(spec: dict[str, Any] | None, port: int) -> dict[str, Any] | None:
    return resolve_health_spec(spec, port)