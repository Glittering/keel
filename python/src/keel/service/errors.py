"""M13 service runtime errors."""

from __future__ import annotations


class ServiceError(Exception):
    """A user-facing service runtime failure with a stable error code."""

    def __init__(self, code: str, message: str, *, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint