"""Tests for API release providers, registry dispatch, and update artifact selection."""

from __future__ import annotations

import os
import sys
import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

from pkgapps.errors import NetworkError
from pkgapps.models import AppState, ResolvedArtifact
from pkgapps.net import HttpResponse
from pkgapps.providers import resolve_artifacts, select_update_artifact
from pkgapps.providers.forgejo import resolve_forgejo_artifacts
from pkgapps.providers.github import match_github_repo, resolve_github_artifacts
from pkgapps.providers.gitlab import resolve_gitlab_artifacts
from pkgapps.providers.jetbrains import resolve_jetbrains_artifacts


class FakeHttpClient:
    """In-memory fake HttpClient recording every request made."""

    def __init__(
        self,
        json_routes: Mapping[str, Any] | None = None,
        probe_routes: Mapping[str, HttpResponse | Exception] | None = None,
    ) -> None:
        self.json_routes = dict(json_routes or {})
        self.probe_routes = dict(probe_routes or {})
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def fetch_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        max_bytes: int = 5_000_000,
    ) -> tuple[Any, HttpResponse]:
        req_headers = dict(headers or {})
        self.calls.append(("GET_JSON", url, req_headers))
        if url not in self.json_routes:
            raise NetworkError("HTTP_ERROR", f"HTTP 404 Not Found for {url}", details={"url": url, "status": 404})
        entry = self.json_routes[url]
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, tuple) and len(entry) == 2:
            payload, resp_headers = entry
        else:
            payload, resp_headers = entry, {}
        resp = HttpResponse(
            url=url,
            status=200,
            headers=resp_headers,
            body=b"",
        )
        return payload, resp

    def probe(self, url: str) -> HttpResponse:
        self.calls.append(("PROBE", url, {}))
        entry = self.probe_routes.get(url)
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, HttpResponse):
            return entry
        return HttpResponse(url=url, status=200, headers={}, body=b"")


def _make_app_state(
    *,
    slug: str = "antigravity",
    orig_slug: str = "antigravity",
    pkg_format: str = "tar.gz",
    arch: str = "x86_64",
) -> AppState:
    return AppState(
        slug=slug,
        orig_slug=orig_slug,
        pretty_name="Antigravity",
        source_url="https://github.com/example/antigravity",
        resolved_url="https://example.com/antigravity-1.0.0-x86_64.tar.gz",
        pkg_format=pkg_format,
        arch=arch,
        pkgver="1.0.0",
        pkgrel="1",
        rel_bin="antigravity",
    )


