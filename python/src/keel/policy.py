"""Platform policy for Keel runs.

A Policy is platform/administrator configuration, not a contract written by
application developers. Defaults are deny-by-default with finite quotas.
"""

from __future__ import annotations

from dataclasses import dataclass, replace


def _require_positive(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")


@dataclass(frozen=True)
class Policy:
    version: str = "default-v1"
    network: str = "deny"
    workspace: str = "ro"
    wall_ms: int = 30000
    cpu_ms: int = 10000
    mem_mb: int = 512
    top_n: int = 5

    def __post_init__(self) -> None:
        if self.network != "deny":
            raise ValueError("M1 only supports network='deny'")
        if self.workspace != "ro":
            raise ValueError("M1 only supports workspace='ro' (read-only)")
        _require_positive("wall_ms", self.wall_ms)
        _require_positive("cpu_ms", self.cpu_ms)
        _require_positive("mem_mb", self.mem_mb)
        _require_positive("top_n", self.top_n)

    def with_quota(
        self,
        *,
        wall_ms: int | None = None,
        cpu_ms: int | None = None,
        mem_mb: int | None = None,
    ) -> "Policy":
        """Return a new Policy with admin quota overrides applied."""
        overrides = {}
        for name, value in (("wall_ms", wall_ms), ("cpu_ms", cpu_ms), ("mem_mb", mem_mb)):
            if value is not None:
                overrides[name] = value
        return replace(self, **overrides)

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "network": self.network,
            "fs": {"workspace": self.workspace, "tmp": "rw"},
            "quota": {
                "wall_ms": self.wall_ms,
                "cpu_ms": self.cpu_ms,
                "mem_mb": self.mem_mb,
            },
        }
