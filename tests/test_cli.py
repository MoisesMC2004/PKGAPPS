"""Tests for CLI parser, Omarchy TrueColor TUI helpers, bin/pkgapps, and full sandbox E2E."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import struct
import subprocess
import tarfile
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from pkgapps.cli import CliCommand, format_help, parse_cli_args
from pkgapps.errors import ValidationError
from pkgapps.models import AppConfig, BinaryCandidate, IconCandidate, ResolvedArtifact
from pkgapps.net import HttpResponse
from pkgapps.pacman import run_repo_add, run_repo_remove
from pkgapps.repo import read_repo_db
from pkgapps.state import StateStore
from pkgapps.tui import (
    detect_graphics_protocol,
    hidden_cursor,
    is_tty,
    render_banner,
    render_table,
    strip_ansi,
    truncate_visual,
    visual_width,
)
from pkgapps.workflows import (
    InstallReviewDecision,
    WorkflowDeps,
    workflow_delete,
    workflow_install,
    workflow_list,
    workflow_update,
)


def _make_png_bytes(width: int = 128, height: int = 128) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw_row = b"\x00" + (b"\x10\xc0\xf0\xff" * width)
    idat = zlib.compress(raw_row * height)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_real_tar_gz(path: Path, slug: str, version: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tf:
        script = f"#!/bin/sh\necho {slug}-{version}\n".encode("utf-8")
        bin_info = tarfile.TarInfo(name=f"{slug}-{version}/{slug}")
        bin_info.size = len(script)
        bin_info.mode = 0o755
        tf.addfile(bin_info, io.BytesIO(script))

        png = _make_png_bytes(128, 128)
        icon_info = tarfile.TarInfo(name=f"{slug}-{version}/resources/linux/{slug}.png")
        icon_info.size = len(png)
        icon_info.mode = 0o644
        tf.addfile(icon_info, io.BytesIO(png))
    return path


class _AutoPrompter:
    def __init__(self) -> None:
        self.tables: list[tuple[str, list[tuple[str, str]]]] = []
        self.infos: list[str] = []

    def info(self, msg: str) -> None:
        self.infos.append(msg)

    def warn(self, _msg: str) -> None:
        return None

    def error(self, _msg: str) -> None:
        return None

    def prompt_text(self, _label: str, default: str = "") -> str | None:
        return default

    def confirm(self, _question: str, *, default: bool = False) -> bool:
        del default
        return True

    def select_one(self, _title: str, options, *, default: int = 0) -> int | None:
        del options
        return default

    def select_many(self, _title: str, options, *, preselected=None) -> list[int] | None:
        if preselected is not None:
            return sorted(preselected)
        return list(range(len(options)))

    def show_table(self, title: str, rows) -> None:
        self.tables.append((title, list(rows)))

    def review_install(
        self,
        *,
        slug: str,
        pretty_name: str,
        version: str,
        binary: BinaryCandidate,
        icon: IconCandidate | None,
        pkg_format: str,
    ) -> InstallReviewDecision | None:
        del version, binary, icon, pkg_format
        return InstallReviewDecision(slug=slug, pretty_name=pretty_name)


class CliParserTests(unittest.TestCase):
    def test_fixes_fr_and_k_without_d_to_delete_action(self) -> None:
        cmd_fr = parse_cli_args(["-fr", "antigravity-ide-bin"])
        self.assertEqual(cmd_fr.action, "delete")
        self.assertEqual(cmd_fr.data_mode, "wipe")
        self.assertEqual(cmd_fr.targets, ("antigravity-ide-bin",))

        cmd_k = parse_cli_args(["-k", "code-bin"])
        self.assertEqual(cmd_k.action, "delete")
        self.assertEqual(cmd_k.data_mode, "keep")
        self.assertEqual(cmd_k.targets, ("code-bin",))

    def test_backward_compatible_flags_combined_shorts_and_new_flags(self) -> None:
        cmd_uay = parse_cli_args(["-uay", "--refresh-icon", "--force-check", "--debug"])
        self.assertEqual(cmd_uay.action, "update")
        self.assertTrue(cmd_uay.all_apps)
        self.assertTrue(cmd_uay.auto_yes)
        self.assertTrue(cmd_uay.refresh_icon)
        self.assertTrue(cmd_uay.force_check)
        self.assertTrue(cmd_uay.debug)

        cmd_multi = parse_cli_args(["-i", "a.tar.gz", "b.AppImage", "--allow-http", "--suid-sandbox", "--verbose"])
        self.assertEqual(cmd_multi.action, "install")
        self.assertEqual(cmd_multi.targets, ("a.tar.gz", "b.AppImage"))
        self.assertTrue(cmd_multi.allow_http)
        self.assertTrue(cmd_multi.suid_sandbox)
        self.assertTrue(cmd_multi.verbose)

        self.assertEqual(parse_cli_args(["--sync-db"]).action, "sync_db")
        self.assertEqual(parse_cli_args(["--hook-remove"]).action, "hook_remove")
        self.assertEqual(parse_cli_args(["--hook-upgrade"]).action, "hook_upgrade")
        self.assertEqual(parse_cli_args(["--init"]).action, "init")
        self.assertEqual(parse_cli_args(["-l"]).action, "list")
        self.assertEqual(parse_cli_args(["--"]).action, "home")
        self.assertEqual(parse_cli_args(["--", "-weird.AppImage"]).action, "install")
        self.assertEqual(parse_cli_args(["--", "-weird.AppImage"]).targets, ("-weird.AppImage",))

        cmd_dp = parse_cli_args(["-dp", "demo"])
        self.assertEqual((cmd_dp.action, cmd_dp.data_mode, cmd_dp.targets), ("delete", "wipe", ("demo",)))
        cmd_dk = parse_cli_args(["-dk", "demo"])
        self.assertEqual((cmd_dk.action, cmd_dk.data_mode, cmd_dk.targets), ("delete", "keep", ("demo",)))
        cmd_iy = parse_cli_args(["-iy", "demo.tar.gz"])
        self.assertEqual((cmd_iy.action, cmd_iy.auto_yes), ("install", True))

    def test_conflicts_and_unknown_flags_raise_validation_error(self) -> None:
        with self.assertRaises(ValidationError):
            parse_cli_args(["-i", "-fr", "foo"])
        with self.assertRaises(ValidationError):
            parse_cli_args(["-u", "-k", "foo"])
        with self.assertRaises(ValidationError):
            parse_cli_args(["--definitely-unknown"])


class TuiTests(unittest.TestCase):
    def test_ansi_strip_unicode_width_truncation_and_table_width(self) -> None:
        colored = "\033[38;2;0;240;255m📦 café 日本\033[0m"
        self.assertEqual(strip_ansi(colored), "📦 café 日本")
        self.assertEqual(visual_width("abc"), 3)
        self.assertEqual(visual_width("café"), 4)
        self.assertEqual(visual_width("📦"), 2)
        self.assertEqual(visual_width("e\u0301"), 1)

        truncated = truncate_visual(colored, 7)
        self.assertLessEqual(visual_width(truncated), 7)

        table = render_table(
            "Repository Status",
            [
                ("Very Long Field Name Here", "https://example.com/a/very/long/url/that/must/truncate/cleanly"),
                ("Emoji Row 📦", "café 日本語 テスト"),
            ],
            max_width=50,
            use_color=True,
        )
        for line in table.splitlines():
            self.assertLessEqual(visual_width(line), 50, f"Line exceeded 50 cols: {strip_ansi(line)!r}")

    def test_tty_guard_and_graphics_protocol_detection(self) -> None:
        fake_stream = io.StringIO()
        self.assertFalse(is_tty(fake_stream))
        with patch.dict(os.environ, {"PKGAPPS_NO_TTY": "1"}):
            self.assertFalse(is_tty(fake_stream))

        buf = io.StringIO()
        with hidden_cursor(stream=buf):
            buf.write("body")
        self.assertEqual(buf.getvalue(), "body")
        self.assertNotIn("\033[?25l", buf.getvalue())
        self.assertNotIn("\033[?25h", buf.getvalue())

        banner = render_banner("Test", use_color=False)
        self.assertNotIn("\033[", banner)

        with patch.dict(os.environ, {"TERM": "foot"}, clear=True):
            self.assertEqual(detect_graphics_protocol(), "sixels")
        with patch.dict(os.environ, {"TERM": "xterm-kitty"}, clear=True):
            self.assertEqual(detect_graphics_protocol(), "kitty")
        with patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=True):
            self.assertEqual(detect_graphics_protocol(), "symbols")


class EntrypointAndSandboxE2ETests(unittest.TestCase):
    def test_bin_pkgapps_executable_shebang_and_help(self) -> None:
        bin_path = Path(__file__).resolve().parents[1] / "bin" / "pkgapps"
        self.assertTrue(bin_path.is_file())
        mode = stat.S_IMODE(bin_path.stat().st_mode)
        self.assertTrue(mode & 0o111)
        first_line = bin_path.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first_line, "#!/usr/bin/python3")

        proc = subprocess.run(
            [str(bin_path), "--help"],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        for token in (
            "-i",
            "-u",
            "-d",
            "-fr",
            "-k",
            "--sync-db",
            "--refresh-icon",
            "--force-check",
            "--allow-http",
            "--suid-sandbox",
            "--debug",
            "--verbose",
        ):
            self.assertIn(token, proc.stdout)
        self.assertEqual(format_help(), proc.stdout)

    def test_full_sandbox_e2e_real_makepkg_repo_add_update_and_factory_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cfg_dir = home / ".config" / "myapps"
            user_demo_cfg = home / ".config" / "demo"
            user_demo_cfg.mkdir(parents=True)
            (user_demo_cfg / "settings.json").write_text("{}", encoding="utf-8")

            cfg = AppConfig(
                repo_name="myapps",
                repo_dir=root / "repo",
                bin_path=root / "bin" / "pkgapps",
                app_base_dir=Path("/opt"),
                pacman_conf=root / "pacman.conf",
                pacman_hooks_dir=root / "hooks",
                config_dir=cfg_dir,
                state_file=cfg_dir / "state.json",
                icons_dir=cfg_dir / "icons",
                log_file=home / ".local" / "state" / "pkgapps" / "pkgapps.log",
                sys_root=root / "sys",
            )
            cfg.repo_dir.mkdir(parents=True)
            store = StateStore(cfg)

            tar_v1 = _make_real_tar_gz(root / "downloads" / "demo-1.0.0.tar.gz", "demo", "1.0.0")
            tar_v2 = _make_real_tar_gz(root / "downloads" / "demo-2.0.0.tar.gz", "demo", "2.0.0")
            repo_db = cfg.repo_dir / "myapps.db.tar.gz"
            prompter = _AutoPrompter()

            deps = WorkflowDeps(
                config=cfg,
                state_store=store,
                resolve_fn=lambda url, _allow: [
                    ResolvedArtifact(
                        download_url="https://example.com/demo-2.0.0.tar.gz",
                        source_url=url,
                        filename="demo-2.0.0.tar.gz",
                        pkg_format="tar.gz",
                        arch="x86_64",
                        version_hint="2.0.0",
                        provider="direct",
                    )
                ],
                download_fn=lambda url, dest, _allow: (
                    dest.write_bytes(tar_v2.read_bytes()) and None or dest,
                    hashlib.sha256(tar_v2.read_bytes()).hexdigest(),
                    HttpResponse(url=url, status=200, headers={}, body=b""),
                ),
                pacman_upgrade_fn=lambda _pkg: None,
                pacman_remove_fn=lambda _name: None,
                repo_add_fn=lambda db, pkg: run_repo_add(db, pkg, use_sudo=False),
                repo_remove_fn=lambda db, name: run_repo_remove(db, name, use_sudo=False),
                sync_repo_fn=lambda: None,
                refresh_caches_fn=lambda: None,
                home=home,
                target_arch="x86_64",
            )

            # 1. Install v1.0.0 using real extract, detect_binary, detect_icon, desktop, pkgbuild, makepkg, repo-add.
            self.assertEqual(workflow_install(str(tar_v1), deps=deps, prompter=prompter), 0)
            st1 = store.get("demo")
            assert st1 is not None and st1.icon_path is not None
            self.assertEqual(st1.pkgver, "1.0.0")
            self.assertTrue(st1.icon_pinned)
            pinned_bytes_v1 = Path(st1.icon_path).read_bytes()
            self.assertEqual(read_repo_db(repo_db)["demo-bin"]["VERSION"], "1.0.0-1")

            # 2. List
            self.assertEqual(workflow_list(deps=deps, prompter=prompter), 0)
            self.assertTrue(any("demo-bin" in row[0] for _t, rows in prompter.tables for row in rows))

            # 3. Update to v2.0.0 reusing pinned icon.
            self.assertEqual(workflow_update(["demo"], deps=deps, prompter=prompter, auto_yes=True), 0)
            st2 = store.get("demo")
            assert st2 is not None and st2.icon_path is not None
            self.assertEqual(st2.pkgver, "2.0.0")
            self.assertEqual(Path(st2.icon_path).read_bytes(), pinned_bytes_v1)
            self.assertEqual(read_repo_db(repo_db)["demo-bin"]["VERSION"], "2.0.0-1")

            # 4. Delete with Factory Reset wiping exclusive $HOME/.config/demo (disable live D-Bus).
            with patch.dict(os.environ, {"PKGAPPS_DISABLE_LIVE_DBUS": "1"}):
                self.assertEqual(
                    workflow_delete(["demo"], deps=deps, prompter=prompter, data_mode="wipe", auto_yes=True),
                    0,
                )
            self.assertFalse(user_demo_cfg.exists())
            self.assertIsNone(store.get("demo"))
            self.assertNotIn("demo-bin", read_repo_db(repo_db))


if __name__ == "__main__":
    unittest.main()
