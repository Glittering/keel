"""M7 workload: file I/O + float parsing + compiled batch sum."""

from pathlib import Path
import os
import tempfile

N = 60000
CALLS = 400


def sum_parsed(xs):
    total = 0.0
    for x in xs:
        total += x
    return total


_root = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
_data_path = _root / "keel_e2e_mixed_io.txt"
_lines = [f"{((i * 37) % 1000) / 10.0 - 50.0:.1f}" for i in range(N)]
_data_path.write_text("\n".join(_lines) + "\n", encoding="utf-8")
_xs = [float(line) for line in _data_path.read_text(encoding="utf-8").splitlines()]
DATA = (_xs,)

if __name__ == "__main__":
    xs = DATA[0]
    total = 0.0
    for _ in range(CALLS):
        total += sum_parsed(xs)
    print(f"RESULT {total:.1f}")
