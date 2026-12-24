from __future__ import annotations

import http.server
import socketserver
import threading
import unittest
from unittest import mock
from urllib.parse import unquote

from pkgapps.errors import NetworkError, ValidationError
from pkgapps.net import HttpClient, HttpResponse
from pkgapps.providers.html_crawler import (
    normalize_host,
    resolve_html_artifacts,
)


class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class _CrawlerFixtureState:
    def __init__(self) -> None:
        self.requested_paths: list[str] = []
        self.lock = threading.Lock()
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}

    def record(self, method: str, path: str) -> None:
        with self.lock:
            self.requested_paths.append(f"{method} {path}")


def _make_handler(state: _CrawlerFixtureState) -> type[http.server.BaseHTTPRequestHandler]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _serve(self, method: str) -> None:
            state.record(method, self.path)
            entry = state.routes.get(self.path)
            if entry is None:
                entry = state.routes.get(unquote(self.path))
            if entry is None:
                self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                if method == "GET":
                    self.wfile.write(b"<html><body>Not Found</body></html>")
                return
            status, headers, body = entry
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            if "Content-Length" not in headers and status not in {301, 302, 303, 307, 308}:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if method == "GET" and body and status not in {301, 302, 303, 307, 308}:
                self.wfile.write(body)

        def do_HEAD(self) -> None:  # noqa: N802
            self._serve("HEAD")

        def do_GET(self) -> None:  # noqa: N802
            self._serve("GET")

    return _Handler


class _FakeHttpClient:
    """In-memory HttpClient double that records all requested URLs with zero network I/O."""

    def __init__(
        self,
        *,
        get_responses: dict[str, HttpResponse] | None = None,
        probe_responses: dict[str, HttpResponse] | None = None,
        probe_errors: dict[str, Exception] | None = None,
    ) -> None:
        self.get_responses = get_responses or {}
        self.probe_responses = probe_responses or {}
        self.probe_errors = probe_errors or {}
        self.fetched_urls: list[str] = []
        self.probed_urls: list[str] = []
        self._lock = threading.Lock()

    def fetch_text(self, url: str) -> HttpResponse:
        with self._lock:
            self.fetched_urls.append(url)
        if url in self.get_responses:
            return self.get_responses[url]
        raise NetworkError("HTTP_ERROR", f"HTTP 404 for {url}", details={"url": url, "status": 404})

    def probe(self, url: str) -> HttpResponse:
        with self._lock:
            self.probed_urls.append(url)
        if url in self.probe_errors:
            raise self.probe_errors[url]
        if url in self.probe_responses:
            return self.probe_responses[url]
        if url in self.get_responses:
            return self.get_responses[url]
        raise NetworkError("HTTP_ERROR", f"HTTP 404 for {url}", details={"url": url, "status": 404})


class HtmlCrawlerLocalServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _CrawlerFixtureState()
        self.server = _ThreadedServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = HttpClient(allow_http=True, max_retries=0)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_parses_single_double_protocol_relative_and_relative_links(self) -> None:
        html = f"""<!doctype html>
        <html><body>
          <a href='//127.0.0.1:{self.port}/cdn/app.tar.gz'>CDN Single</a>
          <a href="./downloads/app-1.2.tar.xz">Relative Double</a>
          <button data-url="{self.base}/bin/tool-2.0-linux-x86_64.AppImage">Button</button>
          <script>
            const alt = '../mirror/alt-3.4.tgz';
          </script>
        </body></html>
        """.encode()
        self.state.routes["/apps/index.html"] = (
            200,
            {"Content-Type": "text/html; charset=utf-8"},
            html,
        )
        self.state.routes["/cdn/app.tar.gz"] = (
            200,
            {"Content-Type": "application/gzip", "ETag": '"e1"', "Content-Length": "111"},
            b"",
        )
        self.state.routes["/apps/downloads/app-1.2.tar.xz"] = (
            200,
            {"Content-Type": "application/x-xz", "ETag": '"e2"', "Content-Length": "222"},
            b"",
        )
        self.state.routes["/bin/tool-2.0-linux-x86_64.AppImage"] = (
            200,
            {"Content-Type": "application/octet-stream", "ETag": '"e3"', "Content-Length": "333"},
            b"",
        )
        self.state.routes["/mirror/alt-3.4.tgz"] = (
            200,
            {"Content-Type": "application/gzip", "ETag": '"e4"', "Content-Length": "444"},
            b"",
        )

        artifacts = resolve_html_artifacts(f"{self.base}/apps/index.html", self.client)
        by_url = {art.download_url: art for art in artifacts}

        self.assertEqual(
            set(by_url.keys()),
            {
                f"{self.base}/cdn/app.tar.gz",
                f"{self.base}/apps/downloads/app-1.2.tar.xz",
                f"{self.base}/bin/tool-2.0-linux-x86_64.AppImage",
                f"{self.base}/mirror/alt-3.4.tgz",
            },
        )
        self.assertEqual(by_url[f"{self.base}/cdn/app.tar.gz"].pkg_format, "tar.gz")
        self.assertEqual(by_url[f"{self.base}/apps/downloads/app-1.2.tar.xz"].pkg_format, "tar.xz")
        self.assertEqual(by_url[f"{self.base}/apps/downloads/app-1.2.tar.xz"].version_hint, "1.2")
        self.assertEqual(by_url[f"{self.base}/bin/tool-2.0-linux-x86_64.AppImage"].pkg_format, "AppImage")
        self.assertEqual(by_url[f"{self.base}/bin/tool-2.0-linux-x86_64.AppImage"].arch, "x86_64")
        self.assertEqual(by_url[f"{self.base}/mirror/alt-3.4.tgz"].pkg_format, "tar.gz")
        self.assertEqual(by_url[f"{self.base}/mirror/alt-3.4.tgz"].version_hint, "3.4")
        self.assertTrue(all(art.provider == "html" for art in artifacts))

    def test_spa_scans_prioritized_astro_js_even_with_dummy_html_redirect(self) -> None:
        script_tags = []
        for idx in range(1, 17):
            if idx == 12:
                name = "page-download.xyz.js"
                script_body = (
                    f'export const url = "{self.base}/files/spa-app-4.5.0-linux-x86_64.tar.gz";'
                ).encode()
            else:
                name = f"aaa-vendor-{idx:02d}.js"
                script_body = b"console.log('no downloads here');"
            script_tags.append(f'<script type="module" src="/_astro/{name}"></script>')
            self.state.routes[f"/_astro/{name}"] = (
                200,
                {"Content-Type": "application/javascript"},
                script_body,
            )

        html = (
            "<!doctype html><html><head>"
            + "".join(script_tags)
            + '</head><body><a href="/download/linux">Download Linux</a></body></html>'
        ).encode()
        self.state.routes["/"] = (200, {"Content-Type": "text/html; charset=utf-8"}, html)
        self.state.routes["/download/linux"] = (
            200,
            {"Content-Type": "text/html; charset=utf-8"},
            b"<html><body>Not actually a binary</body></html>",
        )
        self.state.routes["/files/spa-app-4.5.0-linux-x86_64.tar.gz"] = (
            200,
            {"Content-Type": "application/gzip", "Content-Length": "9876"},
            b"",
        )

        # Even with max_scripts=5, page-download.xyz.js must be prioritized ahead of aaa-vendor-*.js.
        artifacts = resolve_html_artifacts(f"{self.base}/", self.client, max_scripts=5)
        self.assertEqual(len(artifacts), 1)
        art = artifacts[0]
        self.assertEqual(art.download_url, f"{self.base}/files/spa-app-4.5.0-linux-x86_64.tar.gz")
        self.assertEqual(art.pkg_format, "tar.gz")
        self.assertEqual(art.arch, "x86_64")
        self.assertEqual(art.version_hint, "4.5.0")

    def test_no_vendor_url_synthesis_from_version_string(self) -> None:
        html = b"<html><body><p>Build 2.43.0-5263520628080640 released today.</p></body></html>"
        fake = _FakeHttpClient(
            get_responses={
                "https://127.0.0.1/page": HttpResponse(
                    url="https://127.0.0.1/page",
                    status=200,
                    headers={"Content-Type": "text/html"},
                    body=html,
                    content_type="text/html",
                )
            },
            probe_responses={
                "https://127.0.0.1/page": HttpResponse(
                    url="https://127.0.0.1/page",
                    status=200,
                    headers={"Content-Type": "text/html"},
                    body=b"",
                    content_type="text/html",
                )
            },
        )
        artifacts = resolve_html_artifacts("https://127.0.0.1/page", fake)  # type: ignore[arg-type]
        self.assertEqual(artifacts, [])
        all_urls = fake.fetched_urls + fake.probed_urls
        self.assertFalse(any("edgedl.me.gvt1.com" in u for u in all_urls), all_urls)
        self.assertFalse(any("storage.googleapis.com" in u for u in all_urls), all_urls)

    def test_redirect_preserves_content_disposition_filename_format_and_version(self) -> None:
        self.state.routes["/"] = (
            200,
            {"Content-Type": "text/html; charset=utf-8"},
            b'<html><body><a href="/api/dl?os=linux&amp;format=appimage">Get Linux</a></body></html>',
        )
        self.state.routes["/api/dl?os=linux&format=appimage"] = (
            302,
            {"Location": "/blob/998877"},
            b"",
        )
        self.state.routes["/blob/998877"] = (
            200,
            {
                "Content-Type": "application/octet-stream",
                "Content-Disposition": 'attachment; filename="CustomTool-3.0.appimage"',
                "ETag": '"cd-etag"',
                "Last-Modified": "Wed, 23 Dec 2026 12:00:00 GMT",
                "Content-Length": "4096",
            },
            b"",
        )

        artifacts = resolve_html_artifacts(f"{self.base}/", self.client)
        self.assertEqual(len(artifacts), 1)
        art = artifacts[0]
        self.assertEqual(art.download_url, f"{self.base}/blob/998877")
        self.assertEqual(art.filename, "CustomTool-3.0.appimage")
        self.assertEqual(art.pkg_format, "AppImage")
        self.assertEqual(art.version_hint, "3.0")
        self.assertEqual(art.etag, '"cd-etag"')
        self.assertEqual(art.content_length, 4096)

    def test_direct_initial_url_returns_immediately_without_crawling(self) -> None:
        self.state.routes["/direct/tool-1.0-x86_64.tar.zst"] = (
            200,
            {"Content-Type": "application/zstd", "Content-Length": "512"},
            b"",
        )
        artifacts = resolve_html_artifacts(f"{self.base}/direct/tool-1.0-x86_64.tar.zst", self.client)
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].pkg_format, "tar.zst")
        self.assertEqual(artifacts[0].version_hint, "1.0")
        self.assertEqual(artifacts[0].arch, "x86_64")
        self.assertEqual(len(self.state.requested_paths), 1)
        self.assertTrue(self.state.requested_paths[0].startswith("HEAD "))


