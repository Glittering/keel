"""Structured errors for the Keel dual-layer project model."""

from __future__ import annotations

from pathlib import Path


class ProjectError(RuntimeError):
    """Base project-layer error with a stable machine-readable code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str = "",
        path: str | Path | None = None,
        kernel: str | None = None,
        source: str | Path | None = None,
    ):
        self.code = code
        self.message = message
        self.hint = hint
        self.path = str(path) if path is not None else None
        self.kernel = kernel
        self.source = str(source) if source is not None else None
        text = f"{code}: {message}"
        if hint:
            text += f"\n改法: {hint}"
        super().__init__(text)


class ProjectNotFoundError(ProjectError):
    """No keel.json/keel.toml found at or above the given path."""


class ManifestError(ProjectError):
    """Manifest parse/schema/path validation failure."""


class KernelDiscoveryError(ManifestError):
    """Kernel discovery/declaration failure."""


class ProjectDependencyError(ProjectError):
    """Host dependency declaration/checking failure (no auto-install)."""


class ProjectBuildError(ProjectError):
    """Project kernel compilation or artifact validation failure."""


class ProjectRunError(ProjectError):
    """Project run failure (launch/sandbox/nonzero exit)."""


class ProjectTestError(ProjectError):
    """Project test execution failure."""


__all__ = [
    "KernelDiscoveryError",
    "ProjectDependencyError",
    "ManifestError",
    "ProjectBuildError",
    "ProjectError",
    "ProjectNotFoundError",
    "ProjectRunError",
    "ProjectTestError",
]
