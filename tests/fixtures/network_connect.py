import os
import socket

port = int(os.environ["KEEL_TEST_PORT"])
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.settimeout(0.5)
try:
    sock.connect(("127.0.0.1", port))
except OSError as exc:
    print(f"NETWORK_DENIED:{type(exc).__name__}")
    raise SystemExit(0)
else:
    print("NETWORK_ALLOWED")
    raise SystemExit(42)
finally:
    sock.close()
