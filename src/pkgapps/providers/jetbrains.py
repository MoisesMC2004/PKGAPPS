"""JetBrains products releases API provider."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from pkgapps.errors import NetworkError, ValidationError
from pkgapps.models import ResolvedArtifact
from pkgapps.net import HttpClient, detect_package_format
from pkgapps.versioning import extract_version_from_text

_JETBRAINS_HOSTS = frozenset({"jetbrains.com", "www.jetbrains.com"})
_PRODUCT_CODES: dict[str, str] = {
    "toolbox-app": "TBA",
    "idea": "IIU",
    "pycharm": "PCP",
    "webstorm": "WS",
    "clion": "CL",
    "goland": "GO",
    "rider": "RD",
    "rustrover": "RR",
    "datagrip": "DG",
    "phpstorm": "PS",
    "rubymine": "RM",
    "fleet": "FL",
}
_DOWNLOAD_ARCH_KEYS: tuple[tuple[str, str], ...] = (
    ("linux", "x86_64"),
    ("linuxARM64", "aarch64"),
)


def match_jetbrains_product(url: str) -> str | None:
    """Return the JetBrains product code for jetbrains.com/<product>/download URLs."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in {"http", "https"}:
        return None
    if parts.netloc.lower() not in _JETBRAINS_HOSTS:
        return None
    segments = [seg.lower() for seg in parts.path.split("/") if seg]
    if len(segments) >= 2 and segments[1] == "download":
        return _PRODUCT_CODES.get(segments[0])
    return None


def _filename_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path)
    return PurePosixPath(path).name or path


def _valid_size(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return None


def resolve_jetbrains_artifacts(
    url: str,
    client: HttpClient,
    *,
    api_url: str = "https://data.services.jetbrains.com/products/releases",
) -> list[ResolvedArtifact]:
    """Resolve Linux x86_64 and aarch64 release artifacts from JetBrains Releases API."""
    code = match_jetbrains_product(url)
    if code is None:
        raise ValidationError("INVALID_URL", f"Not a JetBrains download URL: {url}")

    sep = "&" if "?" in api_url else "?"
    endpoint = f"{api_url}{sep}code={quote(code, safe='')}&latest=true&type=release"
    data, _ = client.fetch_json(endpoint)
    if not isinstance(data, dict):
        raise NetworkError("INVALID_JSON", f"Expected JetBrains JSON object from {endpoint}.")

    releases = data.get(code)
    if not isinstance(releases, list) or not releases or not isinstance(releases[0], dict):
        return []
    release = releases[0]
    downloads = release.get("downloads")
    if not isinstance(downloads, dict):
        return []

    build = release.get("build") if isinstance(release.get("build"), str) else ""
    version = release.get("version") if isinstance(release.get("version"), str) else ""
    artifacts: list[ResolvedArtifact] = []

    for dl_key, arch in _DOWNLOAD_ARCH_KEYS:
        entry = downloads.get(dl_key)
        if not isinstance(entry, dict):
            continue
        link = entry.get("link")
        if not isinstance(link, str) or not link:
            continue
        filename = _filename_from_url(link)
        pkg_format = detect_package_format(filename) or detect_package_format(link)
        if not pkg_format:
            continue
        checksum_link = entry.get("checksumLink")
        checksum_url = checksum_link if isinstance(checksum_link, str) and checksum_link else None
        version_hint = (
            extract_version_from_text(filename)
            or (extract_version_from_text(build) if build else None)
            or (extract_version_from_text(version) if version else None)
        )
        artifacts.append(
            ResolvedArtifact(
                download_url=link,
                source_url=url,
                filename=filename,
                pkg_format=pkg_format,
                arch=arch,
                version_hint=version_hint,
                provider="jetbrains",
                content_length=_valid_size(entry.get("size")),
                checksum_url=checksum_url,
                is_prerelease=False,
            )
        )
    return artifacts
