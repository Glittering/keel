"""Platform policy for Keel runs.

A Policy is platform/administrator configuration, not a contract written by
application developers. Defaults are deny-by-default with finite quotas.
"""

from __future__ import annotations


def _require_positive(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")


class Policy:
    __slots__ = ("version", "network", "workspace", "wall_ms", "cpu_ms", "mem_mb", "top_n")

    def __init__(
        self,
        version: str = "default-v1",
        network: str = "deny",
        workspace: str = "ro",
        wall_ms: int = 30000,
        cpu_ms: int = 10000,
        mem_mb: int = 512,
        top_n: int = 5,
    ) -> None:
        if network != "deny":
            raise ValueError("M1 only supports network='deny'")
        if workspace != "ro":
            raise ValueError("M1 only supports workspace='ro' (read-only)")
        _require_positive("wall_ms", wall_ms)
        _require_positive("cpu_ms", cpu_ms)
        _require_positive("mem_mb", mem_mb)
        _require_positive("top_n", top_n)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "network", network)
        object.__setattr__(self, "workspace", workspace)
        object.__setattr__(self, "wall_ms", wall_ms)
        object.__setattr__(self, "cpu_ms", cpu_ms)
        object.__setattr__(self, "mem_mb", mem_mb)
        object.__setattr__(self, "top_n", top_n)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Policy is immutable")

    def __repr__(self) -> str:
        return (
            "Policy("
            f"version={self.version!r}, network={self.network!r}, workspace={self.workspace!r}, "
            f"wall_ms={self.wall_ms!r}, cpu_ms={self.cpu_ms!r}, mem_mb={self.mem_mb!r}, top_n={self.top_n!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Policy):
            return NotImplemented
        return all(
            getattr(self, name) == getattr(other, name) for name in self.__slots__
        )

    def __hash__(self) -> int:
        return hash(tuple(getattr(self, name) for name in self.__slots__))

    def with_quota(
        self,
        *,
        wall_ms: int | None = None,
        cpu_ms: int | None = None,
        mem_mb: int | None = None,
    ) -> "Policy":
        """Return a new Policy with admin quota overrides applied."""
        return Policy(
            version=self.version,
            network=self.network,
            workspace=self.workspace,
            wall_ms=self.wall_ms if wall_ms is None else wall_ms,
            cpu_ms=self.cpu_ms if cpu_ms is None else cpu_ms,
            mem_mb=self.mem_mb if mem_mb is None else mem_mb,
            top_n=self.top_n,
        )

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
