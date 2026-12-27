"""Platform policy for Keel runs.

A Policy is platform/administrator configuration, not a contract written by
application developers. Defaults are deny-by-default with finite quotas.

M13-P4.2 adds explicit capability fields while keeping the legacy to_dict()
shape used by existing records/reports/tests:
- read_paths/write_paths: filesystem capability paths (None = legacy broad
  read, () = minimal runtime + workspace/writable-dir roots, tuple = explicit
  paths). On macOS the read restriction is deny-workspace-parent + exact
  re-allow on top of a broad read base (sandbox-exec platform limitation, not
  a complete filesystem whitelist; see docs/M13_PHASE4_RESULT.md);
- network_targets: allowed network target hosts (runtime admission metadata;
  macOS sandbox-exec cannot kernel-filter targets -- documented limitation);
- ports: allowed listen ports (runtime admission in Service Runtime; macOS
  sandbox-exec has no port filter -- documented limitation);
- subprocess: deny|allow (macOS process-fork enforcement; Linux untested);
- dependency_sources: allowed dependency provenance names (local default;
  Keel does not download/install dependencies);
- quota: existing wall_ms/cpu_ms/mem_mb.
"""

from __future__ import annotations


def _require_positive(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")


def _normalize_paths(name: str, value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
        raise ValueError(f"{name} must be a sequence of paths or None, got {value!r}")
    result: list[str] = []
    for item in value:  # type: ignore[union-attr]
        text = str(item)
        if not text or "\x00" in text or "\n" in text:
            raise ValueError(f"{name} contains an invalid path: {item!r}")
        result.append(text)
    return tuple(result)


def _normalize_ports(value: object) -> tuple[int, ...]:
    if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
        raise ValueError(f"ports must be a sequence of integers, got {value!r}")
    ports: list[int] = []
    for item in value:  # type: ignore[union-attr]
        if isinstance(item, bool) or not isinstance(item, int) or not (1 <= item <= 65535):
            raise ValueError(f"ports entries must be integers in 1..65535, got {item!r}")
        if item not in ports:
            ports.append(item)
    return tuple(ports)


def _normalize_network_targets(value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
        raise ValueError(f"network_targets must be a sequence of host names, got {value!r}")
    targets: list[str] = []
    for item in value:  # type: ignore[union-attr]
        if not isinstance(item, str) or not item.strip() or any(ch.isspace() for ch in item):
            raise ValueError(f"network_targets entries must be non-empty host strings, got {item!r}")
        if item not in targets:
            targets.append(item)
    return tuple(targets)


_DEPENDENCY_SOURCES = ("local", "pypi", "git", "url")


def _normalize_dependency_sources(value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
        raise ValueError(f"dependency_sources must be a non-empty sequence, got {value!r}")
    sources: list[str] = []
    for item in value:  # type: ignore[union-attr]
        if item not in _DEPENDENCY_SOURCES:
            raise ValueError(
                f"dependency_sources entries must be one of {sorted(_DEPENDENCY_SOURCES)}, got {item!r}"
            )
        if item not in sources:
            sources.append(item)
    if not sources:
        raise ValueError("dependency_sources must not be empty")
    return tuple(sources)


class Policy:
    __slots__ = (
        "version",
        "network",
        "workspace",
        "wall_ms",
        "cpu_ms",
        "mem_mb",
        "top_n",
        "long_running",
        "read_paths",
        "write_paths",
        "network_targets",
        "ports",
        "subprocess",
        "dependency_sources",
    )

    def __init__(
        self,
        version: str = "default-v1",
        network: str = "deny",
        workspace: str = "ro",
        wall_ms: int | None = 30000,
        cpu_ms: int | None = 10000,
        mem_mb: int = 512,
        top_n: int = 5,
        long_running: bool = False,
        *,
        read_paths: object = (),
        write_paths: object = (),
        network_targets: object = (),
        ports: object = (),
        subprocess: str = "deny",
        dependency_sources: object = ("local",),
    ) -> None:
        if network not in ("deny", "allow"):
            raise ValueError(f"network must be 'deny' or 'allow', got {network!r}")
        if workspace not in ("ro", "rw"):
            raise ValueError(f"workspace must be 'ro' or 'rw', got {workspace!r}")
        if subprocess not in ("deny", "allow"):
            raise ValueError(f"subprocess must be 'deny' or 'allow', got {subprocess!r}")
        if wall_ms is not None:
            _require_positive("wall_ms", wall_ms)
        if cpu_ms is not None:
            _require_positive("cpu_ms", cpu_ms)
        _require_positive("mem_mb", mem_mb)
        _require_positive("top_n", top_n)
        read_paths_n = _normalize_paths("read_paths", read_paths)
        write_paths_n = _normalize_paths("write_paths", write_paths)
        if write_paths_n is None:
            raise ValueError("write_paths must be a sequence of paths (use empty tuple for none)")
        network_targets_n = _normalize_network_targets(network_targets)
        ports_n = _normalize_ports(ports)
        dependency_sources_n = _normalize_dependency_sources(dependency_sources)
        if long_running:
            wall_ms = None
            cpu_ms = None
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "network", network)
        object.__setattr__(self, "workspace", workspace)
        object.__setattr__(self, "wall_ms", wall_ms)
        object.__setattr__(self, "cpu_ms", cpu_ms)
        object.__setattr__(self, "mem_mb", mem_mb)
        object.__setattr__(self, "top_n", top_n)
        object.__setattr__(self, "long_running", bool(long_running))
        object.__setattr__(self, "read_paths", read_paths_n)
        object.__setattr__(self, "write_paths", write_paths_n)
        object.__setattr__(self, "network_targets", network_targets_n)
        object.__setattr__(self, "ports", ports_n)
        object.__setattr__(self, "subprocess", subprocess)
        object.__setattr__(self, "dependency_sources", dependency_sources_n)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Policy is immutable")

    def __repr__(self) -> str:
        return (
            "Policy("
            f"version={self.version!r}, network={self.network!r}, workspace={self.workspace!r}, "
            f"wall_ms={self.wall_ms!r}, cpu_ms={self.cpu_ms!r}, mem_mb={self.mem_mb!r}, "
            f"top_n={self.top_n!r}, long_running={self.long_running!r}, "
            f"read_paths={self.read_paths!r}, write_paths={self.write_paths!r}, "
            f"network_targets={self.network_targets!r}, ports={self.ports!r}, "
            f"subprocess={self.subprocess!r}, dependency_sources={self.dependency_sources!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Policy):
            return NotImplemented
        return all(getattr(self, name) == getattr(other, name) for name in self.__slots__)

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
            long_running=self.long_running,
            read_paths=self.read_paths,
            write_paths=self.write_paths,
            network_targets=self.network_targets,
            ports=self.ports,
            subprocess=self.subprocess,
            dependency_sources=self.dependency_sources,
        )

    def with_permissions(
        self,
        *,
        network: str | None = None,
        workspace: str | None = None,
        long_running: bool | None = None,
        subprocess: str | None = None,
        read_paths: object = None,
        write_paths: object = None,
        network_targets: object = None,
        ports: object = None,
        dependency_sources: object = None,
    ) -> "Policy":
        """Return a new Policy with explicit permission profile changes."""
        return Policy(
            version=self.version,
            network=self.network if network is None else network,
            workspace=self.workspace if workspace is None else workspace,
            wall_ms=self.wall_ms,
            cpu_ms=self.cpu_ms,
            mem_mb=self.mem_mb,
            top_n=self.top_n,
            long_running=self.long_running if long_running is None else bool(long_running),
            read_paths=self.read_paths if read_paths is None else read_paths,
            write_paths=self.write_paths if write_paths is None else write_paths,
            network_targets=self.network_targets if network_targets is None else network_targets,
            ports=self.ports if ports is None else ports,
            subprocess=self.subprocess if subprocess is None else subprocess,
            dependency_sources=self.dependency_sources
            if dependency_sources is None
            else dependency_sources,
        )

    def capabilities_dict(self) -> dict:
        """Full capability record (kept separate so legacy to_dict stays stable)."""
        return {
            "version": self.version,
            "network": self.network,
            "workspace": self.workspace,
            "subprocess": self.subprocess,
            "read_paths": None if self.read_paths is None else list(self.read_paths),
            "write_paths": list(self.write_paths),
            "network_targets": list(self.network_targets),
            "ports": list(self.ports),
            "dependency_sources": list(self.dependency_sources),
            "quota": {
                "wall_ms": 0 if self.wall_ms is None else self.wall_ms,
                "cpu_ms": 0 if self.cpu_ms is None else self.cpu_ms,
                "mem_mb": self.mem_mb,
            },
        }

    def to_dict(self) -> dict:
        # Legacy shape retained for record/report/API compatibility.
        return {
            "version": self.version,
            "network": self.network,
            "fs": {"workspace": self.workspace, "tmp": "rw"},
            "quota": {
                "wall_ms": 0 if self.wall_ms is None else self.wall_ms,
                "cpu_ms": 0 if self.cpu_ms is None else self.cpu_ms,
                "mem_mb": self.mem_mb,
            },
        }