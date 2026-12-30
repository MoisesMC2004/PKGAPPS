"""Boundary validation helpers for slugs, URLs, paths, shell literals, and dependencies."""

from __future__ import annotations

import os
import re
import shlex
import shutil
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

from pkgapps.errors import DependencyError, ValidationError

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def validate_slug(slug: str) -> str:
    """Validate a package/app slug against PKGBUILD(5) and traversal rules."""
    if not isinstance(slug, str) or not slug or slug in {".", ".."} or not SLUG_RE.fullmatch(slug):
        raise ValidationError(
            "INVALID_SLUG",
            f"Invalid application slug: {slug!r}. Must match {SLUG_RE.pattern}.",
        )
    return slug


def slugify(raw: str) -> str:
    """Convert a display name into a lowercase hyphenated slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw.lower())
    return cleaned.strip("-")


def validate_url(url: str, *, allow_http: bool = False, allow_file: bool = False) -> str:
    """Validate scheme and basic safety of a URL before network or local access."""
    if not isinstance(url, str) or not url.strip():
        raise ValidationError("INVALID_URL", "URL cannot be empty.")
    if _CONTROL_CHARS_RE.search(url) or any(ch.isspace() for ch in url):
        raise ValidationError("INVALID_URL", f"URL contains control characters or whitespace: {url!r}")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme == "https":
        if not parts.netloc:
            raise ValidationError("INVALID_URL", f"HTTPS URL is missing a host: {url!r}")
        return url
    if scheme == "http":
        if not allow_http:
            raise ValidationError(
                "INSECURE_HTTP",
                f"Plain HTTP URL blocked by default: {url}. Pass --allow-http to permit it.",
            )
        if not parts.netloc:
            raise ValidationError("INVALID_URL", f"HTTP URL is missing a host: {url!r}")
        return url
    if scheme == "file" and allow_file:
        if not parts.path.startswith("/"):
            raise ValidationError("INVALID_URL", f"file:// URL must use an absolute path: {url!r}")
        return url
    raise ValidationError("INVALID_SCHEME", f"Unsupported URL scheme {scheme!r} in {url!r}.")


def ensure_within_root(target: Path, root: Path, *, min_depth: int = 1) -> Path:
    """Canonicalize target and root via realpath and verify containment and depth."""
    resolved_root = Path(os.path.realpath(root))
    resolved_target = Path(os.path.realpath(target))
    try:
        rel = resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise ValidationError(
            "PATH_ESCAPE",
            f"Resolved path {resolved_target} escapes allowed root {resolved_root}.",
        ) from exc
    if len(rel.parts) < min_depth:
        raise ValidationError(
            "PATH_ESCAPE",
            f"Resolved path {resolved_target} must be at least {min_depth} level(s) below {resolved_root}.",
        )
    return resolved_target


def quote_bash_literal(value: str) -> str:
    """Safely quote a single-line string literal for Bash / PKGBUILD output."""
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValidationError("INVALID_CHAR", f"Control character in shell literal: {value!r}")
    return shlex.quote(value)


def check_required_binaries(required: Iterable[str], *, path_env: str | None = None) -> None:
    """Raise DependencyError listing every required executable missing from PATH."""
    missing = [name for name in required if shutil.which(name, path=path_env) is None]
    if missing:
        raise DependencyError(
            "MISSING_DEPENDENCY",
            f"Missing required system dependencies: {', '.join(missing)}",
            details={"missing": missing},
        )
