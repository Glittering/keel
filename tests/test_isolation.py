"""M1 S2 tests: default sandbox rejects workspace writes and network access."""

from __future__ import annotations

import shutil
import socket
import tempfile
import unittest
from pathlib import Path

from tests.helpers import FIXTURES, denial_matches, read_records, run_keel


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.out = self.tmp / "out"
        self.env = {"KEEL_HOME": str(self.home), "KEEL_CACHE_DIR": str(self.tmp / "cache")}

    def test_workspace_write_is_denied(self):
        target = FIXTURES / "keel_should_not_exist.txt"
        if target.exists():
            target.unlink()
        self.addCleanup(lambda: target.unlink() if target.exists() else None)

        result = run_keel(
            ["run", "tests/fixtures/write_workspace.py", "--out", str(self.out)],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(denial_matches(result.stdout, "WRITE_DENIED"), result.stdout)
        self.assertNotIn("WRITE_ALLOWED", result.stdout)
        self.assertFalse(target.exists())

        rec = read_records(self.out)[0]
        self.assertIn(rec["sandbox"]["strength"], ("partial", "full"))
        self.assertEqual(rec["status"], "ok")

    def test_write_outside_workspace_is_denied(self):
        outside_dir = self.tmp / "outside"
        outside_dir.mkdir()
        target = outside_dir / "escape.txt"

        result = run_keel(
            ["run", "tests/fixtures/write_outside.py", "--out", str(self.out)],
            env_extra={
                **self.env,
                "KEEL_TEST_OUTSIDE_PATH": str(target),
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(denial_matches(result.stdout, "OUTSIDE_WRITE_DENIED"), result.stdout)
        self.assertNotIn("OUTSIDE_WRITE_ALLOWED", result.stdout)
        self.assertFalse(target.exists())

        rec = read_records(self.out)[0]
        self.assertIn(rec["sandbox"]["strength"], ("partial", "full"))
        self.assertEqual(rec["status"], "ok")

    def test_network_connect_is_denied(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(0.2)
        self.addCleanup(server.close)
        port = server.getsockname()[1]

        result = run_keel(
            ["run", "tests/fixtures/network_connect.py", "--out", str(self.out)],
            env_extra={**self.env, "KEEL_TEST_PORT": str(port)},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(denial_matches(result.stdout, "NETWORK_DENIED"), result.stdout)
        self.assertNotIn("NETWORK_ALLOWED", result.stdout)

        try:
            conn, _ = server.accept()
        except socket.timeout:
            pass
        else:
            conn.close()
            self.fail("sandbox allowed a network connection")

        rec = read_records(self.out)[0]
        self.assertIn(rec["sandbox"]["strength"], ("partial", "full"))
        self.assertEqual(rec["status"], "ok")


if __name__ == "__main__":
    unittest.main()
