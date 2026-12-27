"""Parent-death watchdog for a Keel service Host process group.

The supervisor passes a pipe read end (inherited fd) and the Host process pid
(which is also its process-group id). The supervisor writes b"q" and closes
the pipe during a normal/terminal shutdown; if the supervisor dies abruptly
(SIGKILL/crash), the pipe reaches EOF and this watchdog kills the Host process
group so no orphan service survives.
"""

from __future__ import annotations

import os
import signal
import sys


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            os.kill(pgid, signal.SIGKILL)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        return 2
    target_pid = int(args[0])
    fd = int(args[1])
    # Parent pid in arg 2 is advisory/checksum for debugging; pipe EOF is the
    # authoritative signal because it cannot be missed during reparenting.
    try:
        while True:
            try:
                data = os.read(fd, 1)
            except InterruptedError:
                continue
            except OSError:
                data = b""
            if data == b"q":
                return 0
            if data == b"":
                _kill_group(target_pid)
                return 0
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
