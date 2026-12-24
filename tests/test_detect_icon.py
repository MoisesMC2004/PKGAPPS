"""Regression tests for magic-byte-validated icon detection and normalization."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from pkgapps.detect_icon import (
    detect_icon_candidates,
    normalize_icon,
    select_best_icon,
    validate_image_bytes,
    validate_image_file,
)
from pkgapps.errors import DetectionError, ValidationError
from pkgapps.models import AppState
from pkgapps.net import HttpClient


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png(width: int, height: int, rgba: tuple[int, int, int, int] = (30, 120, 220, 255)) -> bytes:
    """Build a valid minimal RGBA PNG of the requested dimensions."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    row = b"\x00" + bytes(rgba) * width
    raw = row * height
    idat = zlib.compress(raw, level=1)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _make_svg(color: str = "#2288dd") -> bytes:
    """Build a valid minimal SVG image."""
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">'
        f'<rect width="64" height="64" rx="12" fill="{color}"/>'
        f'<circle cx="32" cy="32" r="16" fill="#ffffff"/>'
        f"</svg>"
    ).encode("utf-8")


def _make_ico(sizes: list[int]) -> bytes:
    """Build a valid multi-frame ICO wrapping embedded PNG images."""
    images = [_make_png(sz, sz, (10 + sz % 200, 100, 200, 255)) for sz in sizes]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries = bytearray()
    for sz, img in zip(sizes, images):
        w_byte = 0 if sz >= 256 else sz
        h_byte = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", w_byte, h_byte, 0, 0, 1, 32, len(img), offset))
        offset += len(img)
    return header + bytes(entries) + b"".join(images)


def _make_webp_stub() -> bytes:
    return b"RIFF\x10\x00\x00\x00WEBPVP8 \x04\x00\x00\x00\x00\x00\x00\x00"


def _build_asar(asar_path: Path, files: dict[str, bytes]) -> None:
    """Create a valid Chromium Pickle ASAR v1 archive for testing."""
    payload = bytearray()
    root_files: dict[str, object] = {}

    def _insert(rel_path: str, meta: dict[str, object]) -> None:
        parts = rel_path.split("/")
        cursor = root_files
        for part in parts[:-1]:
            node = cursor.setdefault(part, {"files": {}})
            assert isinstance(node, dict)
            cursor = node["files"]  # type: ignore[assignment]
        cursor[parts[-1]] = meta

    for rel_path, data in files.items():
        offset = len(payload)
        payload.extend(data)
        _insert(rel_path, {"offset": str(offset), "size": len(data)})

    header_bytes = json.dumps({"files": root_files}).encode("utf-8")
    json_len = len(header_bytes)
    pad_len = (4 - (json_len % 4)) % 4
    padded_json = header_bytes + (b"\x00" * pad_len)
    header_payload_size = 4 + len(padded_json)
    header_pickle_size = 4 + header_payload_size
    prefix = struct.pack("<4I", 4, header_pickle_size, header_payload_size, json_len)
    asar_path.parent.mkdir(parents=True, exist_ok=True)
    asar_path.write_bytes(prefix + padded_json + bytes(payload))


def _make_state(**overrides: object) -> AppState:
    base: dict[str, object] = {
        "slug": "demo",
        "orig_slug": "demo",
        "pretty_name": "Demo",
        "source_url": "https://example.invalid/demo",
        "resolved_url": "https://example.invalid/demo.tar.gz",
        "pkg_format": "tar.gz",
        "arch": "x86_64",
        "pkgver": "1.0.0",
        "pkgrel": "1",
        "rel_bin": "demo",
    }
    base.update(overrides)
    return AppState(**base)  # type: ignore[arg-type]


class _LocalWebServer:
    """Offline ThreadingHTTPServer tracking requested paths."""

    def __init__(self, routes: dict[str, tuple[str, bytes]]) -> None:
        self.routes = routes
        self.requested_paths: list[str] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                server_ref.requested_paths.append(self.path)
                item = server_ref.routes.get(self.path)
                if item is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                ctype, body = item
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _LocalWebServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


