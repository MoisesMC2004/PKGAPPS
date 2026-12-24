"""Tests for ASAR v1 reader and hardened tar/AppImage extraction."""

from __future__ import annotations

import io
import json
import os
import stat
import struct
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from pkgapps.asar import (
    extract_asar_file,
    list_asar_files,
    read_asar_file,
    read_asar_header,
    read_asar_json,
)
from pkgapps.errors import ExtractionError
from pkgapps.extract import (
    extract_appimage,
    extract_archive,
    extract_tar_archive,
    find_appimage_squashfs_offset,
)


def _build_asar(
    asar_path: Path,
    files: dict[str, bytes],
    *,
    unpacked_files: dict[str, bytes] | None = None,
) -> None:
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

    if unpacked_files:
        unpacked_dir = Path(f"{asar_path}.unpacked")
        for rel_path, data in unpacked_files.items():
            out_path = unpacked_dir / rel_path
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(data)
            _insert(rel_path, {"size": len(data), "unpacked": True})

    header_bytes = json.dumps({"files": root_files}).encode("utf-8")
    json_len = len(header_bytes)
    pad_len = (4 - (json_len % 4)) % 4
    padded_json = header_bytes + (b"\x00" * pad_len)
    header_payload_size = 4 + len(padded_json)
    header_pickle_size = 4 + header_payload_size
    prefix = struct.pack("<4I", 4, header_pickle_size, header_payload_size, json_len)
    asar_path.write_bytes(prefix + padded_json + bytes(payload))


def _build_elf64_runtime(*, stripped: bool = False, extra_padding: bytes = b"") -> bytes:
    """Build a minimal ELF64 header with optional section header table."""
    e_ident = b"\x7fELF" + bytes([2, 1, 1, 0]) + (b"\x00" * 8)
    e_type = 2  # ET_EXEC
    e_machine = 62  # EM_X86_64
    e_version = 1
    e_entry = 0
    e_phoff = 0
    e_shoff = 0 if stripped else 64
    e_flags = 0
    e_ehsize = 64
    e_phentsize = 0
    e_phnum = 0
    e_shentsize = 0 if stripped else 64
    e_shnum = 0 if stripped else 1
    e_shstrndx = 0
    header = e_ident + struct.pack(
        "<HHIQQQIHHHHHH",
        e_type,
        e_machine,
        e_version,
        e_entry,
        e_phoff,
        e_shoff,
        e_flags,
        e_ehsize,
        e_phentsize,
        e_phnum,
        e_shentsize,
        e_shnum,
        e_shstrndx,
    )
    assert len(header) == 64
    section_table = b"" if stripped else (b"\x00" * 64)
    return header + section_table + extra_padding


def _build_squashfs(source_dir: Path, output_path: Path) -> bytes:
    proc = subprocess.run(
        ["mksquashfs", str(source_dir), str(output_path), "-noappend", "-quiet"],
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"mksquashfs failed: {proc.stderr}")
    return output_path.read_bytes()


class AsarReaderTests(unittest.TestCase):
    def test_reads_and_extracts_packed_and_unpacked_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            asar_path = root / "app.asar"
            pkg_json = json.dumps({"name": "demo", "version": "1.2.3"}).encode("utf-8")
            icon_png = b"\x89PNG\r\n\x1a\nfake-png-bytes"
            icon_ico = b"\x00\x00\x01\x00fake-ico-bytes"
            _build_asar(
                asar_path,
                {"package.json": pkg_json, "assets/icon.png": icon_png},
                unpacked_files={"icon.ico": icon_ico},
            )

            header, payload_offset = read_asar_header(asar_path)
            self.assertIn("files", header)
            self.assertGreater(payload_offset, 16)
            self.assertEqual(
                list_asar_files(asar_path),
                ["assets/icon.png", "icon.ico", "package.json"],
            )
            self.assertEqual(read_asar_json(asar_path, "package.json"), {"name": "demo", "version": "1.2.3"})
            self.assertEqual(read_asar_file(asar_path, "assets/icon.png"), icon_png)
            self.assertEqual(read_asar_file(asar_path, "icon.ico"), icon_ico)
            self.assertIsNone(read_asar_file(asar_path, "does/not/exist.png"))

            out_file = root / "extracted" / "icon.png"
            extracted = extract_asar_file(asar_path, "assets/icon.png", out_file)
            self.assertEqual(extracted, out_file)
            self.assertEqual(out_file.read_bytes(), icon_png)
            self.assertIsNone(extract_asar_file(asar_path, "missing.png", root / "none.png"))

    def test_rejects_corrupt_asar_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.asar"
            bad.write_bytes(b"short")
            with self.assertRaises(ExtractionError):
                read_asar_header(bad)

            good = root / "good.asar"
            _build_asar(good, {"package.json": b"{}"})
            with self.assertRaises(ExtractionError):
                read_asar_file(good, "../secret")
            with self.assertRaises(ExtractionError):
                read_asar_file(good, "a\x00b")

            # Unpacked symlink escaping .unpacked directory must be rejected.
            escaped = root / "escaped.asar"
            secret = root / "secret.txt"
            secret.write_bytes(b"top-secret")
            unpacked_dir = Path(f"{escaped}.unpacked")
            unpacked_dir.mkdir(parents=True)
            os.symlink(secret, unpacked_dir / "leak.txt")
            header_bytes = json.dumps(
                {"files": {"leak.txt": {"size": 10, "unpacked": True}}}
            ).encode("utf-8")
            pad = (4 - (len(header_bytes) % 4)) % 4
            padded = header_bytes + b"\x00" * pad
            prefix = struct.pack("<4I", 4, 8 + len(padded), 4 + len(padded), len(header_bytes))
            escaped.write_bytes(prefix + padded)
            with self.assertRaises(ExtractionError):
                read_asar_file(escaped, "leak.txt")


