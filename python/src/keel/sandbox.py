"""Sandbox command construction for Keel.

M1 capabilities:
- macOS: `sandbox-exec` with a default-deny SBPL profile (strength: partial).
- Linux: `bwrap` with no network, read-only root/workspace and one writable
  directory (strength: full; requires a working bubblewrap installation).
- Otherwise: no sandbox (strength: none) with an explicit warning.

M13-P4.2 adds optional capability-scoped profiles:
- read_paths not None: on macOS, keeps a broad `(allow file-read*)` base
  (sandbox-exec crashes on filtered allow file-read* rules here), denies the
  workspace parent tree, then re-allows exact capability roots (runtime roots
  + workspace + writable_dir + caller read paths); this is NOT a complete
  filesystem whitelist -- paths outside the denied parent tree remain broadly
  readable, as documented in docs/M13_PHASE4_RESULT.md;
- write_paths: extra writable paths beyond writable_dir/optional workspace;
- allow_subprocess=False: macOS `(deny process-fork)` while keeping the
  initial `(allow process-exec)` needed to start the interpreter;
- network targets and listen-port whitelists are NOT kernel-filtered by
  macOS sandbox-exec; they are enforced by runtime admission in the Service
  Runtime (documented limitation, no equivalent-isolation claim).
- Linux bwrap restricted-root capability mode is constructed in tests but
  has not been validated on a real Linux machine in this environment.

The runtime never silently claims isolation it does not have.
"""

from __future__ import annotations

import platform as _machine_platform
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Iterable, Sequence


class SandboxPlan:
    __slots__ = ("strength", "kind", "argv", "warn", "pass_fds", "_fd_file")

    def __init__(
        self,
        strength: str,
        kind: str,
        argv: tuple[str, ...],
        warn: str | None = None,
        *,
        pass_fds: tuple[int, ...] = (),
        fd_file: object | None = None,
    ) -> None:
        object.__setattr__(self, "strength", strength)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "argv", argv)
        object.__setattr__(self, "warn", warn)
        object.__setattr__(self, "pass_fds", tuple(pass_fds))
        object.__setattr__(self, "_fd_file", fd_file)

    def close(self) -> None:
        """Release any auxiliary fd/file held for the next sandbox launch."""
        fh = getattr(self, "_fd_file", None)
        if fh is not None:
            object.__setattr__(self, "_fd_file", None)
            object.__setattr__(self, "pass_fds", ())
            try:
                fh.close()
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("SandboxPlan is immutable")


# syscall numbers for bind(2) on Linux architectures Keel targets.
_BIND_SYSCALL_NUMBERS = {
    "x86_64": 49,
    "amd64": 49,
    "aarch64": 200,
    "arm64": 200,
    "i386": 361,
    "i686": 361,
    "armv7l": 282,
    "ppc64le": 327,
    "s390x": 362,
    "riscv64": 200,
}
_BIND_DENY_BPF_CACHE: dict[str, bytes | None] = {}


def _linux_bind_deny_bpf() -> bytes | None:
    """Return a cBPF program that rejects bind(2) with EACCES.

    Linux network namespaces isolate sockets but still allow a process to
    bind its private loopback; the default policy (like macOS sandbox-exec)
    must reject listener binding itself so Host apps fail fast with EACCES.
    """
    machine = _machine_platform.machine().lower()
    if machine in _BIND_DENY_BPF_CACHE:
        return _BIND_DENY_BPF_CACHE[machine]
    nr = _BIND_SYSCALL_NUMBERS.get(machine)
    if nr is None:
        _BIND_DENY_BPF_CACHE[machine] = None
        return None
    # struct sock_filter { u16 code; u8 jt; u8 jf; u32 k; }
    insns = (
        (0x20, 0, 0, 0),  # BPF_LD | BPF_W | BPF_ABS: seccomp_data.nr
        (0x15, 0, 1, nr),  # BPF_JMP | BPF_JEQ | BPF_K: if nr == bind
        (0x06, 0, 0, 0x00050000 | 13),  # SECCOMP_RET_ERRNO | EACCES
        (0x06, 0, 0, 0x7FFF0000),  # SECCOMP_RET_ALLOW
    )
    data = b"".join(struct.pack("<HBBI", *insn) for insn in insns)
    _BIND_DENY_BPF_CACHE[machine] = data
    return data


