"""M1 S1 tests: policy defaults/validation and sandbox command construction."""

from __future__ import annotations

import unittest
from pathlib import Path

from keel.policy import Policy
from keel.sandbox import build_sandbox, macos_profile


class TestPolicy(unittest.TestCase):
    def test_defaults_match_architecture_policy(self):
        policy = Policy()
        self.assertEqual(policy.version, "default-v1")
        self.assertEqual(policy.network, "deny")
        self.assertEqual(policy.workspace, "ro")
        self.assertEqual(policy.wall_ms, 30000)
        self.assertEqual(policy.cpu_ms, 10000)
        self.assertEqual(policy.mem_mb, 512)
        self.assertEqual(policy.top_n, 5)

    def test_with_quota_overrides_only_given_fields(self):
        policy = Policy()
        changed = policy.with_quota(wall_ms=700)
        self.assertEqual(changed.wall_ms, 700)
        self.assertEqual(changed.cpu_ms, policy.cpu_ms)
        self.assertEqual(changed.mem_mb, policy.mem_mb)
        self.assertEqual(policy.wall_ms, 30000)  # immutable

        changed = policy.with_quota(cpu_ms=600, mem_mb=128)
        self.assertEqual(changed.wall_ms, policy.wall_ms)
        self.assertEqual(changed.cpu_ms, 600)
        self.assertEqual(changed.mem_mb, 128)

    def test_invalid_policy_values_are_rejected(self):
        with self.assertRaises(ValueError):
            Policy(wall_ms=0)
        with self.assertRaises(ValueError):
            Policy(cpu_ms=-1)
        with self.assertRaises(ValueError):
            Policy(mem_mb=0)
        with self.assertRaises(ValueError):
            Policy(top_n=0)
        with self.assertRaises(ValueError):
            Policy(network="allow")
        with self.assertRaises(ValueError):
            Policy(workspace="rw")
        with self.assertRaises(ValueError):
            Policy().with_quota(wall_ms=-5)

    def test_to_dict_matches_policy_shape(self):
        self.assertEqual(
            Policy().to_dict(),
            {
                "version": "default-v1",
                "network": "deny",
                "fs": {"workspace": "ro", "tmp": "rw"},
                "quota": {"wall_ms": 30000, "cpu_ms": 10000, "mem_mb": 512},
            },
        )


class TestSandbox(unittest.TestCase):
    def test_macos_profile_denies_by_default_and_network(self):
        profile = macos_profile(Path("/tmp/keel-run-abc"))
        self.assertIn("(version 1)", profile)
        self.assertIn("(deny default)", profile)
        self.assertIn("(deny network*)", profile)
        self.assertNotIn("(allow default)", profile)
        self.assertNotIn("(allow network", profile)

    def test_macos_profile_allows_reads_and_writes_only_to_run_tmp(self):
        run_tmp = Path("/tmp/keel-run-abc")
        profile = macos_profile(run_tmp)
        self.assertIn("(allow file-read*)", profile)
        self.assertIn(
            '(allow file-write* (subpath "/tmp/keel-run-abc") (literal "/dev/null"))',
            profile,
        )
        self.assertEqual(profile.count("(allow file-write*"), 1)
        self.assertIn("(allow process-exec)", profile)
        self.assertIn("(allow sysctl-read)", profile)

    def test_macos_profile_escapes_quotes_and_backslashes(self):
        profile = macos_profile(Path('/tmp/a"b\\c'))
        self.assertIn(r'(subpath "/tmp/a\"b\\c")', profile)

    def test_macos_build_uses_sandbox_exec_and_reports_partial(self):
        command = ["python", "-m", "keel._bootstrap", "script.py"]
        workspace = Path("/work")
        run_tmp = Path("/tmp/keel-run-abc")

        def which(name):
            return "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None

        plan = build_sandbox(
            command,
            workspace=workspace,
            writable_dir=run_tmp,
            platform="darwin",
            which=which,
        )
        self.assertEqual(plan.strength, "partial")
        self.assertEqual(plan.kind, "macos-sandbox-exec")
        self.assertIsNone(plan.warn)
        self.assertEqual(
            list(plan.argv),
            ["/usr/bin/sandbox-exec", "-p", macos_profile(run_tmp), *command],
        )
        # The workspace must never be granted write access.
        self.assertNotIn(str(workspace), plan.argv[2])

    def test_missing_sandbox_falls_back_to_none_with_warning(self):
        command = ["python", "-m", "keel._bootstrap", "script.py"]
        plan = build_sandbox(
            command,
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="darwin",
            which=lambda name: None,
        )
        self.assertEqual(plan.strength, "none")
        self.assertEqual(plan.kind, "none")
        self.assertEqual(list(plan.argv), command)
        self.assertIsNotNone(plan.warn)
        self.assertIn("sandbox", plan.warn.lower())

    def test_linux_uses_bwrap_as_full_sandbox(self):
        command = ["python", "-m", "keel._bootstrap", "script.py"]
        workspace = Path("/work")
        run_tmp = Path("/tmp/keel-run-abc")

        def which(name):
            return "/usr/bin/bwrap" if name == "bwrap" else None

        plan = build_sandbox(
            command,
            workspace=workspace,
            writable_dir=run_tmp,
            platform="linux",
            which=which,
        )
        self.assertEqual(plan.strength, "full")
        self.assertEqual(plan.kind, "linux-bwrap")
        self.assertIsNone(plan.warn)
        argv = list(plan.argv)
        self.assertEqual(argv[0], "/usr/bin/bwrap")
        self.assertIn("--unshare-net", argv)
        self.assertIn("--die-with-parent", argv)
        self.assertEqual(argv[-len(command):], command)

        ro = argv.index("--ro-bind")
        self.assertEqual(argv[ro + 1 : ro + 3], ["/", "/"])
        rw = argv.index("--bind")
        self.assertEqual(argv[rw + 1 : rw + 3], [str(run_tmp), str(run_tmp)])
        chdir = argv.index("--chdir")
        self.assertEqual(argv[chdir + 1], str(workspace))

    def test_linux_without_bwrap_falls_back_to_none(self):
        command = ["python", "script.py"]
        plan = build_sandbox(
            command,
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="linux",
            which=lambda name: None,
        )
        self.assertEqual(plan.strength, "none")
        self.assertIsNotNone(plan.warn)

    def test_unknown_platform_falls_back_to_none(self):
        plan = build_sandbox(
            ["python", "script.py"],
            workspace=Path("/work"),
            writable_dir=Path("/tmp/run"),
            platform="plan9",
            which=lambda name: "/usr/bin/sandbox-exec",
        )
        self.assertEqual(plan.strength, "none")
        self.assertIsNotNone(plan.warn)


if __name__ == "__main__":
    unittest.main()
