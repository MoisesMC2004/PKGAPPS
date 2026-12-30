"""Tests for direct repo DB reading, repo-only pacman sync, two-phase transactions, and real makepkg/repo-add."""

from __future__ import annotations

import io
import os
import stat
import struct
import tarfile
import tempfile
import unittest
import zlib
from pathlib import Path

from pkgapps.desktop import normalize_categories, validate_desktop_file
from pkgapps.errors import PackagingError
from pkgapps.models import AppConfig, AppState, DesktopMetadata
from pkgapps.pacman import (
    build_repo_only_pacman_conf,
    run_repo_add,
    sync_local_repo_db,
)
from pkgapps.repo import (
    find_repo_packages,
    install_or_update_package,
    read_pkginfo_name,
    read_repo_db,
    stage_and_build_package,
)
from pkgapps.state import StateStore


def _make_config(root: Path) -> AppConfig:
    repo_dir = root / "repo"
    config_dir = root / "config" / "myapps"
    return AppConfig(
        repo_name="myapps",
        repo_dir=repo_dir,
        bin_path=root / "bin" / "pkgapps",
        app_base_dir=Path("/opt"),
        pacman_conf=root / "pacman.conf",
        pacman_hooks_dir=root / "hooks",
        config_dir=config_dir,
        state_file=config_dir / "state.json",
        icons_dir=config_dir / "icons",
        log_file=root / "state" / "pkgapps.log",
        sys_root=root / "sys",
    )


def _make_app_state(slug: str, pkgver: str, *, pkg_format: str = "tar.gz", rel_bin: str = "demo") -> AppState:
    return AppState(
        slug=slug,
        orig_slug=slug,
        pretty_name=slug.title(),
        source_url=f"https://example.com/{slug}",
        resolved_url=f"https://example.com/{slug}-{pkgver}.tar.gz",
        pkg_format=pkg_format,
        arch="x86_64",
        pkgver=pkgver,
        pkgrel="1",
        rel_bin=rel_bin,
    )


def _make_png_bytes(width: int = 128, height: int = 128) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw_row = b"\x00" + (b"\x00\x80\xff\xff" * width)
    idat = zlib.compress(raw_row * height)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_fake_elf64_bytes() -> bytes:
    e_ident = b"\x7fELF" + bytes([2, 1, 1, 0]) + (b"\x00" * 8)
    header = e_ident + struct.pack("<HHIQQQIHHHHHH", 2, 62, 1, 0, 0, 0, 0, 64, 0, 0, 0, 0, 0)
    return header


