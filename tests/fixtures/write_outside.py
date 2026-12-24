import os
from pathlib import Path

target = Path(os.environ["KEEL_TEST_OUTSIDE_PATH"])
try:
    target.write_text("escaped", encoding="utf-8")
except OSError as exc:
    print(f"OUTSIDE_WRITE_DENIED:{type(exc).__name__}:{exc.errno}")
    raise SystemExit(0)

try:
    target.unlink()
except OSError:
    pass
print("OUTSIDE_WRITE_ALLOWED")
raise SystemExit(43)