class TestGitHubProvider(unittest.TestCase):
    def test_match_github_repo(self) -> None:
        self.assertEqual(
            match_github_repo("https://github.com/owner/repo"),
            ("owner", "repo", None),
        )
        self.assertEqual(
            match_github_repo("https://github.com/owner/repo.git"),
            ("owner", "repo", None),
        )
        self.assertEqual(
            match_github_repo("https://github.com/owner/repo/releases/tag/v1.5.0"),
            ("owner", "repo", "v1.5.0"),
        )
        self.assertIsNone(match_github_repo("https://gitlab.com/owner/repo"))
        self.assertIsNone(match_github_repo("https://github.com/onlyowner"))

    def test_prerelease_only_repo_returns_prerelease_appimage(self) -> None:
        client = FakeHttpClient(
            json_routes={
                "https://api.github.com/repos/acme/preview/releases?per_page=15": [
                    {
                        "tag_name": "v0.9.0-beta.1",
                        "draft": True,
                        "prerelease": False,
                        "assets": [
                            {
                                "name": "preview-0.9.0-x86_64.AppImage",
                                "browser_download_url": "https://github.com/acme/preview/releases/download/v0.9.0-beta.1/preview-0.9.0-x86_64.AppImage",
                                "size": 111,
                            }
                        ],
                    },
                    {
                        "tag_name": "v0.9.0-rc.1",
                        "draft": False,
                        "prerelease": True,
                        "assets": [
                            {
                                "name": "preview-0.9.0-rc.1-x86_64.AppImage",
                                "browser_download_url": "https://github.com/acme/preview/releases/download/v0.9.0-rc.1/preview-0.9.0-rc.1-x86_64.AppImage",
                                "size": 222,
                            }
                        ],
                    },
                ]
            }
        )

        artifacts = resolve_github_artifacts("https://github.com/acme/preview", client)  # type: ignore[arg-type]
        self.assertEqual(len(artifacts), 1)
        art = artifacts[0]
        self.assertEqual(art.filename, "preview-0.9.0-rc.1-x86_64.AppImage")
        self.assertEqual(art.pkg_format, "AppImage")
        self.assertEqual(art.arch, "x86_64")
        self.assertEqual(art.version_hint, "0.9.0rc1")
        self.assertEqual(art.content_length, 222)
        self.assertEqual(art.provider, "github")
        self.assertTrue(art.is_prerelease)

    def test_sourcegit_not_filtered_body_ignored_token_and_checksum(self) -> None:
        base_dl = "https://github.com/sourcegit/sourcegit/releases/download/v2.1.0"
        client = FakeHttpClient(
            json_routes={
                "https://api.github.com/repos/sourcegit/sourcegit/releases?per_page=15": [
                    {
                        "tag_name": "v2.1.0",
                        "draft": False,
                        "prerelease": False,
                        "body": (
                            "See [fake](https://evil.example.com/malware-2.1.0-x86_64.AppImage) "
                            "and https://evil.example.com/other-2.1.0.tar.gz"
                        ),
                        "assets": [
                            {
                                "name": "sourcegit-2.1.0-x86_64.AppImage",
                                "browser_download_url": f"{base_dl}/sourcegit-2.1.0-x86_64.AppImage",
                                "size": 4200,
                            },
                            {
                                "name": "sourcegit-2.1.0-x86_64.AppImage.sha256",
                                "browser_download_url": f"{base_dl}/sourcegit-2.1.0-x86_64.AppImage.sha256",
                                "size": 90,
                            },
                            {
                                "name": "sourcegit-2.1.0.tar.gz",
                                "browser_download_url": "https://github.com/sourcegit/sourcegit/archive/refs/tags/v2.1.0.tar.gz",
                                "size": 1000,
                            },
                            {
                                "name": "sourcegit-2.1.0-src.tar.gz",
                                "browser_download_url": f"{base_dl}/sourcegit-2.1.0-src.tar.gz",
                                "size": 1000,
                            },
                            {
                                "name": "sourcegit-2.1.0.src.tar.xz",
                                "browser_download_url": f"{base_dl}/sourcegit-2.1.0.src.tar.xz",
                                "size": 1000,
                            },
                            {
                                "name": "sourcegit-2.1.0-linux-aarch64.tar.gz",
                                "browser_download_url": f"{base_dl}/sourcegit-2.1.0-linux-aarch64.tar.gz",
                                "size": 4300,
                            },
                            {
                                "name": "SHA256SUMS",
                                "browser_download_url": f"{base_dl}/SHA256SUMS",
                                "size": 256,
                            },
                        ],
                    }
                ]
            }
        )

        artifacts = resolve_github_artifacts(
            "https://github.com/sourcegit/sourcegit",
            client,  # type: ignore[arg-type]
            github_token="ghp_testtoken123",
        )
        self.assertEqual([a.filename for a in artifacts], [
            "sourcegit-2.1.0-x86_64.AppImage",
            "sourcegit-2.1.0-linux-aarch64.tar.gz",
        ])
        self.assertEqual(artifacts[0].checksum_url, f"{base_dl}/sourcegit-2.1.0-x86_64.AppImage.sha256")
        self.assertEqual(artifacts[1].checksum_url, f"{base_dl}/SHA256SUMS")
        self.assertFalse(artifacts[0].is_prerelease)

        _, _, headers = client.calls[0]
        self.assertEqual(headers["Accept"], "application/vnd.github+json")
        self.assertEqual(headers["X-GitHub-Api-Version"], "2022-11-28")
        self.assertEqual(headers["Authorization"], "Bearer ghp_testtoken123")

    def test_token_from_env_and_403_rate_limit_mentions_github_token(self) -> None:
        client = FakeHttpClient(
            json_routes={
                "https://api.github.com/repos/acme/app/releases?per_page=15": NetworkError(
                    "HTTP_ERROR",
                    "HTTP 403 Forbidden",
                    details={"status": 403},
                )
            }
        )
        with patch.dict(os.environ, {"GITHUB_TOKEN": "env_tok"}, clear=False):
            with self.assertRaises(NetworkError) as ctx:
                resolve_github_artifacts("https://github.com/acme/app", client)  # type: ignore[arg-type]
        self.assertIn("GITHUB_TOKEN", ctx.exception.message)
        self.assertEqual(client.calls[0][2]["Authorization"], "Bearer env_tok")

    def test_tag_endpoint_and_pagination_link_next(self) -> None:
        tagged_client = FakeHttpClient(
            json_routes={
                "https://api.github.com/repos/acme/tool/releases/tags/v1.5.0": {
                    "tag_name": "v1.5.0",
                    "draft": False,
                    "prerelease": False,
                    "assets": [
                        {
                            "name": "tool-1.5.0-x86_64.tar.gz",
                            "browser_download_url": "https://github.com/acme/tool/releases/download/v1.5.0/tool-1.5.0-x86_64.tar.gz",
                            "size": 500,
                        }
                    ],
                }
            }
        )
        tagged = resolve_github_artifacts(
            "https://github.com/acme/tool/releases/tag/v1.5.0",
            tagged_client,  # type: ignore[arg-type]
        )
        self.assertEqual(len(tagged), 1)
        self.assertEqual(tagged[0].version_hint, "1.5.0")
        self.assertEqual(
            tagged_client.calls[0][1],
            "https://api.github.com/repos/acme/tool/releases/tags/v1.5.0",
        )

        page1 = "https://api.github.com/repos/acme/tool/releases?per_page=15"
        page2 = "https://api.github.com/repos/acme/tool/releases?per_page=15&page=2"
        page_client = FakeHttpClient(
            json_routes={
                page1: (
                    [
                        {
                            "tag_name": "v2.0.0",
                            "draft": False,
                            "prerelease": False,
                            "assets": [
                                {
                                    "name": "tool-2.0.0-macos.dmg",
                                    "browser_download_url": "https://github.com/acme/tool/releases/download/v2.0.0/tool-2.0.0-macos.dmg",
                                    "size": 100,
                                },
                                {
                                    "name": "tool-2.0.0-win64.exe",
                                    "browser_download_url": "https://github.com/acme/tool/releases/download/v2.0.0/tool-2.0.0-win64.exe",
                                    "size": 100,
                                },
                            ],
                        }
                    ],
                    {"Link": f'<{page2}>; rel="next", <https://api.github.com/repos/acme/tool/releases?per_page=15&page=5>; rel="last"'},
                ),
                page2: (
                    [
                        {
                            "tag_name": "v1.9.0",
                            "draft": False,
                            "prerelease": False,
                            "assets": [
                                {
                                    "name": "tool-1.9.0-x86_64.tar.xz",
                                    "browser_download_url": "https://github.com/acme/tool/releases/download/v1.9.0/tool-1.9.0-x86_64.tar.xz",
                                    "size": 900,
                                }
                            ],
                        }
                    ],
                    {},
                ),
            }
        )
        paged = resolve_github_artifacts("https://github.com/acme/tool", page_client)  # type: ignore[arg-type]
        self.assertEqual(len(paged), 1)
        self.assertEqual(paged[0].filename, "tool-1.9.0-x86_64.tar.xz")
        self.assertEqual(len(page_client.calls), 2)
        self.assertEqual(page_client.calls[1][1], page2)


