"""Forgejo / Gitea / Codeberg Releases API provider."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from pkgapps.errors import NetworkError, ValidationError
from pkgapps.models import ResolvedArtifact
from pkgapps.net import (
    HttpClient,
    detect_arch,
    detect_package_format,
    is_non_linux_artifact,
)
from pkgapps.versioning import extract_version_from_text

_CODEBERG_HOSTS = frozenset({"codeberg.org", "www.codeberg.org"})
_EXCLUDED_HOSTS = frozenset({"github.com", "www.github.com", "gitlab.com", "www.gitlab.com"})
_SRC_SUFFIX_RE = re.compile(
    r"(?:-src|\.src)\.(?:tar\.(?:gz|xz|zst|bz2)|tgz|txz|tbz2|appimage)$",
    re.IGNORECASE,
)


def match_forgejo_repo(
    url: str,
    *,
    allow_generic_host: bool = True,
) -> tuple[str, str, str] | None:
    """Match codeberg.org/<owner>/<repo> or non-GitHub/GitLab /releases URLs."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    host = parts.netloc.lower()
    if host in _EXCLUDED_HOSTS or "/-/releases" in parts.path:
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) < 2:
        return None
    is_codeberg = host in _CODEBERG_HOSTS
    is_generic_releases = allow_generic_host and len(segments) >= 3 and segments[2] == "releases"
    if not (is_codeberg or is_generic_releases):
        return None
    owner = unquote(segments[0]).strip()
    raw_repo = unquote(segments[1]).strip()
    repo = raw_repo[:-4] if raw_repo.endswith(".git") else raw_repo
    if not owner or not repo:
        return None
    return f"{parts.scheme}://{parts.netloc}", owner, repo


def _filename_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path)
    return PurePosixPath(path).name or path


def _valid_size(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return None


def _collect_checksums(assets: list[Any]) -> tuple[dict[str, str], str | None]:
    exact: dict[str, str] = {}
    fallback: str | None = None
    fallback_txt: str | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        dl_url = asset.get("browser_download_url")
        name = asset.get("name")
        if not isinstance(dl_url, str) or not dl_url or not isinstance(name, str) or not name:
            continue
        low = name.lower()
        if low.endswith(".sha256"):
            exact[low] = dl_url
        elif low == "sha256sums" and fallback is None:
            fallback = dl_url
        elif low == "sha256sums.txt" and fallback_txt is None:
            fallback_txt = dl_url
    return exact, (fallback or fallback_txt)


def _extract_release_artifacts(release: dict[str, Any], *, source_url: str) -> list[ResolvedArtifact]:
    raw_assets = release.get("assets")
    if not isinstance(raw_assets, list):
        return []
    checksums, fallback_checksum = _collect_checksums(raw_assets)
    tag_name = release.get("tag_name") if isinstance(release.get("tag_name"), str) else ""
    is_prerelease = bool(release.get("prerelease", False))
    artifacts: list[ResolvedArtifact] = []

    for asset in raw_assets:
        if not isinstance(asset, dict):
            continue
        dl_url = asset.get("browser_download_url")
        if not isinstance(dl_url, str) or not dl_url:
            continue
        raw_name = asset.get("name")
        name = raw_name if isinstance(raw_name, str) and raw_name else _filename_from_url(dl_url)
        if "/archive/refs/tags/" in dl_url.lower() or _SRC_SUFFIX_RE.search(name):
            continue
        pkg_format = detect_package_format(name) or detect_package_format(dl_url)
        if not pkg_format:
            continue
        url_path = urlsplit(dl_url).path
        if is_non_linux_artifact(name) or is_non_linux_artifact(url_path):
            continue
        arch = detect_arch(name)
        if arch == "unknown":
            arch = detect_arch(url_path)
        version_hint = extract_version_from_text(tag_name or name) or extract_version_from_text(name)
        checksum_url = checksums.get(f"{name.lower()}.sha256") or fallback_checksum
        artifacts.append(
            ResolvedArtifact(
                download_url=dl_url,
                source_url=source_url,
                filename=name,
                pkg_format=pkg_format,
                arch=arch,
                version_hint=version_hint,
                provider="forgejo",
                content_length=_valid_size(asset.get("size")),
                checksum_url=checksum_url,
                is_prerelease=is_prerelease,
            )
        )
    return artifacts


def resolve_forgejo_artifacts(
    url: str,
    client: HttpClient,
    *,
    api_base: str | None = None,
) -> list[ResolvedArtifact]:
    """Resolve Linux release artifacts for a Codeberg, Forgejo, or Gitea repository URL."""
    matched = match_forgejo_repo(url, allow_generic_host=True)
    if matched is not None:
        origin, owner, repo = matched
    elif api_base is not None:
        parts = urlsplit(url.strip())
        segments = [seg for seg in parts.path.split("/") if seg]
        if len(segments) < 2:
            raise ValidationError("INVALID_URL", f"Not a Forgejo/Gitea repository URL: {url}")
        origin = api_base
        owner = unquote(segments[0]).strip()
        raw_repo = unquote(segments[1]).strip()
        repo = raw_repo[:-4] if raw_repo.endswith(".git") else raw_repo
    else:
        raise ValidationError("INVALID_URL", f"Not a Forgejo/Gitea repository URL: {url}")

    base = (api_base or origin).rstrip("/")
    endpoint = f"{base}/api/v1/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/releases?limit=10"
    data, _ = client.fetch_json(endpoint)
    if not isinstance(data, list):
        raise NetworkError("INVALID_JSON", f"Expected Forgejo releases list from {endpoint}.")

    first_prerelease: list[ResolvedArtifact] | None = None
    for release in data:
        if not isinstance(release, dict) or release.get("draft"):
            continue
        artifacts = _extract_release_artifacts(release, source_url=url)
        if not artifacts:
            continue
        if release.get("prerelease"):
            if first_prerelease is None:
                first_prerelease = artifacts
        else:
            return artifacts
    return first_prerelease or []