class HtmlCrawlerLogicTests(unittest.TestCase):
    def test_normalize_host_strips_single_www_and_trailing_dot(self) -> None:
        self.assertEqual(normalize_host("www.example.com"), "example.com")
        self.assertEqual(normalize_host("EXAMPLE.COM."), "example.com")
        self.assertEqual(normalize_host("example.com"), "example.com")
        self.assertEqual(normalize_host("cdn.example.com"), "cdn.example.com")
        self.assertEqual(normalize_host("127.0.0.1"), "127.0.0.1")

    def test_subpage_crawl_normalizes_www_and_aggregates_past_arm64_only_subpage(self) -> None:
        root_url = "https://www.example.com/"
        arm_page = "https://example.com/linux"
        x64_page = "https://example.com/downloads"
        arm_pkg = "https://cdn.example.com/app-2.0.0-aarch64.tar.gz"
        x64_pkg = "https://cdn.example.com/app-2.0.0-x86_64.tar.gz"
        other_host_page = "https://evil.example.org/download"

        get_responses = {
            root_url: HttpResponse(
                url=root_url,
                status=200,
                headers={"Content-Type": "text/html"},
                body=(
                    f'<a href="{arm_page}">Linux ARM</a>'
                    f'<a href="{x64_page}">Downloads</a>'
                    f'<a href="{other_host_page}">External</a>'
                ).encode(),
                content_type="text/html",
            ),
            arm_page: HttpResponse(
                url=arm_page,
                status=200,
                headers={"Content-Type": "text/html"},
                body=f'<a href="{arm_pkg}">ARM64</a>'.encode(),
                content_type="text/html",
            ),
            x64_page: HttpResponse(
                url=x64_page,
                status=200,
                headers={"Content-Type": "text/html"},
                body=f'<a href="{x64_pkg}">x86_64</a>'.encode(),
                content_type="text/html",
            ),
        }
        probe_responses = {
            root_url: HttpResponse(url=root_url, status=200, headers={}, body=b"", content_type="text/html"),
            arm_pkg: HttpResponse(
                url=arm_pkg, status=200, headers={}, body=b"", content_type="application/gzip"
            ),
            x64_pkg: HttpResponse(
                url=x64_pkg, status=200, headers={}, body=b"", content_type="application/gzip"
            ),
        }
        fake = _FakeHttpClient(get_responses=get_responses, probe_responses=probe_responses)

        with mock.patch("pkgapps.providers.html_crawler.host_arch", return_value="x86_64"):
            artifacts = resolve_html_artifacts(root_url, fake)  # type: ignore[arg-type]

        by_arch = {art.arch: art for art in artifacts}
        self.assertEqual(set(by_arch.keys()), {"aarch64", "x86_64"})
        self.assertEqual(by_arch["aarch64"].download_url, arm_pkg)
        self.assertEqual(by_arch["x86_64"].download_url, x64_pkg)
        self.assertNotIn(other_host_page, fake.fetched_urls)

        # Verify reverse direction: root on example.com crawling www.example.com subpages.
        rev_root = "https://example.com/"
        rev_sub = "https://www.example.com/releases"
        rev_fake = _FakeHttpClient(
            get_responses={
                rev_root: HttpResponse(
                    url=rev_root,
                    status=200,
                    headers={},
                    body=f'<a href="{rev_sub}">Releases</a>'.encode(),
                    content_type="text/html",
                ),
                rev_sub: HttpResponse(
                    url=rev_sub,
                    status=200,
                    headers={},
                    body=f'<a href="{x64_pkg}">Download</a>'.encode(),
                    content_type="text/html",
                ),
            },
            probe_responses=probe_responses,
        )
        rev_artifacts = resolve_html_artifacts(rev_root, rev_fake)  # type: ignore[arg-type]
        self.assertEqual(len(rev_artifacts), 1)
        self.assertEqual(rev_artifacts[0].download_url, x64_pkg)
        self.assertIn(rev_sub, rev_fake.fetched_urls)

    def test_sanitized_antigravity_download_fixture_resolves_all_linux_candidates(self) -> None:
        base = "https://edgedl.me.gvt1.com/edgedl/release2/j0qc3/antigravity/stable"
        ide_x64 = f"{base}/2.10.0-5643617398816768/linux-x64/Antigravity%20IDE.tar.gz"
        ide_arm = f"{base}/2.10.0-5643617398816768/linux-arm/Antigravity%20IDE.tar.gz"
        app_x64_tar = f"{base}/2.43.0-5263520628080640/linux-x64/Antigravity.tar.gz"
        app_x64_img = f"{base}/2.43.0-5263520628080640/linux-x64/Antigravity.AppImage"
        app_arm_tar = f"{base}/2.43.0-5263520628080640/linux-arm/Antigravity.tar.gz"
        app_arm_img = f"{base}/2.43.0-5263520628080640/linux-arm/Antigravity.AppImage"
        mac_dmg = f"{base}/2.43.0-5263520628080640/darwin-arm64/Antigravity.dmg"
        win_exe = f"{base}/2.43.0-5263520628080640/windows-x64/Antigravity.exe"

        escaped_ide_x64 = ide_x64.replace("%20", " ").replace("/", r"\/")
        escaped_ide_arm = ide_arm.replace("/", r"\u002f")
        html = f"""<!doctype html>
        <html><body>
          <script id="__NEXT_DATA__" type="application/json">
            {{"ide":{{"x64":"{escaped_ide_x64}","arm":"{escaped_ide_arm}"}},
              "app":{{"x64Tar":"{app_x64_tar}","x64Img":"{app_x64_img}",
                      "armTar":"{app_arm_tar}","armImg":"{app_arm_img}",
                      "mac":"{mac_dmg}","win":"{win_exe}"}}}}
          </script>
        </body></html>
        """.encode()

        page_url = "https://antigravity.google/download"
        expected_linux = {
            ide_x64: ("Antigravity IDE.tar.gz", "tar.gz", "x86_64", "2.10.0"),
            ide_arm: ("Antigravity IDE.tar.gz", "tar.gz", "aarch64", "2.10.0"),
            app_x64_tar: ("Antigravity.tar.gz", "tar.gz", "x86_64", "2.43.0"),
            app_x64_img: ("Antigravity.AppImage", "AppImage", "x86_64", "2.43.0"),
            app_arm_tar: ("Antigravity.tar.gz", "tar.gz", "aarch64", "2.43.0"),
            app_arm_img: ("Antigravity.AppImage", "AppImage", "aarch64", "2.43.0"),
        }
        probe_responses = {
            page_url: HttpResponse(url=page_url, status=200, headers={}, body=b"", content_type="text/html"),
        }
        for url, (_fname, fmt, _arch, _ver) in expected_linux.items():
            ctype = "application/gzip" if fmt == "tar.gz" else "application/octet-stream"
            probe_responses[url] = HttpResponse(url=url, status=200, headers={}, body=b"", content_type=ctype)

        fake = _FakeHttpClient(
            get_responses={
                page_url: HttpResponse(
                    url=page_url, status=200, headers={}, body=html, content_type="text/html"
                )
            },
            probe_responses=probe_responses,
            probe_errors={
                "https://dead.example.com/nope.tar.gz": ValidationError("INVALID_URL", "blocked"),
            },
        )
        artifacts = resolve_html_artifacts(page_url, fake)  # type: ignore[arg-type]
        by_url = {art.download_url: art for art in artifacts}

        self.assertEqual(set(by_url.keys()), set(expected_linux.keys()))
        for url, (fname, fmt, arch, ver) in expected_linux.items():
            art = by_url[url]
            self.assertEqual(art.filename, fname)
            self.assertEqual(art.pkg_format, fmt)
            self.assertEqual(art.arch, arch)
            self.assertEqual(art.version_hint, ver)
            self.assertEqual(art.provider, "html")
            self.assertEqual(art.source_url, page_url)
        self.assertNotIn(mac_dmg, fake.probed_urls)
        self.assertNotIn(win_exe, fake.probed_urls)

    def test_redirect_excludes_zip_and_non_linux_and_tolerates_dead_candidates(self) -> None:
        page_url = "https://example.org/get"
        good_url = "https://example.org/files/good-1.5-x86_64.tar.gz"
        dead_url = "https://example.org/files/dead-1.5-x86_64.tar.gz"
        zip_redir = "https://example.org/download/linux/app.zip"
        deb_query_redir = "https://example.org/download?os=linux&format=deb"
        win_redir = "https://example.org/download?platform=windows&format=tar.gz"

        html = (
            f'<a href="{good_url}">Good</a>'
            f'<a href="{dead_url}">Dead</a>'
            f'<a href="{zip_redir}">Zip</a>'
            f'<a href="{deb_query_redir}">Deb</a>'
            f'<a href="{win_redir}">Win</a>'
        ).encode()
        fake = _FakeHttpClient(
            get_responses={
                page_url: HttpResponse(url=page_url, status=200, headers={}, body=html, content_type="text/html")
            },
            probe_responses={
                page_url: HttpResponse(url=page_url, status=200, headers={}, body=b"", content_type="text/html"),
                good_url: HttpResponse(
                    url=good_url, status=200, headers={}, body=b"", content_type="application/gzip"
                ),
            },
            probe_errors={
                dead_url: NetworkError("HTTP_ERROR", "404", details={"status": 404}),
            },
        )
        artifacts = resolve_html_artifacts(page_url, fake)  # type: ignore[arg-type]
        self.assertEqual([art.download_url for art in artifacts], [good_url])
        self.assertNotIn(zip_redir, fake.probed_urls)
        self.assertNotIn(deb_query_redir, fake.probed_urls)
        self.assertNotIn(win_redir, fake.probed_urls)


if __name__ == "__main__":
    unittest.main()