class TestGitLabAndForgejoProviders(unittest.TestCase):
    def test_gitlab_nested_group_resolves_x86_64_and_aarch64(self) -> None:
        endpoint = "https://gitlab.com/api/v4/projects/org%2Fsub%2Fapp/releases?per_page=10"
        client = FakeHttpClient(
            json_routes={
                endpoint: [
                    {
                        "tag_name": "v3.2.1",
                        "assets": {
                            "links": [
                                {
                                    "name": "Linux x86_64 archive",
                                    "direct_asset_url": "https://gitlab.com/org/sub/app/-/releases/v3.2.1/downloads/app-3.2.1-x86_64.tar.gz",
                                },
                                {
                                    "name": "app-3.2.1-x86_64.tar.gz.sha256",
                                    "direct_asset_url": "https://gitlab.com/org/sub/app/-/releases/v3.2.1/downloads/app-3.2.1-x86_64.tar.gz.sha256",
                                },
                                {
                                    "name": "app-3.2.1-aarch64.AppImage",
                                    "url": "https://gitlab.com/org/sub/app/-/releases/v3.2.1/downloads/app-3.2.1-aarch64.AppImage",
                                },
                                {
                                    "name": "app-3.2.1-darwin-arm64.dmg",
                                    "direct_asset_url": "https://gitlab.com/org/sub/app/-/releases/v3.2.1/downloads/app-3.2.1-darwin-arm64.dmg",
                                },
                                {
                                    "name": "SHA256SUMS",
                                    "direct_asset_url": "https://gitlab.com/org/sub/app/-/releases/v3.2.1/downloads/SHA256SUMS",
                                },
                            ]
                        },
                    }
                ]
            }
        )

        artifacts = resolve_gitlab_artifacts("https://gitlab.com/org/sub/app", client)  # type: ignore[arg-type]
        self.assertEqual(len(artifacts), 2)
        self.assertEqual(artifacts[0].filename, "app-3.2.1-x86_64.tar.gz")
        self.assertEqual(artifacts[0].arch, "x86_64")
        self.assertEqual(artifacts[0].version_hint, "3.2.1")
        self.assertEqual(artifacts[0].provider, "gitlab")
        self.assertEqual(
            artifacts[0].checksum_url,
            "https://gitlab.com/org/sub/app/-/releases/v3.2.1/downloads/app-3.2.1-x86_64.tar.gz.sha256",
        )
        self.assertEqual(artifacts[1].filename, "app-3.2.1-aarch64.AppImage")
        self.assertEqual(artifacts[1].arch, "aarch64")
        self.assertEqual(
            artifacts[1].checksum_url,
            "https://gitlab.com/org/sub/app/-/releases/v3.2.1/downloads/SHA256SUMS",
        )

    def test_codeberg_forgejo_resolves_x86_64_and_aarch64(self) -> None:
        endpoint = "https://codeberg.org/api/v1/repos/dev/editor/releases?limit=10"
        base_dl = "https://codeberg.org/dev/editor/releases/download/v4.0.0"
        client = FakeHttpClient(
            json_routes={
                endpoint: [
                    {
                        "tag_name": "v4.1.0",
                        "draft": True,
                        "prerelease": False,
                        "assets": [
                            {
                                "name": "editor-4.1.0-x86_64.AppImage",
                                "browser_download_url": f"{base_dl}/editor-4.1.0-x86_64.AppImage",
                                "size": 10,
                            }
                        ],
                    },
                    {
                        "tag_name": "v4.0.0",
                        "draft": False,
                        "prerelease": False,
                        "assets": [
                            {
                                "name": "editor-4.0.0-x86_64.tar.zst",
                                "browser_download_url": f"{base_dl}/editor-4.0.0-x86_64.tar.zst",
                                "size": 2048,
                            },
                            {
                                "name": "editor-4.0.0-aarch64.tar.zst",
                                "browser_download_url": f"{base_dl}/editor-4.0.0-aarch64.tar.zst",
                                "size": 1999,
                            },
                            {
                                "name": "editor-4.0.0-win64.exe",
                                "browser_download_url": f"{base_dl}/editor-4.0.0-win64.exe",
                                "size": 3000,
                            },
                            {
                                "name": "SHA256SUMS",
                                "browser_download_url": f"{base_dl}/SHA256SUMS",
                                "size": 128,
                            },
                        ],
                    },
                ]
            }
        )

        artifacts = resolve_forgejo_artifacts("https://codeberg.org/dev/editor", client)  # type: ignore[arg-type]
        self.assertEqual(
            [(a.filename, a.arch, a.pkg_format, a.content_length, a.provider) for a in artifacts],
            [
                ("editor-4.0.0-x86_64.tar.zst", "x86_64", "tar.zst", 2048, "forgejo"),
                ("editor-4.0.0-aarch64.tar.zst", "aarch64", "tar.zst", 1999, "forgejo"),
            ],
        )
        self.assertEqual(artifacts[0].checksum_url, f"{base_dl}/SHA256SUMS")
        self.assertEqual(artifacts[0].version_hint, "4.0.0")


