"""M8 workload: multi-line numeric text I/O + clean/parse/aggregate (S5 target)."""

from pathlib import Path
import os
import tempfile

N = 50000
CALLS = 250


def clean_parse_sum(lines):
    total = 0.0
    for line in lines:
        text = line.strip()
        if text:
            total += float(text)
    return total


_ROOT = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
_DATA_PATH = _ROOT / "keel_e2e_io_batch.txt"
_LINES = [f" {((i * 37) % 1000) / 10.0 - 50.0:.1f} " for i in range(N)]
_DATA_PATH.write_text("\n".join(_LINES) + "\n\n", encoding="utf-8")
_lines = _DATA_PATH.read_text(encoding="utf-8").splitlines()
try:
    _DATA_PATH.unlink()
except OSError:
    pass
DATA = (_lines,)

if __name__ == "__main__":
    lines = DATA[0]
    total = 0.0
    for _ in range(CALLS):
        total += clean_parse_sum(lines)
    print(f"RESULT {total:.1f}")
