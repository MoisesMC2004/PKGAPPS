"""GitLab Releases API provider."""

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

_GITLAB_HOSTS = frozenset({"gitlab.com", "www.gitlab.com"})
_SRC_SUFFIX_RE = re.compile(
    r"(?:-src|\.src)\.(?:tar\.(?:gz|xz|zst|bz2)|tgz|txz|tbz2|appimage)$",
    re.IGNORECASE,
)


def match_gitlab_repo(url: str) -> tuple[str, str] | None:
    """Match gitlab.com/<group...>/<project> or self-hosted /-/releases URLs."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    host = parts.netloc.lower()
    raw_path = parts.path
    if "/-/releases" in raw_path:
        project_path = raw_path.split("/-/releases", 1)[0].strip("/")
    elif host in _GITLAB_HOSTS:
        project_path = raw_path.split("/-/", 1)[0].strip("/")
    else:
        return None
    project_path = unquote(project_path)
    if project_path.endswith(".git"):
        project_path = project_path[:-4]
    if not project_path or "/" not in project_path:
        return None
    return f"{parts.scheme}://{parts.netloc}", project_path


def _filename_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path)
    return PurePosixPath(path).name or path


def _collect_checksums(links: list[Any]) -> tuple[dict[str, str], str | None]:
    exact: dict[str, str] = {}
    fallback: str | None = None
    fallback_txt: str | None = None
    for link in links:
        if not isinstance(link, dict):
            continue
        dl_url = link.get("direct_asset_url") or link.get("url")
        if not isinstance(dl_url, str) or not dl_url:
            continue
        names: list[str] = []
        raw_name = link.get("name")
        if isinstance(raw_name, str) and raw_name:
            names.append(raw_name)
        names.append(_filename_from_url(dl_url))
        for candidate in names:
            low = candidate.lower()
            if low.endswith(".sha256"):
                exact[low] = dl_url
            elif low == "sha256sums" and fallback is None:
                fallback = dl_url
            elif low == "sha256sums.txt" and fallback_txt is None:
                fallback_txt = dl_url
    return exact, (fallback or fallback_txt)


def _extract_release_artifacts(release: dict[str, Any], *, source_url: str) -> list[ResolvedArtifact]:
    assets = release.get("assets")
    if not isinstance(assets, dict):
        return []
    links = assets.get("links")
    if not isinstance(links, list):
        return []
    checksums, fallback_checksum = _collect_checksums(links)
    tag_name = release.get("tag_name") if isinstance(release.get("tag_name"), str) else ""
    is_prerelease = bool(release.get("upcoming_release", False))
    artifacts: list[ResolvedArtifact] = []

    for link in links:
        if not isinstance(link, dict):
            continue
        dl_url = link.get("direct_asset_url") or link.get("url")
        if not isinstance(dl_url, str) or not dl_url:
            continue
        raw_name = link.get("name")
        label = raw_name if isinstance(raw_name, str) and raw_name else ""
        url_name = _filename_from_url(dl_url)
        # Prefer URL basename when GitLab link name is a human description.
        filename = label if (label and detect_package_format(label)) else url_name
        if "/archive/refs/tags/" in dl_url.lower() or _SRC_SUFFIX_RE.search(filename):
            continue
        pkg_format = detect_package_format(filename) or detect_package_format(dl_url)
        if not pkg_format:
            continue
        url_path = urlsplit(dl_url).path
        if (
            is_non_linux_artifact(filename)
            or (label and is_non_linux_artifact(label))
            or is_non_linux_artifact(url_path)
        ):
            continue
        arch = detect_arch(filename)
        if arch == "unknown" and label:
            arch = detect_arch(label)
        if arch == "unknown":
            arch = detect_arch(url_path)
        version_hint = extract_version_from_text(tag_name or filename) or extract_version_from_text(filename)
        checksum_url = (
            checksums.get(f"{filename.lower()}.sha256")
            or (checksums.get(f"{label.lower()}.sha256") if label else None)
            or fallback_checksum
        )
        artifacts.append(
            ResolvedArtifact(
                download_url=dl_url,
                source_url=source_url,
                filename=filename,
                pkg_format=pkg_format,
                arch=arch,
                version_hint=version_hint,
                provider="gitlab",
                checksum_url=checksum_url,
                is_prerelease=is_prerelease,
            )
        )
    return artifacts


def resolve_gitlab_artifacts(
    url: str,
    client: HttpClient,
    *,
    api_base: str | None = None,
) -> list[ResolvedArtifact]:
    """Resolve Linux release artifacts for a GitLab project URL."""
    matched = match_gitlab_repo(url)
    if matched is not None:
        origin, project_path = matched
    elif api_base is not None:
        parts = urlsplit(url.strip())
        origin = api_base
        raw_path = parts.path.split("/-/", 1)[0].strip("/")
        project_path = unquote(raw_path[:-4] if raw_path.endswith(".git") else raw_path)
        if not project_path or "/" not in project_path:
            raise ValidationError("INVALID_URL", f"Not a GitLab project URL: {url}")
    else:
        raise ValidationError("INVALID_URL", f"Not a GitLab project URL: {url}")

    base = (api_base or origin).rstrip("/")
    endpoint = f"{base}/api/v4/projects/{quote(project_path, safe='')}/releases?per_page=10"
    data, _ = client.fetch_json(endpoint)
    if not isinstance(data, list):
        raise NetworkError("INVALID_JSON", f"Expected GitLab releases list from {endpoint}.")

    first_upcoming: list[ResolvedArtifact] | None = None
    for release in data:
        if not isinstance(release, dict):
            continue
        artifacts = _extract_release_artifacts(release, source_url=url)
        if not artifacts:
            continue
        if release.get("upcoming_release"):
            if first_upcoming is None:
                first_upcoming = artifacts
        else:
            return artifacts
    return first_upcoming or []
