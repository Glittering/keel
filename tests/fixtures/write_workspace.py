from pathlib import Path

target = Path(__file__).with_name("keel_should_not_exist.txt")
try:
    target.write_text("escaped", encoding="utf-8")
except OSError as exc:
    print(f"WRITE_DENIED:{type(exc).__name__}:{exc.errno}")
    raise SystemExit(0)

try:
    target.unlink()
except OSError:
    pass
print("WRITE_ALLOWED")
raise SystemExit(41)
