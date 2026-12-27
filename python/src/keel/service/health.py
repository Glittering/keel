"""Health checks for managed long-running services (HTTP / TCP / command)."""

from __future__ import annotations

import socket
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any


def resolve_health_spec(spec: dict[str, Any] | None, port: int) -> dict[str, Any] | None:
    """Replace the `{port}` placeholder in a health check template."""

    if not spec:
        return None
    kind = spec.get("type")
    token = "{port}"
    port_text = str(port)
    if kind == "http":
        url = str(spec.get("url", "")).replace(token, port_text)
        return {"type": "http", "url": url}
    if kind == "tcp":
        address = str(spec.get("address", "")).replace(token, port_text)
        return {"type": "tcp", "address": address}
    if kind == "command":
        command = [str(part).replace(token, port_text) for part in spec.get("command", [])]
        return {"type": "command", "command": command}
    return None


def describe_health_spec(spec: dict[str, Any] | None) -> str:
    if not spec:
        return ""
    kind = spec.get("type")
    if kind == "http":
        return str(spec.get("url", ""))
    if kind == "tcp":
        return str(spec.get("address", ""))
    if kind == "command":
        return " ".join(str(part) for part in spec.get("command", []))
    return ""


def probe_health(spec: dict[str, Any] | None, *, timeout_ms: int = 1000) -> dict[str, Any]:
    """Run a single live health check and return a structured observation."""

    checked_at = time.time()
    if not spec:
        return {
            "ok": False,
            "healthy": False,
            "status": "unconfigured",
            "type": None,
            "target": "",
            "latency_ms": 0.0,
            "checked_at": checked_at,
            "error": "no health check configured",
        }
    spec = resolve_health_spec(spec, 0) or spec
    kind = spec.get("type")
    timeout_s = max(0.05, timeout_ms / 1000.0)
    started = time.monotonic()
    error: str | None = None
    ok = False
    target = describe_health_spec(spec)

    try:
        if kind == "http":
            url = str(spec.get("url", ""))
            target = url
            try:
                with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                    ok = 200 <= int(resp.status) < 300
                    if not ok:
                        error = f"HTTP {resp.status}"
            except urllib.error.HTTPError as exc:
                error = f"HTTP {exc.code}"
            except Exception as exc:  # URLError, TimeoutError, OSError
                error = f"{type(exc).__name__}: {exc}"
        elif kind == "tcp":
            address = str(spec.get("address", ""))
            target = address
            host, _, port_text = address.rpartition(":")
            if not host or not port_text.isdigit():
                error = f"invalid tcp address: {address}"
            else:
                try:
                    with socket.create_connection((host, int(port_text)), timeout=timeout_s):
                        ok = True
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
        elif kind == "command":
            command = [str(part) for part in spec.get("command", [])]
            if not command:
                error = "empty health command"
            else:
                try:
                    completed = subprocess.run(
                        command,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        stdin=subprocess.DEVNULL,
                        timeout=timeout_s,
                        check=False,
                    )
                    ok = completed.returncode == 0
                    if not ok:
                        error = f"exit code {completed.returncode}"
                except subprocess.TimeoutExpired:
                    error = "command timed out"
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
        else:
            error = f"unknown health check type: {kind}"
    except Exception as exc:  # pragma: no cover - defensive
        error = f"{type(exc).__name__}: {exc}"

    latency_ms = round((time.monotonic() - started) * 1000.0, 3)
    return {
        "ok": bool(ok),
        "healthy": bool(ok),
        "status": "healthy" if ok else "unhealthy",
        "type": kind,
        "target": target,
        "latency_ms": latency_ms,
        "checked_at": checked_at,
        "error": error,
    }