def _make_minimal_pkg_zst(path: Path, pkgname: str, pkgver: str, arch: str = "x86_64") -> Path:
    """Create a valid minimal .pkg.tar.zst accepted by real /usr/bin/repo-add."""
    pkginfo = (
        f"pkgname = {pkgname}\n"
        f"pkgver = {pkgver}-1\n"
        f"pkgdesc = Test package {pkgname}\n"
        f"arch = {arch}\n"
        "size = 1\n"
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:zst") as tf:
        info = tarfile.TarInfo(name=".PKGINFO")
        info.size = len(pkginfo)
        info.mode = 0o644
        tf.addfile(info, io.BytesIO(pkginfo))
    return path


class PacmanConfTests(unittest.TestCase):
    def test_repo_only_pacman_conf_preserves_real_siglevel_and_excludes_other_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "pacman.conf"
            conf.write_text(
                "[options]\n"
                "Color\n"
                "DBPath = /custom/db\n"
                "Architecture = auto\n"
                "DownloadUser = alpm\n"
                "SigLevel = Required DatabaseOptional\n"
                "LocalFileSigLevel = Optional\n"
                "\n"
                "[core]\n"
                "Include = /etc/pacman.d/mirrorlist\n"
                "\n"
                "[extra]\n"
                "Include = /etc/pacman.d/mirrorlist\n"
                "\n"
                "[multilib]\n"
                "Include = /etc/pacman.d/mirrorlist\n"
                "\n"
                "[omarchy]\n"
                "Server = https://pkgs.omarchy.org/stable/$arch\n"
                "\n"
                "[myapps]\n"
                "SigLevel = Optional TrustAll\n"
                "Server = file:///var/cache/myapps\n",
                encoding="utf-8",
            )
            rendered = build_repo_only_pacman_conf(conf, "myapps")
            self.assertIn("[options]", rendered)
            self.assertIn("DBPath = /custom/db", rendered)
            self.assertIn("Architecture = auto", rendered)
            self.assertIn("[myapps]", rendered)
            self.assertIn("SigLevel = Optional TrustAll", rendered)
            self.assertIn("Server = file:///var/cache/myapps", rendered)
            self.assertNotIn("Required DatabaseOptional", rendered)
            for forbidden in ("[core]", "[extra]", "[multilib]", "[omarchy]"):
                self.assertNotIn(forbidden, rendered)

    def test_repo_only_pacman_conf_falls_back_to_options_siglevel_and_errors_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "pacman.conf"
            conf.write_text(
                "[options]\n"
                "Architecture = x86_64\n"
                "SigLevel = Never\n"
                "\n"
                "[myapps]\n"
                "Server = file:///var/cache/myapps\n",
                encoding="utf-8",
            )
            rendered = build_repo_only_pacman_conf(conf, "myapps")
            self.assertIn("SigLevel = Never", rendered)
            self.assertIn("Architecture = x86_64", rendered)

            with self.assertRaises(PackagingError):
                build_repo_only_pacman_conf(conf, "otherrepo")

    def test_sync_local_repo_db_invokes_pacman_with_temp_config_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / "pacman.conf"
            conf.write_text(
                "[options]\nArchitecture = auto\n\n"
                "[core]\nInclude = /etc/pacman.d/mirrorlist\n\n"
                "[myapps]\nSigLevel = Optional TrustAll\nServer = file:///var/cache/myapps\n",
                encoding="utf-8",
            )
            capture_path = root / "captured_args.txt"
            captured_conf = root / "captured_conf.txt"
            fake_pacman = root / "fake-pacman"
            fake_pacman.write_text(
                "#!/bin/sh\n"
                f'printf "%s\\n" "$@" > "{capture_path}"\n'
                'while [ "$#" -gt 0 ]; do\n'
                '  if [ "$1" = "--config" ]; then\n'
                f'    cat "$2" > "{captured_conf}"\n'
                '    printf "%s" "$2" > "' + str(root / "conf_path.txt") + '"\n'
                "    shift 2; continue\n"
                "  fi\n"
                "  shift\n"
                "done\n",
                encoding="utf-8",
            )
            os.chmod(fake_pacman, 0o755)

            sync_local_repo_db(conf, "myapps", pacman_bin=str(fake_pacman), use_sudo=False)
            args = capture_path.read_text(encoding="utf-8").splitlines()
            self.assertIn("--config", args)
            self.assertIn("-Sy", args)
            self.assertIn("--noconfirm", args)
            tmp_conf_used = Path((root / "conf_path.txt").read_text(encoding="utf-8"))
            self.assertFalse(tmp_conf_used.exists(), "Temp pacman.conf was not cleaned up!")
            used_text = captured_conf.read_text(encoding="utf-8")
            self.assertIn("[myapps]", used_text)
            self.assertIn("SigLevel = Optional TrustAll", used_text)
            self.assertNotIn("[core]", used_text)


class RepoDbAndTransactionTests(unittest.TestCase):
    def test_exact_package_matching_avoids_prefix_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            pkg_code = _make_minimal_pkg_zst(repo_dir / "code-bin-1.90.0-1-x86_64.pkg.tar.zst", "code-bin", "1.90.0")
            _make_minimal_pkg_zst(
                repo_dir / "code-bin-insiders-bin-1.90.0-1-x86_64.pkg.tar.zst",
                "code-bin-insiders-bin",
                "1.90.0",
            )
            self.assertEqual(read_pkginfo_name(pkg_code), "code-bin")
            self.assertEqual(find_repo_packages(repo_dir, "code"), [pkg_code])

    def test_read_repo_db_missing_and_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.db.tar.gz"
            self.assertEqual(read_repo_db(missing), {})

            corrupt = Path(tmp) / "corrupt.db.tar.gz"
            corrupt.write_bytes(b"not a valid tar archive")
            with self.assertRaises(PackagingError):
                read_repo_db(corrupt)

    def test_two_phase_transaction_rollback_and_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            cfg.repo_dir.mkdir(parents=True)
            cfg.pacman_conf.write_text(
                "[options]\nArchitecture = auto\n\n"
                "[myapps]\nSigLevel = Optional TrustAll\nServer = file://" + str(cfg.repo_dir) + "\n",
                encoding="utf-8",
            )
            store = StateStore(cfg)
            store.upsert(_make_app_state("demo", "1.0.0"))

            old_pkg = _make_minimal_pkg_zst(
                cfg.repo_dir / "demo-bin-1.0.0-1-x86_64.pkg.tar.zst",
                "demo-bin",
                "1.0.0",
            )
            sibling_pkg = _make_minimal_pkg_zst(
                cfg.repo_dir / "demo-bin-extra-bin-1.0.0-1-x86_64.pkg.tar.zst",
                "demo-bin-extra-bin",
                "1.0.0",
            )
            repo_db = cfg.repo_dir / "myapps.db.tar.gz"
            run_repo_add(repo_db, old_pkg, use_sudo=False)
            run_repo_add(repo_db, sibling_pkg, use_sudo=False)

            staged_pkg = _make_minimal_pkg_zst(
                root / "stage" / "demo-bin-2.0.0-1-x86_64.pkg.tar.zst",
                "demo-bin",
                "2.0.0",
            )

            db_bytes_before = repo_db.read_bytes()
            state_bytes_before = cfg.state_file.read_bytes()
            sync_calls: list[str] = []
            cache_calls: list[str] = []

            def failing_pacman(_pkg: Path) -> None:
                raise PackagingError("PACMAN_FAILED", "file conflict")

            res_fail = install_or_update_package(
                config=cfg,
                state_store=store,
                staged_pkg=staged_pkg,
                new_state=_make_app_state("demo", "2.0.0"),
                old_version="1.0.0",
                action="update",
                pacman_upgrade_fn=failing_pacman,
                repo_add_fn=lambda db, pkg: run_repo_add(db, pkg, use_sudo=False),
                sync_fn=lambda: sync_calls.append("sync"),
                refresh_caches_fn=lambda: cache_calls.append("cache"),
            )
            self.assertFalse(res_fail.ok)
            self.assertTrue(res_fail.rolled_back)
            self.assertEqual(res_fail.error_code, "PACMAN_FAILED")
            self.assertTrue(old_pkg.exists())
            self.assertEqual(find_repo_packages(cfg.repo_dir, "demo"), [old_pkg])
            self.assertEqual(repo_db.read_bytes(), db_bytes_before)
            self.assertEqual(cfg.state_file.read_bytes(), state_bytes_before)
            self.assertEqual(sync_calls, [])
            self.assertEqual(cache_calls, [])

            # Succeeding phase 1 -> promotes atomically to repo, db, and state.json.
            upgraded: list[Path] = []
            res_ok = install_or_update_package(
                config=cfg,
                state_store=store,
                staged_pkg=staged_pkg,
                new_state=_make_app_state("demo", "2.0.0"),
                old_version="1.0.0",
                action="update",
                pacman_upgrade_fn=lambda p: upgraded.append(p),
                repo_add_fn=lambda db, pkg: run_repo_add(db, pkg, use_sudo=False),
                sync_fn=lambda: sync_calls.append("sync"),
                refresh_caches_fn=lambda: cache_calls.append("cache"),
            )
            self.assertTrue(res_ok.ok)
            self.assertEqual(res_ok.old_version, "1.0.0")
            self.assertEqual(res_ok.new_version, "2.0.0")
            self.assertEqual(upgraded, [staged_pkg])
            self.assertFalse(old_pkg.exists())
            self.assertTrue(sibling_pkg.exists())
            db_entries = read_repo_db(repo_db)
            self.assertEqual(db_entries["demo-bin"]["VERSION"], "2.0.0-1")
            self.assertEqual(db_entries["demo-bin-extra-bin"]["VERSION"], "1.0.0-1")
            state_after = store.get("demo")
            assert state_after is not None
            self.assertEqual(state_after.pkgver, "2.0.0")
            self.assertEqual(sync_calls, ["sync"])
            self.assertEqual(cache_calls, ["cache"])

    def test_phase2_repo_add_failure_cleans_up_orphan_package_and_keeps_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            cfg.repo_dir.mkdir(parents=True)
            store = StateStore(cfg)
            store.upsert(_make_app_state("demo", "1.0.0"))
            old_pkg = _make_minimal_pkg_zst(
                cfg.repo_dir / "demo-bin-1.0.0-1-x86_64.pkg.tar.zst",
                "demo-bin",
                "1.0.0",
            )
            staged_pkg = _make_minimal_pkg_zst(
                root / "stage" / "demo-bin-2.0.0-1-x86_64.pkg.tar.zst",
                "demo-bin",
                "2.0.0",
            )
            state_before = cfg.state_file.read_bytes()

            def failing_repo_add(_db: Path, _pkg: Path) -> None:
                raise PackagingError("REPO_ADD_FAILED", "simulated repo-add failure")

            with self.assertRaises(PackagingError):
                install_or_update_package(
                    config=cfg,
                    state_store=store,
                    staged_pkg=staged_pkg,
                    new_state=_make_app_state("demo", "2.0.0"),
                    old_version="1.0.0",
                    action="update",
                    pacman_upgrade_fn=lambda _p: None,
                    repo_add_fn=failing_repo_add,
                    sync_fn=lambda: None,
                    refresh_caches_fn=lambda: None,
                )

            self.assertTrue(old_pkg.exists())
            self.assertFalse((cfg.repo_dir / staged_pkg.name).exists())
            self.assertEqual(cfg.state_file.read_bytes(), state_before)

    def test_refresh_desktop_caches_warns_instead_of_raising_on_nonzero_exit(self) -> None:
        from pkgapps.pacman import refresh_desktop_caches
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            sys_root = Path(tmp)
            apps_dir = sys_root / "usr" / "share" / "applications"
            apps_dir.mkdir(parents=True)
            fake_tool = sys_root / "update-desktop-database"
            fake_tool.write_text("#!/bin/sh\necho bad-desktop >&2\nexit 1\n", encoding="utf-8")
            os.chmod(fake_tool, 0o755)
            with (
                patch("pkgapps.pacman.shutil.which", side_effect=lambda name: str(fake_tool) if name == "update-desktop-database" else None),
                self.assertLogs("pkgapps", level="WARNING") as cm,
            ):
                refresh_desktop_caches(sys_root=sys_root, use_sudo=False)
            self.assertTrue(any("update-desktop-database" in msg for msg in cm.output))

    def test_real_makepkg_repo_add_and_desktop_validate_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_root = root / "extracted"
            app_root.mkdir()
            (app_root / "demo").write_text("#!/bin/sh\necho demo\n", encoding="utf-8")
            os.chmod(app_root / "demo", 0o755)
            sandbox = app_root / "chrome-sandbox"
            sandbox.write_bytes(_make_fake_elf64_bytes())
            os.chmod(sandbox, 0o4755)  # Must be stripped down to 0o755 by PKGBUILD.

            icon_path = root / "demo.png"
            icon_path.write_bytes(_make_png_bytes(256, 256))

            meta = DesktopMetadata(
                name="Demo App",
                comment="Integration test desktop entry",
                categories=normalize_categories(["Utility", "Development", "IDE"]),
                startup_wm_class="DemoApp",
                mime_types=("x-scheme-handler/demo;",),
                terminal=False,
            )

            # 1. Tar format -> symlink /usr/bin/demo + 0755 chrome-sandbox + valid .desktop.
            build_dir = root / "build_tar"
            pkg_file = stage_and_build_package(
                build_dir=build_dir,
                app_root=app_root,
                icon_path=icon_path,
                slug="demo",
                pkgver="2.43.0",
                pkgrel="1",
                arch="x86_64",
                pretty_name="Demo App",
                page_url="https://example.com/demo",
                rel_bin="demo",
                pkg_format="tar.gz",
                desktop_meta=meta,
                app_base_dir=Path("/opt"),
                suid_sandbox=False,
            )
            self.assertTrue(pkg_file.is_file())
            self.assertEqual(pkg_file.name, "demo-bin-2.43.0-1-x86_64.pkg.tar.zst")

            with tarfile.open(pkg_file, "r:*") as tf:
                names = set(tf.getnames())
                self.assertIn("usr/share/icons/hicolor/256x256/apps/demo.png", names)
                self.assertIn("usr/share/pixmaps/demo.png", names)
                pkginfo_f = tf.extractfile(".PKGINFO")
                assert pkginfo_f is not None
                pkginfo_text = pkginfo_f.read().decode("utf-8")
                self.assertIn("pkgname = demo-bin", pkginfo_text)
                self.assertIn("pkgver = 2.43.0-1", pkginfo_text)

                sb_info = tf.getmember("opt/demo/chrome-sandbox")
                self.assertEqual(stat.S_IMODE(sb_info.mode), 0o755)

                link_info = tf.getmember("usr/bin/demo")
                self.assertTrue(link_info.issym())
                self.assertEqual(link_info.linkname, "/opt/demo/demo")

                desktop_f = tf.extractfile("usr/share/applications/demo.desktop")
                assert desktop_f is not None
                extracted_desktop = root / "extracted_demo.desktop"
                extracted_desktop.write_bytes(desktop_f.read())
                validate_desktop_file(extracted_desktop)

            repo_dir = root / "repo"
            repo_dir.mkdir()
            repo_db = repo_dir / "myapps.db.tar.gz"
            run_repo_add(repo_db, pkg_file, use_sudo=False)
            entries = read_repo_db(repo_db)
            self.assertEqual(entries["demo-bin"]["VERSION"], "2.43.0-1")

            # 2. AppImage format -> executable wrapper exporting APPDIR='/opt/demo'.
            build_dir_ai = root / "build_appimage"
            (app_root / "AppRun").write_text("#!/bin/sh\necho $APPDIR\n", encoding="utf-8")
            os.chmod(app_root / "AppRun", 0o755)
            pkg_ai = stage_and_build_package(
                build_dir=build_dir_ai,
                app_root=app_root,
                icon_path=icon_path,
                slug="demo",
                pkgver="2.43.1",
                pkgrel="1",
                arch="x86_64",
                pretty_name="Demo App",
                page_url="https://example.com/demo",
                rel_bin="AppRun",
                pkg_format="AppImage",
                desktop_meta=meta,
                app_base_dir=Path("/opt"),
                suid_sandbox=False,
            )
            with tarfile.open(pkg_ai, "r:*") as tf:
                wrapper_info = tf.getmember("usr/bin/demo")
                self.assertTrue(wrapper_info.isfile())
                self.assertEqual(stat.S_IMODE(wrapper_info.mode), 0o755)
                wrapper_f = tf.extractfile(wrapper_info)
                assert wrapper_f is not None
                wrapper_text = wrapper_f.read().decode("utf-8")
                self.assertIn("export APPDIR='/opt/demo'", wrapper_text)
                self.assertIn('exec "$APPDIR/"\'AppRun\' "$@"', wrapper_text)


if __name__ == "__main__":
    unittest.main()
