"""Artifact provider registry and update artifact selection logic."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from pkgapps.errors import NetworkError
from pkgapps.models import AppState, ResolvedArtifact
from pkgapps.net import (
    HttpClient,
    detect_arch,
    detect_package_format,
    is_non_linux_artifact,
)
from pkgapps.providers.forgejo import match_forgejo_repo, resolve_forgejo_artifacts
from pkgapps.providers.github import match_github_repo, resolve_github_artifacts
from pkgapps.providers.gitlab import match_gitlab_repo, resolve_gitlab_artifacts
from pkgapps.providers.jetbrains import match_jetbrains_product, resolve_jetbrains_artifacts
from pkgapps.validation import slugify
from pkgapps.versioning import extract_version_from_text

__all__ = [
    "resolve_artifacts",
    "select_update_artifact",
    "match_github_repo",
    "resolve_github_artifacts",
    "resolve_gitlab_artifacts",
    "resolve_forgejo_artifacts",
    "resolve_jetbrains_artifacts",
]

_SUPPORTED_FORMATS_LOWER = frozenset({"tar.gz", "tar.xz", "tar.zst", "tar.bz2", "appimage"})
_ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tar.xz",
    ".tar.zst",
    ".tar.bz2",
    ".tgz",
    ".txz",
    ".tbz2",
    ".appimage",
)


def _filename_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path)
    return PurePosixPath(path).name or path


def _strip_archive_suffix(filename: str) -> str:
    low = filename.lower()
    for suffix in _ARCHIVE_SUFFIXES:
        if low.endswith(suffix):
            return filename[: -len(suffix)]
    return filename


def _slug_match_score(filename: str, targets: frozenset[str]) -> int:
    if not targets:
        return 0
    stem_slug = slugify(_strip_archive_suffix(filename))
    if not stem_slug:
        return 0
    if stem_slug in targets:
        return 2
    if any(stem_slug.startswith(f"{target}-") for target in targets):
        return 1
    return 0


def _resolve_direct_artifact(url: str, client: HttpClient, detected_fmt: str) -> list[ResolvedArtifact]:
    download_url = url
    filename = _filename_from_url(url)
    etag: str | None = None
    last_modified: str | None = None
    content_length: int | None = None

    try:
        resp = client.probe(url)
    except NetworkError:
        resp = None

    if resp is not None:
        download_url = resp.url or url
        filename = resp.content_disposition_filename or _filename_from_url(download_url)
        etag = resp.etag
        last_modified = resp.last_modified
        content_length = resp.content_length

    pkg_format = detect_package_format(filename) or detect_package_format(download_url) or detected_fmt
    arch = detect_arch(filename)
    if arch == "unknown":
        arch = detect_arch(urlsplit(download_url).path)
    version_hint = extract_version_from_text(filename) or extract_version_from_text(url)
    return [
        ResolvedArtifact(
            download_url=download_url,
            source_url=url,
            filename=filename,
            pkg_format=pkg_format,
            arch=arch,
            version_hint=version_hint,
            provider="direct",
            etag=etag,
            last_modified=last_modified,
            content_length=content_length,
            is_prerelease=False,
        )
    ]


def resolve_artifacts(
    url: str,
    client: HttpClient,
    *,
    github_token: str | None = None,
) -> list[ResolvedArtifact]:
    """Dispatch URL to the matching release API provider or lazy HTML crawler."""
    direct_fmt = detect_package_format(url)
    if direct_fmt is not None:
        return _resolve_direct_artifact(url, client, direct_fmt)
    if match_github_repo(url) is not None:
        return resolve_github_artifacts(url, client, github_token=github_token)
    if match_gitlab_repo(url) is not None:
        return resolve_gitlab_artifacts(url, client)
    if match_jetbrains_product(url) is not None:
        return resolve_jetbrains_artifacts(url, client)
    if match_forgejo_repo(url, allow_generic_host=False) is not None:
        return resolve_forgejo_artifacts(url, client)

    from pkgapps.providers.html_crawler import resolve_html_artifacts

    return resolve_html_artifacts(url, client)


def select_update_artifact(
    artifacts: Sequence[ResolvedArtifact],
    app: AppState,
    target_arch: str,
) -> ResolvedArtifact | None:
    """Select the best compatible Linux update artifact for a tracked application."""
    eligible = [
        art
        for art in artifacts
        if art.pkg_format.lower() in _SUPPORTED_FORMATS_LOWER
        and not is_non_linux_artifact(art.filename)
        and not is_non_linux_artifact(urlsplit(art.download_url).path)
        and art.arch in {target_arch, "unknown"}
    ]
    if not eligible:
        return None

    tracked_format = app.pkg_format.lower()
    targets = frozenset(slugify(s) for s in (app.orig_slug, app.slug) if s and slugify(s))

    return max(
        eligible,
        key=lambda art: (
            art.pkg_format.lower() == tracked_format,
            _slug_match_score(art.filename, targets),
            not art.is_prerelease,
            art.arch == target_arch,
        ),
    )
