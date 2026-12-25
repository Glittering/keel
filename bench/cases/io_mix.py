"""Benchmark case: file I/O + float parsing + compiled sum hot loop."""

from pathlib import Path
import tempfile

N = 60000


def sum_parsed(xs):
    total = 0.0
    for x in xs:
        total += x
    return total


_root = Path(tempfile.gettempdir())
_data_path = _root / "keel_bench_io_mix.txt"
_lines = [f"{((i * 37) % 1000) / 10.0 - 50.0:.1f}" for i in range(N)]
_data_path.write_text("\n".join(_lines) + "\n", encoding="utf-8")
_xs = [float(line) for line in _data_path.read_text(encoding="utf-8").splitlines()]
DATA = (_xs,)

if __name__ == "__main__":
    total = sum_parsed(*DATA)
    _out_path = Path(tempfile.gettempdir()) / "keel_bench_io_mix.out"
    _out_path.write_text(f"{total:.6f}\n", encoding="utf-8")
    print(f"{total:.6f}")