class TarExtractionTests(unittest.TestCase):
    def _make_tar_bytes(self, build_fn) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            build_fn(tf)
        return buf.getvalue()

    def _add_file(self, tf: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        info.mode = mode
        tf.addfile(info, io.BytesIO(data))

    def test_rejects_traversal_absolute_symlink_hardlink_and_fifo(self) -> None:
        cases = []

        def dotdot(tf: tarfile.TarFile) -> None:
            self._add_file(tf, "../../etc/evil", b"boom")

        def absolute(tf: tarfile.TarFile) -> None:
            self._add_file(tf, "/tmp/evil", b"boom")

        def escaping_symlink(tf: tarfile.TarFile) -> None:
            info = tarfile.TarInfo(name="a/b")
            info.type = tarfile.SYMTYPE
            info.linkname = "../../../etc/passwd"
            tf.addfile(info)

        def chained_symlink(tf: tarfile.TarFile) -> None:
            first = tarfile.TarInfo(name="sub/hop")
            first.type = tarfile.SYMTYPE
            first.linkname = ".."
            tf.addfile(first)
            second = tarfile.TarInfo(name="sub/hop/escape")
            second.type = tarfile.SYMTYPE
            second.linkname = "../etc/passwd"
            tf.addfile(second)

        def escaping_hardlink(tf: tarfile.TarFile) -> None:
            info = tarfile.TarInfo(name="sub/hard")
            info.type = tarfile.LNKTYPE
            info.linkname = "../../etc/passwd"
            tf.addfile(info)

        def fifo_entry(tf: tarfile.TarFile) -> None:
            info = tarfile.TarInfo(name="pipe")
            info.type = tarfile.FIFOTYPE
            tf.addfile(info)

        cases.extend([
            ("dotdot", dotdot),
            ("absolute", absolute),
            ("escaping_symlink", escaping_symlink),
            ("chained_symlink", chained_symlink),
            ("escaping_hardlink", escaping_hardlink),
            ("fifo_entry", fifo_entry),
        ])

        for label, builder in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                archive = root / f"{label}.tar.gz"
                archive.write_bytes(self._make_tar_bytes(builder))
                with self.assertRaises(ExtractionError):
                    extract_tar_archive(archive, root / "out")

    def test_strips_suid_and_sgid_bits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "suid.tar.gz"
            archive.write_bytes(
                self._make_tar_bytes(
                    lambda tf: self._add_file(tf, "app/bin/runner", b"#!/bin/sh\necho ok\n", mode=0o6755)
                )
            )
            app_root = extract_tar_archive(archive, root / "out")
            mode = stat.S_IMODE((app_root / "bin" / "runner").stat().st_mode)
            self.assertEqual(mode & 0o6000, 0)
            self.assertEqual(mode, 0o755)

    def test_smart_root_unwrap_ignores_junk_files_and_keeps_multi_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            single = root / "single.tar.gz"

            def build_single(tf: tarfile.TarFile) -> None:
                self._add_file(tf, "MyApp-1.0/myapp", b"binary", mode=0o755)
                self._add_file(tf, ".DS_Store", b"junk")
                self._add_file(tf, "._libXss.so.1", b"appledouble")

            single.write_bytes(self._make_tar_bytes(build_single))
            unwrapped = extract_tar_archive(single, root / "out_single")
            self.assertEqual(unwrapped.name, "MyApp-1.0")
            self.assertTrue((unwrapped / "myapp").is_file())

            multi = root / "multi.tar.gz"

            def build_multi(tf: tarfile.TarFile) -> None:
                self._add_file(tf, "bin/myapp", b"binary", mode=0o755)
                self._add_file(tf, "share/readme.txt", b"docs")

            multi.write_bytes(self._make_tar_bytes(build_multi))
            out_multi = root / "out_multi"
            kept = extract_tar_archive(multi, out_multi)
            self.assertEqual(kept.resolve(), out_multi.resolve())

    def test_extracts_gz_xz_and_zst_formats(self) -> None:
        formats = [
            (".tar.gz", "w:gz", "tar.gz"),
            (".tar.xz", "w:xz", "tar.xz"),
            (".tar.zst", "w:zst", "tar.zst"),
        ]
        for suffix, mode, pkg_fmt in formats:
            with self.subTest(fmt=pkg_fmt), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                archive = root / f"demo{suffix}"
                with tarfile.open(archive, mode) as tf:
                    self._add_file(tf, "demo-1.0/hello.txt", b"hello-pkgapps")
                extracted = extract_archive(archive, pkg_fmt, root / "out")
                self.assertEqual((extracted / "hello.txt").read_bytes(), b"hello-pkgapps")


class AppImageExtractionTests(unittest.TestCase):
    def _create_payload_dir(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        apprun = path / "AppRun"
        apprun.write_text("#!/bin/sh\necho never-run\n", encoding="utf-8")
        os.chmod(apprun, 0o755)
        (path / "app.txt").write_text("squashfs-payload", encoding="utf-8")

    def test_type2_elf_offset_and_non_executable_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload_dir = root / "payload"
            self._create_payload_dir(payload_dir)
            squash_bytes = _build_squashfs(payload_dir, root / "payload.sqfs")

            runtime = _build_elf64_runtime(stripped=False)
            self.assertEqual(len(runtime), 128)
            appimage = root / "demo.AppImage"
            appimage.write_bytes(runtime + squash_bytes)
            os.chmod(appimage, 0o644)  # Prove AppImage is NEVER executed.

            offset = find_appimage_squashfs_offset(appimage)
            self.assertEqual(offset, 128)

            extracted = extract_appimage(appimage, root / "out")
            self.assertEqual(extracted.name, "squashfs-root")
            self.assertTrue((extracted / "AppRun").is_file())
            self.assertEqual((extracted / "app.txt").read_text(encoding="utf-8"), "squashfs-payload")

    def test_stripped_elf_bounded_scan_skips_false_positive_magic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload_dir = root / "payload"
            self._create_payload_dir(payload_dir)
            squash_bytes = _build_squashfs(payload_dir, root / "payload.sqfs")

            fake_magic = b"hsqs" + (b"\x00" * 120)
            runtime = _build_elf64_runtime(stripped=True, extra_padding=b"pad" + fake_magic + b"more")
            appimage = root / "stripped.AppImage"
            appimage.write_bytes(runtime + squash_bytes)
            os.chmod(appimage, 0o644)

            offset = find_appimage_squashfs_offset(appimage)
            self.assertEqual(offset, len(runtime))

            extracted = extract_archive(appimage, "AppImage", root / "out")
            self.assertEqual((extracted / "app.txt").read_text(encoding="utf-8"), "squashfs-payload")

    def test_stripped_elf_large_padding_does_not_double_subtract_remaining_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload_dir = root / "payload"
            self._create_payload_dir(payload_dir)
            squash_bytes = _build_squashfs(payload_dir, root / "payload.sqfs")

            # Padding intentionally exceeds the small SquashFS payload length.
            padding = b"\x00" * (128 * 1024)
            self.assertGreater(len(padding), len(squash_bytes))
            runtime = _build_elf64_runtime(stripped=True, extra_padding=padding)
            appimage = root / "large_pad.AppImage"
            appimage.write_bytes(runtime + squash_bytes)
            os.chmod(appimage, 0o644)

            offset = find_appimage_squashfs_offset(appimage)
            self.assertEqual(offset, len(runtime))
            extracted = extract_appimage(appimage, root / "out")
            self.assertEqual((extracted / "app.txt").read_text(encoding="utf-8"), "squashfs-payload")

    def test_invalid_offset_with_section_headers_does_not_scan_and_non_elf_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload_dir = root / "payload"
            self._create_payload_dir(payload_dir)
            squash_bytes = _build_squashfs(payload_dir, root / "payload.sqfs")

            # e_shoff > 0, but extra padding sits between section table and hsqs.
            bad_offset_appimage = root / "mismatch.AppImage"
            runtime = _build_elf64_runtime(stripped=False, extra_padding=b"GAP!" * 8)
            bad_offset_appimage.write_bytes(runtime + squash_bytes)
            with self.assertRaises(ExtractionError):
                find_appimage_squashfs_offset(bad_offset_appimage)

            not_elf = root / "script.AppImage"
            not_elf.write_text("#!/bin/sh\necho evil\n", encoding="utf-8")
            with self.assertRaises(ExtractionError):
                find_appimage_squashfs_offset(not_elf)


if __name__ == "__main__":
    unittest.main()
