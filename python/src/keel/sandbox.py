"""Sandbox command construction for Keel.

M1 capabilities:
- macOS: `sandbox-exec` with a default-deny SBPL profile (strength: partial).
- Linux: `bwrap` with no network, read-only root/workspace and one writable
  directory (strength: full; requires a working bubblewrap installation).
- Otherwise: no sandbox (strength: none) with an explicit warning.

The runtime never silently claims isolation it does not have.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Callable, Iterable, Sequence


class SandboxPlan:
    __slots__ = ("strength", "kind", "argv", "warn")

    def __init__(
        self,
        strength: str,
        kind: str,
        argv: tuple[str, ...],
        warn: str | None = None,
    ) -> None:
        object.__setattr__(self, "strength", strength)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "argv", argv)
        object.__setattr__(self, "warn", warn)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("SandboxPlan is immutable")


def _sbpl_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def macos_profile(writable_dir: Path | str) -> str:
    """SBPL profile: no network, reads allowed, writes only to run tmp + /dev/null."""
    tmp = _sbpl_quote(str(writable_dir))
    return "\n".join(
        [
            "(version 1)",
            "(deny default)",
            "(deny network*)",
            "(allow process-exec)",
            "(allow process-fork)",
            "(allow file-read*)",
            f'(allow file-write* (subpath {tmp}) (literal "/dev/null"))',
            "(allow sysctl-read)",
            "(allow mach-lookup)",
        ]
    )


def _no_sandbox(
    command: Sequence[str], platform: str, which: Callable[[str], str | None]
) -> SandboxPlan:
    if platform == "darwin":
        detail = "sandbox-exec not found"
    elif platform.startswith("linux"):
        detail = "bwrap not found"
    else:
        detail = f"unsupported platform {platform!r}"
    warn = (
        f"no sandbox backend available ({detail}); "
        "running with sandbox strength none (observation only, not strong isolation)"
    )
    return SandboxPlan(strength="none", kind="none", argv=tuple(command), warn=warn)


def build_sandbox(
    command: Iterable[str],
    *,
    workspace: Path,
    writable_dir: Path,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> SandboxPlan:
    cmd = list(command)
    plat = platform if platform is not None else sys.platform

    if plat == "darwin":
        exe = which("sandbox-exec")
        if exe:
            profile = macos_profile(writable_dir)
            return SandboxPlan(
                strength="partial",
                kind="macos-sandbox-exec",
                argv=(exe, "-p", profile, *cmd),
                warn=None,
            )
        return _no_sandbox(cmd, plat, which)

    if plat.startswith("linux"):
        exe = which("bwrap")
        if exe:
            argv = (
                exe,
                "--die-with-parent",
                "--unshare-net",
                "--ro-bind",
                "/",
                "/",
                "--bind",
                str(writable_dir),
                str(writable_dir),
                "--chdir",
                str(workspace),
                "--",
                *cmd,
            )
            return SandboxPlan(
                strength="full",
                kind="linux-bwrap",
                argv=argv,
                warn=None,
            )
        return _no_sandbox(cmd, plat, which)

    return _no_sandbox(cmd, plat, which)