class TestJetBrainsProvider(unittest.TestCase):
    def test_toolbox_app_preserves_four_part_version_and_checksum(self) -> None:
        endpoint = "https://data.services.jetbrains.com/products/releases?code=TBA&latest=true&type=release"
        client = FakeHttpClient(
            json_routes={
                endpoint: {
                    "TBA": [
                        {
                            "version": "3.10.1",
                            "build": "3.10.1.90348",
                            "downloads": {
                                "linux": {
                                    "link": "https://download.jetbrains.com/toolbox/jetbrains-toolbox-3.10.1.90348.tar.gz",
                                    "size": 85_000_000,
                                    "checksumLink": "https://download.jetbrains.com/toolbox/jetbrains-toolbox-3.10.1.90348.tar.gz.sha256",
                                },
                                "linuxARM64": {
                                    "link": "https://download.jetbrains.com/toolbox/jetbrains-toolbox-3.10.1.90348-arm64.tar.gz",
                                    "size": 84_000_000,
                                    "checksumLink": "https://download.jetbrains.com/toolbox/jetbrains-toolbox-3.10.1.90348-arm64.tar.gz.sha256",
                                },
                            },
                        }
                    ]
                }
            }
        )

        artifacts = resolve_jetbrains_artifacts(
            "https://www.jetbrains.com/toolbox-app/download/download-thanks.html?platform=linux",
            client,  # type: ignore[arg-type]
        )
        self.assertEqual(len(artifacts), 2)
        self.assertEqual(artifacts[0].arch, "x86_64")
        self.assertEqual(artifacts[0].version_hint, "3.10.1.90348")
        self.assertEqual(artifacts[0].content_length, 85_000_000)
        self.assertEqual(
            artifacts[0].checksum_url,
            "https://download.jetbrains.com/toolbox/jetbrains-toolbox-3.10.1.90348.tar.gz.sha256",
        )
        self.assertEqual(artifacts[0].provider, "jetbrains")
        self.assertEqual(artifacts[1].arch, "aarch64")
        self.assertEqual(artifacts[1].version_hint, "3.10.1.90348")