def _open_bind_deny_seccomp() -> tuple[int, object] | None:
    data = _linux_bind_deny_bpf()
    if data is None:
        return None
    fh = tempfile.TemporaryFile(prefix="keel-seccomp-")
    fh.write(data)
    fh.flush()
    fh.seek(0)
    return fh.fileno(), fh


def _sbpl_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _add_path(seen: set[str], out: list[str], value: Path | str) -> None:
    text = str(value)
    if not text:
        return
    if text not in seen:
        seen.add(text)
        out.append(text)


def _runtime_read_roots() -> list[str]:
    """Read roots needed for the Python runtime/dyld/stdlib to start.

    Deliberately does NOT include `/tmp` or `/var/folders` parents; caller
    writable_dir is added explicitly elsewhere.
    """
    candidates: list[Path | str] = [
        sys.prefix,
        sys.base_prefix,
        sys.exec_prefix,
        sys.base_exec_prefix,
        Path(sys.executable).resolve().parent,
        Path(sys.executable).parent,
        "/usr",
        "/bin",
        "/sbin",
        "/System",
        "/Library",
        "/private/etc",
        "/etc",
        "/dev",
        "/opt/homebrew",
        "/usr/local",
        "/lib",
        "/lib64",
        "/proc",
        # Keel's own package root (editable/source install); runtime code is
        # read-only input needed to start `python -m keel...` inside sandbox.
        Path(__file__).resolve().parents[2],
    ]
    seen: set[str] = set()
    roots: list[str] = []
    for candidate in candidates:
        path = Path(candidate)
        # Only bind paths that exist: Linux bwrap ro-bind fails on missing
        # sources (e.g. macOS-only /System and /Library on Linux).
        try:
            if not path.exists():
                continue
        except OSError:
            continue
        _add_path(seen, roots, path)
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        _add_path(seen, roots, resolved)
    return roots


def _resolve_capability_paths(
    workspace: Path | str,
    writable_dir: Path | str,
    read_paths: Iterable[Path | str] | None,
    write_paths: Iterable[Path | str] = (),
    *,
    allow_workspace_write: bool = False,
) -> tuple[list[str], list[str]]:
    workspace_path = Path(workspace)
    writable_path = Path(writable_dir)
    seen_read: set[str] = set()
    reads: list[str] = []
    if read_paths is not None:
        for root in _runtime_read_roots():
            _add_path(seen_read, reads, root)
        for base in (workspace, writable_dir):
            path = Path(base)
            _add_path(seen_read, reads, path)
            try:
                _add_path(seen_read, reads, path.resolve())
            except OSError:
                pass
        for item in read_paths:
            path = Path(item)
            if not path.is_absolute():
                path = workspace_path / path
            _add_path(seen_read, reads, path)
            try:
                _add_path(seen_read, reads, path.resolve())
            except OSError:
                pass

    seen_write: set[str] = set()
    writes: list[str] = []
    _add_path(seen_write, writes, writable_dir)
    try:
        _add_path(seen_write, writes, writable_path.resolve())
    except OSError:
        pass
    if allow_workspace_write:
        _add_path(seen_write, writes, workspace)
        try:
            _add_path(seen_write, writes, workspace_path.resolve())
        except OSError:
            pass
    for item in write_paths:
        path = Path(item)
        if not path.is_absolute():
            path = workspace_path / path
        _add_path(seen_write, writes, path)
        try:
            _add_path(seen_write, writes, path.resolve())
        except OSError:
            pass
    return reads, writes


