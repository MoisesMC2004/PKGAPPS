"""GitHub Releases API provider."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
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

_MAX_RELEASE_PAGES = 3
_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_NEXT_LINK_RE = re.compile(r'<([^>]+)>[^,]*;\s*rel="?next"?(?=\s*(?:[;,]|$))', re.IGNORECASE)
_SRC_SUFFIX_RE = re.compile(
    r"(?:-src|\.src)\.(?:tar\.(?:gz|xz|zst|bz2)|tgz|txz|tbz2|appimage)$",
    re.IGNORECASE,
)


def match_github_repo(url: str) -> tuple[str, str, str | None] | None:
    """Match github.com/<owner>/<repo> URLs and return (owner, repo, tag_or_none)."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in {"http", "https"}:
        return None
    if parts.netloc.lower() not in _GITHUB_HOSTS:
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) < 2:
        return None
    owner = unquote(segments[0]).strip()
    raw_repo = unquote(segments[1]).strip()
    repo = raw_repo[:-4] if raw_repo.endswith(".git") else raw_repo
    if not owner or not repo:
        return None
    tag: str | None = None
    if len(segments) >= 5 and segments[2] == "releases" and segments[3] == "tag":
        tag = unquote("/".join(segments[4:])).strip() or None
    return owner, repo, tag


def _filename_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path)
    return PurePosixPath(path).name or path


def _is_source_archive(name: str, download_url: str) -> bool:
    url_low = download_url.lower()
    if "/archive/refs/tags/" in url_low or "/archive/refs/heads/" in url_low:
        return True
    return bool(_SRC_SUFFIX_RE.search(name))


def _valid_size(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return None


def _parse_next_link(headers: Mapping[str, str]) -> str | None:
    link_value: str | None = None
    for key, value in headers.items():
        if key.lower() == "link":
            link_value = value
            break
    if not link_value:
        return None
    match = _NEXT_LINK_RE.search(link_value)
    return match.group(1).strip() if match else None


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
        if _is_source_archive(name, dl_url):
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
                provider="github",
                content_length=_valid_size(asset.get("size")),
                checksum_url=checksum_url,
                is_prerelease=is_prerelease,
            )
        )
    return artifacts


def _fetch_github_json(
    client: HttpClient,
    url: str,
    headers: Mapping[str, str],
) -> tuple[Any, Mapping[str, str]]:
    try:
        data, resp = client.fetch_json(url, headers=headers)
    except NetworkError as exc:
        status = (exc.details or {}).get("status")
        if status in {403, 429} and "GITHUB_TOKEN" not in exc.message:
            raise NetworkError(
                exc.code,
                f"{exc.message} Set GITHUB_TOKEN to raise GitHub API rate limits.",
                details=exc.details,
            ) from exc
        raise
    return data, resp.headers


def resolve_github_artifacts(
    url: str,
    client: HttpClient,
    *,
    github_token: str | None = None,
    api_base: str = "https://api.github.com",
) -> list[ResolvedArtifact]:
    """Resolve Linux release artifacts for a GitHub repository or release tag URL."""
    matched = match_github_repo(url)
    if matched is None:
        raise ValidationError("INVALID_URL", f"Not a GitHub repository URL: {url}")
    owner, repo, tag = matched
    base = api_base.rstrip("/")

    raw_token = github_token if github_token is not None else os.environ.get("GITHUB_TOKEN")
    token = raw_token.strip() if isinstance(raw_token, str) else ""
    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    owner_q = quote(owner, safe="")
    repo_q = quote(repo, safe="")

    if tag is not None:
        endpoint = f"{base}/repos/{owner_q}/{repo_q}/releases/tags/{quote(tag, safe='')}"
        data, _ = _fetch_github_json(client, endpoint, headers)
        if not isinstance(data, dict):
            raise NetworkError("INVALID_JSON", f"Expected GitHub release object from {endpoint}.")
        if data.get("draft"):
            return []
        return _extract_release_artifacts(data, source_url=url)

    next_url: str | None = f"{base}/repos/{owner_q}/{repo_q}/releases?per_page=15"
    first_prerelease: list[ResolvedArtifact] | None = None
    for _ in range(_MAX_RELEASE_PAGES):
        if not next_url:
            break
        data, resp_headers = _fetch_github_json(client, next_url, headers)
        if not isinstance(data, list):
            raise NetworkError("INVALID_JSON", f"Expected GitHub releases list from {next_url}.")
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
        next_url = _parse_next_link(resp_headers)

    return first_prerelease or []
