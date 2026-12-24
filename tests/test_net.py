from __future__ import annotations

import hashlib
import http.server
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path

from pkgapps.errors import NetworkError, ValidationError
from pkgapps.net import (
    HttpClient,
    detect_arch,
    detect_package_format,
    host_arch,
    is_non_linux_artifact,
    parse_content_disposition_filename,
)


class _TestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_HEAD(self) -> None:  # noqa: N802
        if self.path == "/redirect-to-disp":
            self.send_response(302)
            self.send_header("Location", "/download/12345")
            self.end_headers()
            return
        if self.path == "/download/12345":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="MyApp-2.0.AppImage"')
            self.send_header("ETag", '"etag-123"')
            self.send_header("Last-Modified", "Tue, 22 Dec 2026 21:57:00 GMT")
            self.send_header("Content-Length", "1024")
            self.end_headers()
            return
        if self.path == "/no-head-ignore-range":
            self.send_response(405)
            self.end_headers()
            return
        if self.path == "/ok-text":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            return
        if self.path == "/rate-limit":
            self.send_response(429)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/redirect-to-disp":
            self.send_response(302)
            self.send_header("Location", "/download/12345")
            self.end_headers()
            return
        if self.path == "/download/12345":
            data = b"fake-appimage-bytes"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="MyApp-2.0.AppImage"')
            self.send_header("ETag", '"etag-123"')
            self.send_header("Last-Modified", "Tue, 22 Dec 2026 21:57:00 GMT")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/no-head-ignore-range":
            # Server ignores Range and sends 1 MiB body with 200 OK
            payload = b"X" * (1024 * 1024)
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("ETag", '"etag-big"')
            self.send_header("Last-Modified", "Wed, 23 Dec 2026 10:00:00 GMT")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.path == "/ok-json":
            data = b'{"tag_name":"v1.2.3","assets":[]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/github-limit":
            data = b'{"message":"API rate limit exceeded"}'
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-RateLimit-Remaining", "0")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()


class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class NetHelpersTests(unittest.TestCase):
    def test_parse_content_disposition_filename_and_sanitization(self) -> None:
        self.assertEqual(
            parse_content_disposition_filename('attachment; filename="MyApp-2.0.AppImage"'),
            "MyApp-2.0.AppImage",
        )
        self.assertEqual(
            parse_content_disposition_filename("attachment; filename*=UTF-8''Cool%20App-1.0.tar.gz"),
            "Cool App-1.0.tar.gz",
        )
        self.assertEqual(
            parse_content_disposition_filename('attachment; filename="../../evil.tar.gz"'),
            "evil.tar.gz",
        )
        self.assertEqual(
            parse_content_disposition_filename('attachment; filename="..\\..\\win.tar.xz"'),
            "win.tar.xz",
        )
        self.assertIsNone(parse_content_disposition_filename("inline"))
        self.assertIsNone(parse_content_disposition_filename(""))

    def test_detect_package_format_case_insensitive_and_strict(self) -> None:
        self.assertEqual(detect_package_format("foo.appimage"), "AppImage")
        self.assertEqual(detect_package_format("foo.AppImage?token=1"), "AppImage")
        self.assertEqual(detect_package_format("foo.TAR.ZST"), "tar.zst")
        self.assertEqual(detect_package_format("foo.tgz"), "tar.gz")
        self.assertEqual(detect_package_format("foo.txz"), "tar.xz")
        self.assertEqual(detect_package_format("foo.tbz2"), "tar.bz2")
        self.assertIsNone(detect_package_format("foo.deb"))
        self.assertIsNone(detect_package_format("https://example.com/download"))

    def test_detect_arch_and_non_linux_filters(self) -> None:
        self.assertEqual(detect_arch("app-1.0-x86_64.AppImage"), "x86_64")
        self.assertEqual(detect_arch("app-1.0-amd64.tar.gz"), "x86_64")
        self.assertEqual(detect_arch("app-1.0-aarch64.tar.gz"), "aarch64")
        self.assertEqual(detect_arch("app-1.0-arm64.AppImage"), "aarch64")
        self.assertEqual(detect_arch("app-1.0-armv7.tar.gz"), "armv7h")
        self.assertEqual(detect_arch("app-1.0-armhf.tar.gz"), "armv7h")
        self.assertEqual(detect_arch("app-1.0-i686.tar.gz"), "i686")
        self.assertEqual(detect_arch("app-1.0-linux.tar.gz"), "unknown")
        self.assertIn(host_arch(), {"x86_64", "aarch64", "armv7h", "i686"})

        self.assertTrue(is_non_linux_artifact("app-1.0-macos.dmg"))
        self.assertTrue(is_non_linux_artifact("app-1.0-win32.exe"))
        self.assertTrue(is_non_linux_artifact("app-1.0.deb"))
        self.assertTrue(is_non_linux_artifact("app-1.0.tar.gz.sha256"))
        self.assertFalse(is_non_linux_artifact("sourcegit-2.1.0-linux-x86_64.AppImage"))


class HttpClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = _ThreadedServer(("127.0.0.1", 0), _TestHandler)
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def test_blocks_http_by_default_and_allows_when_enabled(self) -> None:
        strict_client = HttpClient(allow_http=False, max_retries=0)
        with self.assertRaises(ValidationError) as ctx:
            strict_client.probe(f"{self.base_url}/download/12345")
        self.assertEqual(ctx.exception.code, "INSECURE_HTTP")

        permissive = HttpClient(allow_http=True, max_retries=0)
        resp = permissive.probe(f"{self.base_url}/redirect-to-disp")
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.url.endswith("/download/12345"))
        self.assertEqual(resp.content_disposition_filename, "MyApp-2.0.AppImage")
        self.assertEqual(detect_package_format(resp.content_disposition_filename or ""), "AppImage")
        self.assertEqual(resp.etag, '"etag-123"')
        self.assertEqual(resp.content_length, 1024)

    def test_probe_falls_back_to_range_get_and_reads_at_most_one_byte(self) -> None:
        client = HttpClient(allow_http=True, max_retries=0)
        resp = client.probe(f"{self.base_url}/no-head-ignore-range")
        self.assertEqual(resp.status, 200)
        self.assertLessEqual(len(resp.body), 1)
        self.assertEqual(resp.etag, '"etag-big"')
        self.assertEqual(resp.content_length, 1024 * 1024)
        self.assertEqual(resp.last_modified, "Wed, 23 Dec 2026 10:00:00 GMT")

    def test_fetch_json_and_github_rate_limit_error(self) -> None:
        client = HttpClient(allow_http=True, max_retries=0)
        data, resp = client.fetch_json(f"{self.base_url}/ok-json")
        self.assertEqual(resp.status, 200)
        self.assertEqual(data["tag_name"], "v1.2.3")

        with self.assertRaises(NetworkError) as ctx:
            client.fetch_json(f"{self.base_url}/github-limit")
        self.assertEqual(ctx.exception.code, "HTTP_ERROR")
        self.assertIn("GITHUB_TOKEN", ctx.exception.message)

    def test_blocks_https_to_http_redirect_downgrade(self) -> None:
        import urllib.request
        from pkgapps.net import _ValidatingRedirectHandler

        handler = _ValidatingRedirectHandler(allow_http=False)
        req = urllib.request.Request("https://example.com/start")
        with self.assertRaises(ValidationError) as ctx:
            handler.redirect_request(req, None, 302, "Found", {}, "http://example.com/downgrade")
        self.assertEqual(ctx.exception.code, "INSECURE_HTTP")

    def test_download_file_computes_sha256_and_cleans_part_on_error(self) -> None:
        client = HttpClient(allow_http=True, max_retries=0)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "app.AppImage"
            out_path, sha256_hex, resp = client.download_file(f"{self.base_url}/redirect-to-disp", dest)
            self.assertEqual(out_path, dest)
            self.assertEqual(dest.read_bytes(), b"fake-appimage-bytes")
            self.assertEqual(sha256_hex, hashlib.sha256(b"fake-appimage-bytes").hexdigest())
            self.assertEqual(resp.content_disposition_filename, "MyApp-2.0.AppImage")
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

            missing_dest = Path(tmp) / "missing.tar.gz"
            with self.assertRaises(NetworkError):
                client.download_file(f"{self.base_url}/does-not-exist", missing_dest)
            self.assertFalse(missing_dest.exists())
            self.assertEqual(list(Path(tmp).glob("*.part")), [])


if __name__ == "__main__":
    unittest.main()