def macos_profile(
    writable_dir: Path | str,
    *,
    allow_network: bool = False,
    extra_writable: Iterable[Path | str] = (),
    read_paths: Iterable[Path | str] | None = None,
    write_paths: Iterable[Path | str] = (),
    read_deny_roots: Iterable[Path | str] = (),
    allow_subprocess: bool = True,
) -> str:
    """SBPL profile.

    Legacy default (read_paths=None, allow_subprocess=True) matches the M1
    profile shape exactly: default deny, broad reads, writes only to
    writable_dir/extra + /dev/null, process exec/fork allowed.
    """
    write_seen: set[str] = set()
    write_targets: list[str] = []
    _add_path(write_seen, write_targets, writable_dir)
    for path in extra_writable:
        if str(path) != str(writable_dir):
            _add_path(write_seen, write_targets, path)
    for path in write_paths:
        _add_path(write_seen, write_targets, path)
    write_rules = "".join(f" (subpath {_sbpl_quote(str(p))})" for p in write_targets)

    network_rule = "(allow network*)" if allow_network else "(deny network*)"
    process_lines = ["(allow process-exec)"]
    process_lines.append("(allow process-fork)" if allow_subprocess else "(deny process-fork)")

    if read_paths is None:
        read_lines = ["(allow file-read*)"]
    else:
        seen: set[str] = set()
        roots: list[str] = []
        for path in read_paths:
            _add_path(seen, roots, path)
        for path in write_targets:
            _add_path(seen, roots, path)
        # macOS sandbox-exec on this platform crashes on filtered allow
        # file-read* rules (SIGABRT), so restricted mode keeps a broad read
        # base, denies the workspace parent directory, then re-allows the
        # exact capability roots (later allow wins for these paths).
        read_lines = ["(allow file-read*)"]
        deny_seen: set[str] = set()
        for path in read_deny_roots:
            root_text = str(path)
            if root_text and root_text != "/" and root_text not in deny_seen:
                deny_seen.add(root_text)
                read_lines.append(f"(deny file-read* (subpath {_sbpl_quote(root_text)}))")
        # Path traversal needs metadata access to denied ancestor directories;
        # without it Python's startup realpath() of runtime roots below a
        # denied parent fails with EPERM even when the root itself is allowed.
        metadata_seen: set[str] = set()
        for root in roots:
            root_path = Path(root)
            for deny_root in deny_seen:
                deny_path = Path(deny_root)
                if deny_path not in root_path.parents:
                    continue
                current = root_path.parent
                while current != deny_path.parent:
                    text = str(current)
                    if text not in metadata_seen:
                        metadata_seen.add(text)
                        read_lines.append(
                            f"(allow file-read-metadata (literal {_sbpl_quote(text)}))"
                        )
                    if current == deny_path:
                        break
                    current = current.parent
        for root in roots:
            read_lines.append(f"(allow file-read* (subpath {_sbpl_quote(root)}))")
        read_lines.append('(allow file-read* (literal "/dev/null"))')

    return "\n".join(
        [
            "(version 1)",
            "(deny default)",
            network_rule,
            *process_lines,
            *read_lines,
            f'(allow file-write*{write_rules} (literal "/dev/null"))',
            "(allow sysctl-read)",
            "(allow mach-lookup)",
        ]
    )


_LINUX_BWRAP_PROBE_CACHE: dict[str, tuple[bool, str]] = {}


