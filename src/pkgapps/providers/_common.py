"""Shared helper utilities reused across release providers."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

_SRC_SUFFIX_RE = re.compile(
    r"(?:-src|\.src)\.(?:tar\.(?:gz|xz|zst|bz2)|tgz|txz|tbz2|appimage)$",
    re.IGNORECASE,
)


def filename_from_url(url: str) -> str:
    """Return decoded basename from a URL path."""
    path = unquote(urlsplit(url).path)
    return PurePosixPath(path).name or path


def valid_size(raw: Any) -> int | None:
    """Validate non-negative integer asset size (rejecting booleans)."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return None


def is_source_archive(name: str, download_url: str) -> bool:
    """Exclude auto-generated git source tarballs and explicit -src/.src artifacts."""
    url_low = download_url.lower()
    if "/archive/refs/tags/" in url_low or "/archive/refs/heads/" in url_low:
        return True
    return bool(_SRC_SUFFIX_RE.search(name))


def collect_checksums(
    entries: list[Any],
    *,
    url_keys: tuple[str, ...] = ("browser_download_url",),
    include_url_basename: bool = False,
) -> tuple[dict[str, str], str | None]:
    """Build exact (.sha256) and fallback (SHA256SUMS) checksum lookup map from API assets."""
    exact: dict[str, str] = {}
    fallback: str | None = None
    fallback_txt: str | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        dl_url = ""
        for key in url_keys:
            val = entry.get(key)
            if isinstance(val, str) and val:
                dl_url = val
                break
        if not dl_url:
            continue
        names: list[str] = []
        raw_name = entry.get("name")
        if isinstance(raw_name, str) and raw_name:
            names.append(raw_name)
        if include_url_basename or not names:
            names.append(filename_from_url(dl_url))
        for candidate in names:
            low = candidate.lower()
            if low.endswith(".sha256"):
                exact[low] = dl_url
            elif low == "sha256sums" and fallback is None:
                fallback = dl_url
            elif low == "sha256sums.txt" and fallback_txt is None:
                fallback_txt = dl_url
    return exact, (fallback or fallback_txt)
