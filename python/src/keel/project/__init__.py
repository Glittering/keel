"""Keel M13 dual-layer project model (Host + Core-1 kernels)."""

from __future__ import annotations

from ..host.core_abi import CoreAbiError, CoreLibrary
from .builder import (
    BUILD_SCHEMA,
    DEFAULT_BUILD_DIR,
    KernelBuildResult,
    ProjectBuildResult,
    build_project,
    default_build_dir,
)
from .errors import (
    KernelDiscoveryError,
    ManifestError,
    ProjectBuildError,
    ProjectError,
    ProjectNotFoundError,
    ProjectRunError,
    ProjectTestError,
)
from .manifest import SCHEMA, KernelSpec, Project, discover_project
from .runner import ProjectRunResult, ProjectTestResult, run_project, test_project

__all__ = [
    "BUILD_SCHEMA",
    "CoreAbiError",
    "CoreLibrary",
    "DEFAULT_BUILD_DIR",
    "KernelBuildResult",
    "KernelDiscoveryError",
    "KernelSpec",
    "ManifestError",
    "Project",
    "ProjectBuildError",
    "ProjectBuildResult",
    "ProjectError",
    "ProjectNotFoundError",
    "ProjectRunError",
    "ProjectRunResult",
    "ProjectTestError",
    "ProjectTestResult",
    "SCHEMA",
    "build_project",
    "default_build_dir",
    "discover_project",
    "run_project",
    "test_project",
]