def _probe_linux_bwrap(exe: str) -> tuple[bool, str]:
    """Return (usable, detail) for a bwrap binary.

    Ubuntu 24.04 ships bwrap but restricts unprivileged user namespaces via
    AppArmor by default, so `which("bwrap")` alone is not proof that sandboxing
    works.  Probe a minimal network-unshared invocation once per executable.
    """
    cached = _LINUX_BWRAP_PROBE_CACHE.get(exe)
    if cached is not None:
        return cached
    true_bin = "/bin/true" if Path("/bin/true").exists() else "/usr/bin/true"
    probe = [exe, "--die-with-parent", "--unshare-net", "--ro-bind", "/", "/", "--", true_bin]
    try:
        result = subprocess.run(
            probe,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        outcome = (False, f"{type(exc).__name__}: {exc}")
    else:
        if result.returncode == 0:
            outcome = (True, "")
        else:
            lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
            detail = lines[-1] if lines else f"exit code {result.returncode}"
            outcome = (False, detail)
    _LINUX_BWRAP_PROBE_CACHE[exe] = outcome
    return outcome


def _no_sandbox(
    command: Sequence[str],
    platform: str,
    which: Callable[[str], str | None],
    *,
    detail_override: str | None = None,
) -> SandboxPlan:
    if detail_override is not None:
        detail = detail_override
    elif platform == "darwin":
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
    allow_network: bool = False,
    allow_workspace_write: bool = False,
    read_paths: Iterable[Path | str] | None = None,
    write_paths: Iterable[Path | str] = (),
    allow_subprocess: bool = True,
    bwrap_probe: Callable[[str], tuple[bool, str]] | None = None,
) -> SandboxPlan:
    cmd = list(command)
    plat = platform if platform is not None else sys.platform

    if plat == "darwin":
        exe = which("sandbox-exec")
        if exe:
            reads, writes = _resolve_capability_paths(
                workspace,
                writable_dir,
                read_paths,
                write_paths,
                allow_workspace_write=allow_workspace_write,
            )
            deny_roots: list[str] = []
            resolved_workspace = Path(workspace).resolve()
            for parent in (Path(workspace).parent, resolved_workspace.parent):
                text = str(parent)
                if text and text != "/" and text not in deny_roots:
                    deny_roots.append(text)
            profile = macos_profile(
                writable_dir,
                allow_network=allow_network,
                extra_writable=(workspace,) if allow_workspace_write else (),
                read_paths=reads if read_paths is not None else None,
                write_paths=writes if (write_paths or allow_workspace_write or read_paths is not None) else (),
                read_deny_roots=deny_roots if read_paths is not None else (),
                allow_subprocess=allow_subprocess,
            )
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
            probe = bwrap_probe
            if probe is None and which is shutil.which:
                probe = _probe_linux_bwrap
            if probe is not None:
                usable, detail = probe(exe)
                if not usable:
                    return _no_sandbox(
                        cmd,
                        plat,
                        which,
                        detail_override=f"bwrap unusable: {detail}",
                    )
            seccomp = _open_bind_deny_seccomp() if not allow_network else None
            seccomp_fd = seccomp[0] if seccomp else None
            seccomp_file = seccomp[1] if seccomp else None
            pass_fds = (seccomp_fd,) if seccomp_fd is not None else ()

            if read_paths is None:
                argv_list: list[str] = [exe, "--die-with-parent"]
                if not allow_network:
                    argv_list.append("--unshare-net")
                    if seccomp_fd is not None:
                        argv_list.extend(["--seccomp", str(seccomp_fd)])
                argv_list.extend(
                    [
                        "--ro-bind",
                        "/",
                        "/",
                        "--bind",
                        str(writable_dir),
                        str(writable_dir),
                    ]
                )
                if allow_workspace_write and str(workspace) != str(writable_dir):
                    argv_list.extend(["--bind", str(workspace), str(workspace)])
                if write_paths:
                    for path in write_paths:
                        if Path(path).exists():
                            argv_list.extend(["--bind", str(path), str(path)])
                argv_list.extend(["--chdir", str(workspace), "--", *cmd])
                return SandboxPlan(
                    strength="full",
                    kind="linux-bwrap",
                    argv=tuple(argv_list),
                    warn=None,
                    pass_fds=pass_fds,
                    fd_file=seccomp_file,
                )

            reads, writes = _resolve_capability_paths(
                workspace,
                writable_dir,
                read_paths,
                write_paths,
                allow_workspace_write=allow_workspace_write,
            )
            argv_list = [exe, "--die-with-parent"]
            if not allow_network:
                argv_list.append("--unshare-net")
                if seccomp_fd is not None:
                    argv_list.extend(["--seccomp", str(seccomp_fd)])
            argv_list.extend(["--tmpfs", "/"])
            for root in reads:
                if root in ("/proc", "/dev", "/sys"):
                    continue
                # bwrap rejects ro-bind sources that do not exist (e.g. an
                # as-yet-uncreated cache/AOT directory or a file path root).
                if not Path(root).exists():
                    continue
                argv_list.extend(["--ro-bind", root, root])
            for path in writes:
                if not Path(path).exists():
                    continue
                argv_list.extend(["--bind", path, path])
            argv_list.extend(["--proc", "/proc", "--dev", "/dev"])
            argv_list.extend(["--chdir", str(workspace), "--", *cmd])
            return SandboxPlan(
                strength="full",
                kind="linux-bwrap",
                argv=tuple(argv_list),
                warn=(
                    None
                    if allow_subprocess
                    else "linux bwrap: subprocess deny is not kernel-enforced (untested platform)"
                ),
                pass_fds=pass_fds,
                fd_file=seccomp_file,
            )
        return _no_sandbox(cmd, plat, which)

    return _no_sandbox(cmd, plat, which)