class TestValidateImage(unittest.TestCase):
    def test_valid_png_ico_webp_and_svg(self) -> None:
        self.assertEqual(validate_image_bytes(_make_png(256, 256)), ("png", 256, 256))
        self.assertEqual(validate_image_bytes(_make_ico([16, 64, 256])), ("ico", 256, 256))
        self.assertEqual(validate_image_bytes(_make_webp_stub()), ("webp", None, None))
        self.assertEqual(validate_image_bytes(_make_svg()), ("svg", None, None))

    def test_rejects_empty_html_zero_dim_png_and_malformed_svg(self) -> None:
        self.assertIsNone(validate_image_bytes(b""))
        self.assertIsNone(validate_image_bytes(b"<!DOCTYPE html><html><body><svg></svg></body></html>"))
        self.assertIsNone(validate_image_bytes(b"<html><head></head><body>hi</body></html>"))
        self.assertIsNone(validate_image_bytes(b"<head><title>x</title></head>"))
        self.assertIsNone(validate_image_bytes(b"<body>nope</body>"))
        self.assertIsNone(validate_image_bytes(_make_png(0, 128)))
        self.assertIsNone(validate_image_bytes(_make_png(128, 0)))
        self.assertIsNone(validate_image_bytes(b"\x00\x00\x01\x00\x00\x00"))
        self.assertIsNone(validate_image_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'><unclosed"))

    def test_validate_image_file_rejects_disguised_html_and_broken_svg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_png = root / "fake.png"
            fake_png.write_bytes(b"<!doctype html><html><body>Not a PNG</body></html>")
            bad_svg = root / "broken.svg"
            bad_svg.write_bytes(b"<svg><rect width='10'")
            real_png = root / "real.png"
            real_png.write_bytes(_make_png(128, 128))

            self.assertIsNone(validate_image_file(fake_png))
            self.assertIsNone(validate_image_file(bad_svg))
            self.assertIsNone(validate_image_file(root / "missing.png"))
            self.assertEqual(validate_image_file(real_png), ("png", 128, 128))


class TestDetectIconRegressions(unittest.TestCase):
    def test_1_antigravity_app_prefers_asar_icon_png_over_ico_and_web(self) -> None:
        html = (
            b"<!doctype html><html><head>"
            b'<link rel="icon" href="/favicon.svg">'
            b"</head><body>"
            b'<img src="/assets/image/blog/marketplace-logos/canva.svg" alt="Canva">'
            b"</body></html>"
        )
        routes = {
            "/": ("text/html; charset=utf-8", html),
            "/favicon.svg": ("image/svg+xml", _make_svg("#11aa66")),
            "/assets/image/blog/marketplace-logos/canva.svg": ("image/svg+xml", _make_svg("#7d2ae8")),
        }
        with tempfile.TemporaryDirectory() as tmp, _LocalWebServer(routes) as srv:
            app_dir = Path(tmp) / "app"
            staging = Path(tmp) / "staging"
            _build_asar(
                app_dir / "resources" / "app.asar",
                {
                    "icon.png": _make_png(256, 256),
                    "icon.ico": _make_ico([16, 64]),
                },
            )
            client = HttpClient(allow_http=True)
            best = select_best_icon(
                app_dir,
                slug="antigravity",
                pretty_name="Antigravity",
                source_url=f"{srv.base_url}/",
                http_client=client,
                staging_dir=staging,
            )
            self.assertIsNotNone(best)
            assert best is not None
            self.assertEqual(best.source_ref, "asar:icon.png")
            self.assertEqual(best.ext, "png")
            self.assertEqual((best.width, best.height), (256, 256))
            self.assertIsNotNone(best.local_temp_path)
            assert best.local_temp_path is not None
            self.assertTrue(best.local_temp_path.is_file())
            self.assertEqual(validate_image_file(best.local_temp_path), ("png", 256, 256))
            self.assertNotIn("/assets/image/blog/marketplace-logos/canva.svg", srv.requested_paths)

    def test_2_web_only_fallback_uses_head_link_never_body_img(self) -> None:
        html = (
            b"<!doctype html><html><head>"
            b'<link rel="icon" href="/favicon.svg">'
            b"</head><body>"
            b'<img src="/assets/image/blog/marketplace-logos/canva.svg" alt="Canva">'
            b"</body></html>"
        )
        routes = {
            "/": ("text/html; charset=utf-8", html),
            "/favicon.svg": ("image/svg+xml", _make_svg("#11aa66")),
            "/assets/image/blog/marketplace-logos/canva.svg": ("image/svg+xml", _make_svg("#7d2ae8")),
        }
        with tempfile.TemporaryDirectory() as tmp, _LocalWebServer(routes) as srv:
            app_dir = Path(tmp) / "empty-app"
            app_dir.mkdir()
            staging = Path(tmp) / "staging"
            client = HttpClient(allow_http=True)
            best = select_best_icon(
                app_dir,
                slug="antigravity",
                pretty_name="Antigravity",
                source_url=f"{srv.base_url}/",
                http_client=client,
                staging_dir=staging,
            )
            self.assertIsNotNone(best)
            assert best is not None
            self.assertEqual(best.source_kind, "web_meta")
            self.assertTrue(best.source_ref.endswith("/favicon.svg"))
            self.assertEqual(best.ext, "svg")
            self.assertIsNotNone(best.local_temp_path)
            assert best.local_temp_path is not None
            self.assertEqual(validate_image_file(best.local_temp_path), ("svg", None, None))
            self.assertNotIn("/assets/image/blog/marketplace-logos/canva.svg", srv.requested_paths)

    def test_2b_web_fallback_probes_favicon_when_head_has_no_icon_link(self) -> None:
        html = b"<!doctype html><html><head><title>App</title></head><body><img src='/bad.svg'></body></html>"
        routes = {
            "/page": ("text/html", html),
            "/favicon.png": ("image/png", _make_png(128, 128)),
            "/bad.svg": ("image/svg+xml", _make_svg("#ff0000")),
        }
        with tempfile.TemporaryDirectory() as tmp, _LocalWebServer(routes) as srv:
            app_dir = Path(tmp) / "empty"
            app_dir.mkdir()
            best = select_best_icon(
                app_dir,
                slug="app",
                source_url=f"{srv.base_url}/page",
                http_client=HttpClient(allow_http=True),
            )
            self.assertIsNotNone(best)
            assert best is not None
            self.assertTrue(best.source_ref.endswith("/favicon.png"))
            self.assertNotIn("/bad.svg", srv.requested_paths)

    def test_3_antigravity_ide_excludes_extensions_and_chooses_resources_linux_code_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "ide"
            ext_agy = app_dir / "resources" / "app" / "extensions" / "agy" / "img" / "logo.png"
            ext_emmet = app_dir / "resources" / "app" / "extensions" / "emmet" / "images" / "icon.png"
            linux_code = app_dir / "resources" / "app" / "resources" / "linux" / "code.png"
            for path, data in (
                (ext_agy, _make_png(256, 256)),
                (ext_emmet, _make_png(256, 256)),
                (linux_code, _make_png(512, 512)),
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

            candidates = detect_icon_candidates(app_dir, slug="antigravity-ide", pretty_name="Antigravity IDE")
            refs = [c.source_ref for c in candidates]
            self.assertEqual(refs, ["resources/app/resources/linux/code.png"])
            self.assertEqual((candidates[0].width, candidates[0].height), (512, 512))

    def test_4_magic_byte_rejection_skips_fake_png_and_malformed_svg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "pkg"
            res = app_dir / "resources" / "linux"
            res.mkdir(parents=True)
            (res / "fake.png").write_bytes(b"<!DOCTYPE html><html><body>fake</body></html>")
            (res / "broken.svg").write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'><g>")
            (res / "good.png").write_bytes(_make_png(256, 256))

            candidates = detect_icon_candidates(app_dir, slug="pkg")
            self.assertEqual([c.source_ref for c in candidates], ["resources/linux/good.png"])

    def test_5_pinned_icon_persists_until_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pinned = root / "pinned.png"
            pinned.write_bytes(_make_png(128, 128, (200, 30, 30, 255)))
            app_dir = root / "app"
            linux_icon = app_dir / "resources" / "linux" / "demo.png"
            linux_icon.parent.mkdir(parents=True)
            linux_icon.write_bytes(_make_png(256, 256, (30, 200, 30, 255)))

            state = _make_state(icon_path=str(pinned), icon_pinned=True)

            kept = detect_icon_candidates(app_dir, slug="demo", existing_state=state, refresh_icon=False)
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0].source_kind, "pinned")
            self.assertEqual(kept[0].source_ref, str(pinned))
            self.assertEqual(kept[0].score, 1000)

            refreshed = detect_icon_candidates(app_dir, slug="demo", existing_state=state, refresh_icon=True)
            self.assertEqual(len(refreshed), 1)
            self.assertEqual(refreshed[0].source_ref, "resources/linux/demo.png")

    def test_6_normalize_icon_converts_multiframe_ico_and_preserves_svg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ico_path = root / "multi.ico"
            ico_path.write_bytes(_make_ico([16, 64]))
            svg_path = root / "logo.svg"
            svg_bytes = _make_svg("#4455cc")
            svg_path.write_bytes(svg_bytes)
            dest = root / "icons"

            out_png = normalize_icon(ico_path, dest, "demo-ico")
            self.assertEqual(out_png, dest / "demo-ico.png")
            self.assertEqual(validate_image_file(out_png), ("png", 256, 256))
            self.assertEqual(os.stat(out_png).st_mode & 0o777, 0o644)
            # Ensure magick wrote a single file, not multi-frame -0/-1 outputs.
            self.assertEqual(sorted(p.name for p in dest.iterdir()), ["demo-ico.png"])

            out_svg = normalize_icon(svg_path, dest, "demo-svg")
            self.assertEqual(out_svg, dest / "demo-svg.svg")
            self.assertEqual(out_svg.read_bytes(), svg_bytes)
            self.assertEqual(os.stat(out_svg).st_mode & 0o777, 0o644)

            with self.assertRaises(ValidationError):
                normalize_icon(svg_path, dest, "../escape")
            bad = root / "bad.png"
            bad.write_bytes(b"<html>not an image</html>")
            with self.assertRaises(DetectionError):
                normalize_icon(bad, dest, "bad-app")

    def test_7_diricon_and_desktop_resolution_and_escaping_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.png"
            outside.write_bytes(_make_png(256, 256))

            # Escaping .DirIcon symlink must be rejected; bundled .desktop Icon= still resolves.
            app_dir = root / "app"
            icon_file = app_dir / "usr" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "mytool.png"
            icon_file.parent.mkdir(parents=True)
            icon_file.write_bytes(_make_png(256, 256))
            desktop = app_dir / "mytool.desktop"
            desktop.write_text(
                "[Desktop Entry]\nName=MyTool\nExec=mytool %U\nIcon=mytool\nType=Application\n",
                encoding="utf-8",
            )
            os.symlink("../../../etc/passwd", app_dir / ".DirIcon")

            cands = detect_icon_candidates(app_dir, slug="mytool", pretty_name="MyTool")
            self.assertTrue(cands)
            self.assertEqual(cands[0].source_kind, "desktop")
            self.assertEqual(cands[0].source_ref, "usr/share/icons/hicolor/256x256/apps/mytool.png")
            self.assertNotIn(".DirIcon", [c.source_ref for c in cands])

            # Also verify a valid internal .DirIcon symlink is accepted at top priority.
            app2 = root / "app2"
            real_target = app2 / "assets" / "brand.png"
            real_target.parent.mkdir(parents=True)
            real_target.write_bytes(_make_png(256, 256))
            os.symlink("assets/brand.png", app2 / ".DirIcon")
            cands2 = detect_icon_candidates(app2, slug="brand")
            self.assertTrue(cands2)
            self.assertEqual(cands2[0].source_kind, "diricon")
            self.assertEqual(cands2[0].source_ref, ".DirIcon")

            # Verify .DirIcon symlink pointing to a real valid PNG outside app_dir is still rejected.
            app3 = root / "app3"
            app3.mkdir()
            os.symlink(str(outside), app3 / ".DirIcon")
            self.assertEqual(detect_icon_candidates(app3, slug="outside"), [])


if __name__ == "__main__":
    unittest.main()
