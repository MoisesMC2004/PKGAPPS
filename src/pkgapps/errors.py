"""Typed error hierarchy for PKGAPPS v2."""

from __future__ import annotations

from typing import Any


class PkgappsError(Exception):
    """Base structured error shared across all PKGAPPS layers."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        recoverable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.recoverable = recoverable

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"


class ValidationError(PkgappsError):
    """Raised when external or user-provided input fails boundary validation."""


class DependencyError(PkgappsError):
    """Raised when required system executables or libraries are missing."""


class NetworkError(PkgappsError):
    """Raised on HTTP, DNS, timeout, or upstream release resolution errors."""


class ExtractionError(PkgappsError):
    """Raised on unsafe archive entries or corrupt tar/AppImage payloads."""


class DetectionError(PkgappsError):
    """Raised when binary/icon detection fails or is ambiguous in unattended mode."""


class PackagingError(PkgappsError):
    """Raised on desktop validation, makepkg, repo-add, or pacman failures."""


class StateLockError(PkgappsError):
    """Raised when state.json cannot be locked, read, or migrated safely."""


class UserCancelledError(PkgappsError):
    """Raised when the user intentionally cancels an interactive operation."""

    def __init__(self, message: str = "Operation cancelled by user.") -> None:
        super().__init__("CANCELLED", message, recoverable=True)