class TestRegistryAndSelection(unittest.TestCase):
    def test_select_update_artifact_format_before_slug_arch_and_stable(self) -> None:
        app = _make_app_state(slug="antigravity", orig_slug="antigravity", pkg_format="tar.gz", arch="x86_64")
        appimage = ResolvedArtifact(
            download_url="https://example.com/Antigravity.AppImage",
            source_url=app.source_url,
            filename="Antigravity.AppImage",
            pkg_format="AppImage",
            arch="x86_64",
            version_hint="2.0.0",
            provider="github",
        )
        targz = ResolvedArtifact(
            download_url="https://example.com/Antigravity.tar.gz",
            source_url=app.source_url,
            filename="Antigravity.tar.gz",
            pkg_format="tar.gz",
            arch="x86_64",
            version_hint="2.0.0",
            provider="github",
        )
        self.assertEqual(select_update_artifact([appimage, targz], app, "x86_64"), targz)

        # Format strictly beats exact slug match
        other_targz = ResolvedArtifact(
            download_url="https://example.com/other-2.0.0-x86_64.tar.gz",
            source_url=app.source_url,
            filename="other-2.0.0-x86_64.tar.gz",
            pkg_format="tar.gz",
            arch="x86_64",
            version_hint="2.0.0",
            provider="github",
        )
        self.assertEqual(select_update_artifact([appimage, other_targz], app, "x86_64"), other_targz)

        # Prefer x86_64 over aarch64 (and reject incompatible concrete arch)
        arm_targz = ResolvedArtifact(
            download_url="https://example.com/antigravity-2.0.0-aarch64.tar.gz",
            source_url=app.source_url,
            filename="antigravity-2.0.0-aarch64.tar.gz",
            pkg_format="tar.gz",
            arch="aarch64",
            version_hint="2.0.0",
            provider="github",
        )
        self.assertEqual(select_update_artifact([arm_targz, other_targz], app, "x86_64"), other_targz)
        self.assertIsNone(select_update_artifact([arm_targz], app, "x86_64"))

        # Prefer stable over prerelease
        pre_targz = ResolvedArtifact(
            download_url="https://example.com/Antigravity.tar.gz",
            source_url=app.source_url,
            filename="Antigravity.tar.gz",
            pkg_format="tar.gz",
            arch="x86_64",
            version_hint="2.1.0rc1",
            provider="github",
            is_prerelease=True,
        )
        self.assertEqual(select_update_artifact([pre_targz, targz], app, "x86_64"), targz)

    def test_select_update_artifact_prefers_exact_format_even_with_unknown_arch(self) -> None:
        app = _make_app_state(slug="antigravity", orig_slug="antigravity", pkg_format="tar.gz", arch="x86_64")
        appimage_x64 = ResolvedArtifact(
            download_url="https://example.com/Antigravity-x86_64.AppImage",
            source_url=app.source_url,
            filename="Antigravity-x86_64.AppImage",
            pkg_format="AppImage",
            arch="x86_64",
            version_hint="2.0.0",
            provider="github",
        )
        targz_unknown = ResolvedArtifact(
            download_url="https://example.com/Antigravity.tar.gz",
            source_url=app.source_url,
            filename="Antigravity.tar.gz",
            pkg_format="tar.gz",
            arch="unknown",
            version_hint="2.0.0",
            provider="github",
        )
        self.assertEqual(select_update_artifact([appimage_x64, targz_unknown], app, "x86_64"), targz_unknown)

    def test_resolve_artifacts_direct_and_lazy_html_crawler(self) -> None:
        direct_url = "https://cdn.example.com/releases/foo-1.2.3-x86_64.tar.xz"
        client = FakeHttpClient(
            probe_routes={
                direct_url: HttpResponse(
                    url=direct_url,
                    status=200,
                    headers={},
                    body=b"",
                    etag='"abc"',
                    last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                    content_length=4096,
                    content_disposition_filename="foo-1.2.3-x86_64.tar.xz",
                )
            }
        )
        direct = resolve_artifacts(direct_url, client)  # type: ignore[arg-type]
        self.assertEqual(len(direct), 1)
        self.assertEqual(direct[0].provider, "direct")
        self.assertEqual(direct[0].etag, '"abc"')
        self.assertEqual(direct[0].content_length, 4096)
        self.assertEqual(direct[0].version_hint, "1.2.3")

        sentinel = [
            ResolvedArtifact(
                download_url="https://vendor.example.com/app-2.0.0.tar.gz",
                source_url="https://vendor.example.com/download",
                filename="app-2.0.0.tar.gz",
                pkg_format="tar.gz",
                arch="x86_64",
                version_hint="2.0.0",
                provider="html",
            )
        ]
        fake_mod = type("FakeHtmlMod", (), {"resolve_html_artifacts": staticmethod(lambda url, c: sentinel)})
        with patch.dict(sys.modules, {"pkgapps.providers.html_crawler": fake_mod}):
            crawled = resolve_artifacts("https://vendor.example.com/download", client)  # type: ignore[arg-type]
        self.assertEqual(crawled, sentinel)


if __name__ == "__main__":
    unittest.main()
