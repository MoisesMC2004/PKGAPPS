"""Version extraction, ALPM normalization, vercmp comparison, and fallback versioning."""

from __future__ import annotations

import re
import subprocess
from datetime import date
from urllib.parse import unquote, urlsplit

from pkgapps.errors import DependencyError, PkgappsError, ValidationError

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_ALPM_PKGVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+]*$")
_ARCHIVE_EXT_RE = re.compile(
    r"(?:\.tar\.(?:gz|xz|bz2|zst)"
    r"|\.(?:tgz|txz|tbz2|tzst|appimage|zip|deb|rpm|dmg|pkg|exe|msi|whl|bin|gz|xz|bz2|zst))$",
    re.IGNORECASE,
)
_PRERELEASE_NORM_RE = re.compile(
    r"(?<=\d)[._-]*(?:(alpha|beta|pre|rc)(?:[._-]*(\d+))?|(a|b)[._-]*(\d+))(?=$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_PRERELEASE_MATCH = r"(?:[._-]?(?:(?:alpha|beta|pre|rc)(?:[._-]?\d+)?|(?:a|b)[._-]?\d+))"
_VERSION_RE = re.compile(
    rf"(?:^|(?<=[^A-Za-z0-9]))(?<![0-9]\.)[vV]?"
    rf"(\d+(?:\.\d+){{1,4}}(?![0-9]|\.\d){_PRERELEASE_MATCH}?)"
    rf"(?=$|[^A-Za-z0-9])",
    re.IGNORECASE,
)


def _normalize_prerelease_match(match: re.Match[str]) -> str:
    tag = match.group(1) or match.group(3)
    num = match.group(2) if match.group(1) is not None else match.group(4)
    return f"{tag.lower()}{num or ''}"


def normalize_pkgver(raw: str) -> str:
    """Normalize a version string into a valid alpm-pkgver(7) string."""
    if not isinstance(raw, str):
        raise ValidationError("INVALID_PKGVER", f"Version must be a string, got {type(raw).__name__}.")

    value = raw.strip()
    value = re.sub(r"^[vV](?=\d)", "", value)
    value = _PRERELEASE_NORM_RE.sub(_normalize_prerelease_match, value)
    value = value.replace("-", ".")
    value = re.sub(r"[^A-Za-z0-9._+]", "", value)
    value = re.sub(r"\.{2,}", ".", value)
    value = value.strip("._+")

    if not value or not _ALPM_PKGVER_RE.fullmatch(value):
        raise ValidationError(
            "INVALID_PKGVER",
            f"Normalized pkgver from {raw!r} is empty or invalid for alpm-pkgver(7).",
        )
    return value


def extract_version_from_text(text: str) -> str | None:
    """Extract and normalize a semantic-like version from a URL, filename, or release tag."""
    if not isinstance(text, str) or not text.strip():
        return None

    path = urlsplit(text.strip()).path
    segments = [seg for seg in path.split("/") if seg]
    for raw_segment in reversed(segments):
        cleaned = _ARCHIVE_EXT_RE.sub("", unquote(raw_segment))
        match = _VERSION_RE.search(cleaned)
        if match:
            return normalize_pkgver(match.group(1))
    return None


def _validate_compare_operand(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("-")
        or _CONTROL_CHARS_RE.search(value)
        or any(ch.isspace() for ch in value)
    ):
        raise ValidationError("INVALID_PKGVER", f"Invalid version operand for vercmp: {value!r}.")


def compare_versions(v1: str, v2: str, *, vercmp_bin: str = "vercmp") -> int:
    """Compare two ALPM version strings using vercmp(8), returning -1, 0, or 1."""
    _validate_compare_operand(v1)
    _validate_compare_operand(v2)
    if not isinstance(vercmp_bin, str) or not vercmp_bin.strip() or _CONTROL_CHARS_RE.search(vercmp_bin):
        raise ValidationError("INVALID_VERCMP_BIN", f"Invalid vercmp binary: {vercmp_bin!r}.")

    try:
        result = subprocess.run(
            [vercmp_bin, v1, v2],
            shell=False,
            capture_output=True,
            text=True,
            check=True,
        )
    except OSError as exc:
        raise DependencyError(
            "MISSING_VERCMP",
            f"Failed to execute vercmp binary {vercmp_bin!r}: {exc}",
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise PkgappsError(
            "VERCMP_FAILED",
            f"vercmp exited with status {exc.returncode}: {stderr or 'no stderr'}",
        ) from exc

    output = result.stdout.strip()
    try:
        value = int(output)
    except ValueError as exc:
        raise PkgappsError(
            "VERCMP_INVALID_OUTPUT",
            f"Unexpected non-integer output from vercmp: {output!r}",
        ) from exc

    if value < 0:
        return -1
    if value > 0:
        return 1
    return 0


def next_monotonic_fallback_version(
    previous_version: str | None,
    *,
    today: date | None = None,
) -> str:
    """Return a strictly increasing date-based fallback pkgver (0.0.YYYYMMDD.N)."""
    stamp = (today if today is not None else date.today()).strftime("%Y%m%d")
    if isinstance(previous_version, str):
        match = re.fullmatch(rf"0\.0\.{stamp}\.(\d+)", previous_version.strip())
        if match:
            return f"0.0.{stamp}.{int(match.group(1)) + 1}"
    return f"0.0.{stamp}.1"
