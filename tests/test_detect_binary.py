"""Tests for pure-Python ELF/shebang parsing and binary detection scoring."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import unittest
from pathlib import Path

from pkgapps.detect_binary import (
    BinaryChangeDecision,
    detect_binary_candidates,
    evaluate_binary_change,
    is_elf_executable,
    is_shebang_script,
    select_primary_binary,
)
from pkgapps.errors import DetectionError
from pkgapps.models import BinaryCandidate, Confidence

ET_REL = 1
ET_EXEC = 2
ET_DYN = 3
PT_LOAD = 1
PT_INTERP = 3


def _build_elf(
    *,
    is_64bit: bool = True,
    little_endian: bool = True,
    e_type: int = ET_DYN,
    ph_types: tuple[int, ...] = (PT_LOAD, PT_INTERP),
) -> bytes:
    """Build a minimal syntactically valid ELF32 or ELF64 binary for testing."""
    ei_class = 2 if is_64bit else 1
    ei_data = 1 if little_endian else 2
    endian = "<" if little_endian else ">"

    e_ident = bytearray(16)
    e_ident[0:4] = b"\x7fELF"
    e_ident[4] = ei_class
    e_ident[5] = ei_data
    e_ident[6] = 1  # EV_CURRENT

    if is_64bit:
        e_ehsize = 64
        e_phentsize = 56
        e_phnum = len(ph_types)
        e_phoff = e_ehsize if e_phnum else 0
        header = bytes(e_ident) + struct.pack(
            f"{endian}HHIQQQIHHHHHH",
            e_type,
            0x3E,  # EM_X86_64
            1,  # EV_CURRENT
            0,  # e_entry
            e_phoff,
            0,  # e_shoff
            0,  # e_flags
            e_ehsize,
            e_phentsize,
            e_phnum,
            0,
            0,
            0,
        )
        ph_chunks = []
        for p_type in ph_types:
            ph_chunks.append(struct.pack(f"{endian}IIQQQQQQ", p_type, 4, 0, 0, 0, 0, 0, 0))
        return header + b"".join(ph_chunks)

    e_ehsize = 52
    e_phentsize = 32
    e_phnum = len(ph_types)
    e_phoff = e_ehsize if e_phnum else 0
    header = bytes(e_ident) + struct.pack(
        f"{endian}HHIIIIIHHHHHH",
        e_type,
        0x03,  # EM_386
        1,  # EV_CURRENT
        0,  # e_entry
        e_phoff,
        0,  # e_shoff
        0,  # e_flags
        e_ehsize,
        e_phentsize,
        e_phnum,
        0,
        0,
        0,
    )
    ph_chunks = []
    for p_type in ph_types:
        ph_chunks.append(struct.pack(f"{endian}IIIIIIII", p_type, 0, 0, 0, 0, 0, 4, 0))
    return header + b"".join(ph_chunks)


def _build_asar(files: dict[str, bytes]) -> bytes:
    """Build a minimal valid ASAR v1 archive with flat top-level files."""
    entries: dict[str, dict[str, object]] = {}
    payload_parts: list[bytes] = []
    offset = 0
    for name, content in files.items():
        entries[name] = {"size": len(content), "offset": str(offset)}
        payload_parts.append(content)
        offset += len(content)

    header_json = json.dumps({"files": entries}).encode("utf-8")
    pad = (-len(header_json)) % 4
    header_payload_size = 4 + len(header_json) + pad
    header_pickle_size = 4 + header_payload_size
    prefix = struct.pack("<4I", 4, header_pickle_size, header_payload_size, len(header_json))
    return prefix + header_json + (b"\x00" * pad) + b"".join(payload_parts)


def _write_file(path: Path, content: bytes, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.chmod(path, mode)
    return path


class TestElfAndShebang(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_elf64_et_exec_little_and_big_endian(self) -> None:
        le = _write_file(self.root / "exec64_le", _build_elf(is_64bit=True, little_endian=True, e_type=ET_EXEC, ph_types=()), 0o755)
        be = _write_file(self.root / "exec64_be", _build_elf(is_64bit=True, little_endian=False, e_type=ET_EXEC, ph_types=()), 0o755)
        self.assertTrue(is_elf_executable(le))
        self.assertTrue(is_elf_executable(be))

    def test_elf32_et_exec_and_pie_with_interp(self) -> None:
        exec32 = _write_file(self.root / "exec32", _build_elf(is_64bit=False, little_endian=True, e_type=ET_EXEC, ph_types=()), 0o755)
        pie32_be = _write_file(
            self.root / "pie32_be",
            _build_elf(is_64bit=False, little_endian=False, e_type=ET_DYN, ph_types=(PT_LOAD, PT_INTERP)),
            0o755,
        )
        self.assertTrue(is_elf_executable(exec32))
        self.assertTrue(is_elf_executable(pie32_be))

    def test_elf_et_dyn_rejects_shared_library_without_pt_interp(self) -> None:
        lib64 = _write_file(
            self.root / "libfoo.so",
            _build_elf(is_64bit=True, little_endian=True, e_type=ET_DYN, ph_types=(PT_LOAD,)),
            0o755,
        )
        lib32 = _write_file(
            self.root / "libbar.so",
            _build_elf(is_64bit=False, little_endian=False, e_type=ET_DYN, ph_types=(PT_LOAD,)),
            0o755,
        )
        rel_obj = _write_file(
            self.root / "obj.o",
            _build_elf(is_64bit=True, little_endian=True, e_type=ET_REL, ph_types=()),
            0o644,
        )
        self.assertFalse(is_elf_executable(lib64))
        self.assertFalse(is_elf_executable(lib32))
        self.assertFalse(is_elf_executable(rel_obj))

    def test_elf_rejects_missing_non_elf_truncated_and_directory(self) -> None:
        self.assertFalse(is_elf_executable(self.root / "missing"))
        self.assertFalse(is_elf_executable(self.root))
        txt = _write_file(self.root / "readme.txt", b"hello world\n")
        trunc_magic = _write_file(self.root / "trunc1", b"\x7fELF\x02\x01")
        trunc_hdr = _write_file(self.root / "trunc2", _build_elf(is_64bit=True, e_type=ET_EXEC)[:40])
        bad_phoff = bytearray(_build_elf(is_64bit=True, e_type=ET_DYN, ph_types=(PT_INTERP,)))
        struct.pack_into("<Q", bad_phoff, 32, 99999)
        bad_ph_file = _write_file(self.root / "bad_ph", bytes(bad_phoff))

        self.assertFalse(is_elf_executable(txt))
        self.assertFalse(is_elf_executable(trunc_magic))
        self.assertFalse(is_elf_executable(trunc_hdr))
        self.assertFalse(is_elf_executable(bad_ph_file))

    def test_shebang_script_detection(self) -> None:
        sh = _write_file(self.root / "a.sh", b"#!/bin/sh\necho hi\n", 0o755)
        env_bash = _write_file(self.root / "b.sh", b"#! /usr/bin/env bash\necho hi\n", 0o755)
        empty = _write_file(self.root / "c", b"#!\n", 0o755)
        binary = _write_file(self.root / "d", b"#!\x00\xff\x80\n", 0o755)
        not_shebang = _write_file(self.root / "e", b"echo hi\n", 0o755)
        no_slash = _write_file(self.root / "f", b"#!notapath\n", 0o755)

        self.assertTrue(is_shebang_script(sh))
        self.assertTrue(is_shebang_script(env_bash))
        self.assertFalse(is_shebang_script(empty))
        self.assertFalse(is_shebang_script(binary))
        self.assertFalse(is_shebang_script(not_shebang))
        self.assertFalse(is_shebang_script(no_slash))
        self.assertFalse(is_shebang_script(self.root / "missing"))


class TestDetectBinary(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_antigravity_2_42_fixture_picks_antigravity_app_and_excludes_others(self) -> None:
        app_dir = self.root / "Antigravity-x64"
        pie_exec = _build_elf(is_64bit=True, little_endian=True, e_type=ET_DYN, ph_types=(PT_LOAD, PT_INTERP))
        elf_exec = _build_elf(is_64bit=True, little_endian=True, e_type=ET_EXEC, ph_types=(PT_LOAD,))
        shared_lib = _build_elf(is_64bit=True, little_endian=True, e_type=ET_DYN, ph_types=(PT_LOAD,))

        # Created first to catch naive first-match bugs.
        _write_file(app_dir / "resources" / "bin" / "language_server", pie_exec, 0o755)
        _write_file(app_dir / "antigravity-app", pie_exec, 0o755)
        _write_file(app_dir / "chrome-sandbox", elf_exec, 0o4755)
        _write_file(app_dir / "libffmpeg.so", shared_lib, 0o755)

        candidates = detect_binary_candidates(app_dir, slug="antigravity", pretty_name="Antigravity")
        self.assertEqual([c.rel_path for c in candidates], ["antigravity-app"])
        winner = select_primary_binary(app_dir, slug="antigravity", pretty_name="Antigravity")
        self.assertEqual(winner.rel_path, "antigravity-app")
        self.assertEqual(winner.confidence, Confidence.HIGH)
        self.assertTrue(winner.is_elf_exec)
        self.assertFalse(winner.is_script)

    def test_jetbrains_java_fixture_with_and_without_product_info(self) -> None:
        app_dir = self.root / "idea-IU"
        elf_exec = _build_elf(is_64bit=True, e_type=ET_EXEC, ph_types=(PT_LOAD,))

        _write_file(app_dir / "jre" / "bin" / "java", elf_exec, 0o755)
        _write_file(app_dir / "bin" / "fsnotifier", elf_exec, 0o755)
        _write_file(app_dir / "bin" / "idea.sh", b"#!/bin/sh\nexec java\n", 0o755)

        # Without product-info.json
        cands_no_meta = detect_binary_candidates(app_dir, slug="idea", pretty_name="IntelliJ IDEA")
        paths_no_meta = [c.rel_path for c in cands_no_meta]
        self.assertNotIn("jre/bin/java", paths_no_meta)
        self.assertEqual(paths_no_meta[0], "bin/idea.sh")

        # With product-info.json
        product_info = {"launch": [{"os": "Linux", "launcherPath": "bin/idea.sh"}]}
        _write_file(app_dir / "product-info.json", json.dumps(product_info).encode("utf-8"))

        winner = select_primary_binary(app_dir, slug="intellij-idea", pretty_name="IntelliJ IDEA")
        self.assertEqual(winner.rel_path, "bin/idea.sh")
        self.assertGreaterEqual(winner.score, 75)
        self.assertTrue(winner.is_script)

    def test_bundled_desktop_exec_hint_and_ignores_desktop_actions(self) -> None:
        app_dir = self.root / "mystery"
        pie_exec = _build_elf(is_64bit=True, e_type=ET_DYN, ph_types=(PT_LOAD, PT_INTERP))
        _write_file(app_dir / "alpha", pie_exec, 0o755)
        _write_file(app_dir / "omega-runner", pie_exec, 0o755)
        _write_file(app_dir / "action-only", pie_exec, 0o755)

        desktop = "\n".join(
            [
                "[Desktop Entry]",
                "Name=Acme Tool",
                'Exec=env FOO=bar "omega-runner" %U',
                "",
                "[Desktop Action SafeMode]",
                "Name=Safe Mode",
                "Exec=action-only --safe",
                "",
            ]
        )
        _write_file(app_dir / "share" / "applications" / "acme.desktop", desktop.encode("utf-8"))

        cands = detect_binary_candidates(app_dir, slug="acme", pretty_name="Acme Tool")
        by_path = {c.rel_path: c for c in cands}
        self.assertEqual(cands[0].rel_path, "omega-runner")
        self.assertEqual(cands[0].confidence, Confidence.HIGH)
        self.assertGreater(by_path["omega-runner"].score, by_path["action-only"].score)
        self.assertEqual(by_path["action-only"].score, by_path["alpha"].score)

    def test_appimage_apprun_wins_with_high_confidence(self) -> None:
        app_dir = self.root / "appimage_root"
        pie_exec = _build_elf(is_64bit=True, e_type=ET_DYN, ph_types=(PT_LOAD, PT_INTERP))
        _write_file(app_dir / "AppRun", b"#!/bin/sh\nexec ./usr/bin/mycoolapp\n", 0o755)
        _write_file(app_dir / "usr" / "bin" / "mycoolapp", pie_exec, 0o755)

        winner = select_primary_binary(app_dir, slug="mycoolapp", pretty_name="MyCoolApp", is_appimage=True)
        self.assertEqual(winner.rel_path, "AppRun")
        self.assertEqual(winner.confidence, Confidence.HIGH)

    def test_package_json_and_product_json_hints_including_asar(self) -> None:
        app_dir = self.root / "electron_app"
        pie_exec = _build_elf(is_64bit=True, e_type=ET_DYN, ph_types=(PT_LOAD, PT_INTERP))
        _write_file(app_dir / "alpha-bin", pie_exec, 0o755)
        _write_file(app_dir / "zulu-real", pie_exec, 0o755)

        pkg_json = json.dumps({"name": "sample", "bin": {"zulu-real": "./zulu-real"}}).encode("utf-8")
        prod_json = json.dumps({"applicationName": "zulu-real", "executableName": "zulu-real"}).encode("utf-8")
        asar_bytes = _build_asar({"package.json": pkg_json, "product.json": prod_json})
        _write_file(app_dir / "resources" / "app.asar", asar_bytes)

        cands = detect_binary_candidates(app_dir, slug="other", pretty_name="Other")
        self.assertEqual(cands[0].rel_path, "zulu-real")
        self.assertEqual(cands[0].confidence, Confidence.HIGH)

    def test_hard_exclusions_filter_unwanted_paths_and_patterns(self) -> None:
        app_dir = self.root / "exclusions"
        exec_bin = _build_elf(is_64bit=True, e_type=ET_EXEC, ph_types=(PT_LOAD,))
        _write_file(app_dir / "node_modules" / "pkg" / "cli", exec_bin, 0o755)
        _write_file(app_dir / "resources" / "app.asar.unpacked" / "native", exec_bin, 0o755)
        _write_file(app_dir / "chrome_crashpad_handler", exec_bin, 0o755)
        _write_file(app_dir / "my-helper", exec_bin, 0o755)
        _write_file(app_dir / "xdg-open", b"#!/bin/sh\n", 0o755)
        _write_file(app_dir / "rg", exec_bin, 0o755)
        _write_file(app_dir / "ripgrep", exec_bin, 0o755)
        _write_file(app_dir / "askpass", b"#!/bin/sh\n", 0o755)
        _write_file(app_dir / "uninstall-app", b"#!/bin/sh\n", 0o755)
        _write_file(app_dir / "updater", exec_bin, 0o755)
        _write_file(app_dir / "update-notifier", exec_bin, 0o755)
        _write_file(app_dir / "squirrel", exec_bin, 0o755)
        _write_file(app_dir / "minidump_stackwalk", exec_bin, 0o755)
        _write_file(app_dir / "foo.so.1.2", exec_bin, 0o755)
        _write_file(app_dir / "addon.node", exec_bin, 0o755)

        self.assertEqual(detect_binary_candidates(app_dir, slug="exclusions"), [])

    def test_empty_or_data_only_directory_raises_detection_error(self) -> None:
        empty_dir = self.root / "empty"
        empty_dir.mkdir()
        with self.assertRaises(DetectionError) as ctx1:
            select_primary_binary(empty_dir, slug="empty")
        self.assertEqual(ctx1.exception.code, "NO_BINARY_FOUND")

        data_dir = self.root / "data_only"
        _write_file(data_dir / "README.md", b"# Hello\n")
        _write_file(data_dir / "config.json", b"{}\n")
        with self.assertRaises(DetectionError) as ctx2:
            select_primary_binary(data_dir, slug="data-only")
        self.assertEqual(ctx2.exception.code, "NO_BINARY_FOUND")

    def test_parent_directory_matching_slug_does_not_inflate_score(self) -> None:
        app_dir = self.root / "pkg"
        pie_exec = _build_elf(is_64bit=True, e_type=ET_DYN, ph_types=(PT_LOAD, PT_INTERP))
        _write_file(app_dir / "myapp" / "unrelated", pie_exec, 0o755)
        _write_file(app_dir / "other" / "unrelated", pie_exec, 0o755)

        cands = detect_binary_candidates(app_dir, slug="myapp", pretty_name="MyApp")
        by_path = {c.rel_path: c for c in cands}
        self.assertEqual(by_path["myapp/unrelated"].score, by_path["other/unrelated"].score)
        self.assertEqual(by_path["myapp/unrelated"].confidence, Confidence.LOW)

    def test_evaluate_binary_change_matrix(self) -> None:
        cand_high = BinaryCandidate("bin/app", 95, Confidence.HIGH, ("exact",), True, False)
        cand_med = BinaryCandidate("bin/app", 65, Confidence.MEDIUM, ("variant",), True, False)
        cand_low = BinaryCandidate("bin/app", 35, Confidence.LOW, ("depth",), True, False)

        # Unchanged
        d_same = evaluate_binary_change("bin/app", cand_low)
        self.assertIsInstance(d_same, BinaryChangeDecision)
        self.assertFalse(d_same.changed)
        self.assertFalse(d_same.needs_confirmation)
        self.assertFalse(d_same.abort_unattended)
        self.assertEqual(d_same.old_rel_bin, "bin/app")

        # Fresh install HIGH vs MEDIUM
        d_fresh_hi = evaluate_binary_change(None, cand_high)
        self.assertFalse(d_fresh_hi.changed)
        self.assertFalse(d_fresh_hi.needs_confirmation)
        self.assertFalse(d_fresh_hi.abort_unattended)

        d_fresh_med = evaluate_binary_change(None, cand_med)
        self.assertFalse(d_fresh_med.changed)
        self.assertTrue(d_fresh_med.needs_confirmation)
        self.assertFalse(d_fresh_med.abort_unattended)

        # Structural change HIGH
        d_chg_hi = evaluate_binary_change("old/bin", cand_high)
        self.assertTrue(d_chg_hi.changed)
        self.assertFalse(d_chg_hi.needs_confirmation)
        self.assertTrue(d_chg_hi.abort_unattended)

        # Structural change MEDIUM and LOW
        d_chg_med = evaluate_binary_change("old/bin", cand_med)
        self.assertTrue(d_chg_med.changed)
        self.assertTrue(d_chg_med.needs_confirmation)
        self.assertTrue(d_chg_med.abort_unattended)

        d_chg_low = evaluate_binary_change("old/bin", cand_low)
        self.assertTrue(d_chg_low.changed)
        self.assertTrue(d_chg_low.needs_confirmation)
        self.assertTrue(d_chg_low.abort_unattended)


if __name__ == "__main__":
    unittest.main()
