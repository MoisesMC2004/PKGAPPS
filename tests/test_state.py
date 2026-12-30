from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pkgapps.errors import StateLockError, ValidationError
from pkgapps.models import AppConfig, AppState
from pkgapps.state import SCHEMA_VERSION, StateStore


def _make_config(base: Path) -> AppConfig:
    config_dir = base / "config" / "myapps"
    sys_root = base / "sysroot"
    return AppConfig(
        repo_name="myapps",
        repo_dir=base / "repo",
        bin_path=base / "local" / "bin" / "pkgapps",
        app_base_dir=Path("/opt"),
        pacman_conf=base / "etc" / "pacman.conf",
        pacman_hooks_dir=base / "etc" / "pacman.d" / "hooks",
        config_dir=config_dir,
        state_file=config_dir / "state.json",
        icons_dir=config_dir / "icons",
        log_file=base / "state" / "pkgapps.log",
        sys_root=sys_root,
    )


def _make_app(
    slug: str = "demo-app",
    *,
    pretty_name: str = "Demo App",
    source_url: str = "https://example.com/demo",
    resolved_url: str = "https://cdn.example.com/demo-1.0.0.tar.gz",
    pkgver: str = "1.0.0",
) -> AppState:
    return AppState(
        slug=slug,
        orig_slug=slug,
        pretty_name=pretty_name,
        source_url=source_url,
        resolved_url=resolved_url,
        pkg_format="tar.gz",
        arch="x86_64",
        pkgver=pkgver,
        pkgrel="1",
        rel_bin=f"bin/{slug}",
        installed_at="2026-12-23T22:00:00Z",
        updated_at="2026-12-23T22:00:00Z",
    )


class StateStoreTests(unittest.TestCase):
    def test_schema_version_is_one(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 1)

    def test_load_missing_state_returns_empty_without_creating_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            store = StateStore(cfg)
            self.assertEqual(store.load(), {})
            self.assertIsNone(store.get("demo-app"))
            self.assertFalse(cfg.config_dir.exists())

    def test_round_trip_upsert_get_load_delete_special_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            store = StateStore(cfg)

            special = _make_app(
                slug="fancy-app",
                pretty_name='Fancy "App" | Edición ✨',
                source_url='https://example.com/app?q="a|b"&name=café time',
                resolved_url='https://cdn.example.com/Fancy "App" | café.tar.gz',
            )
            store.upsert(special)

            raw = json.loads(cfg.state_file.read_text(encoding="utf-8"))
            self.assertEqual(raw["schema_version"], SCHEMA_VERSION)
            self.assertIn("fancy-app", raw["apps"])

            self.assertEqual(store.get("fancy-app"), special)
            self.assertEqual(store.load(), {"fancy-app": special})
            self.assertIsNone(store.get("missing-app"))

            updated = _make_app(
                slug="fancy-app",
                pretty_name=special.pretty_name,
                source_url=special.source_url,
                resolved_url=special.resolved_url,
                pkgver="2.0.0",
            )
            store.upsert(updated)
            self.assertEqual(store.get("fancy-app"), updated)

            self.assertTrue(store.delete("fancy-app"))
            self.assertFalse(store.delete("fancy-app"))
            self.assertEqual(store.load(), {})

    def test_invalid_slug_rejected_on_operations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            store = StateStore(cfg)
            with self.assertRaises(ValidationError):
                store.get("../escape")
            with self.assertRaises(ValidationError):
                store.delete("bad slug")
            with self.assertRaises(ValidationError):
                store.upsert(_make_app(slug="../escape"))
            icon = Path(tmp) / "icon.png"
            icon.write_bytes(b"png")
            with self.assertRaises(ValidationError):
                store.pin_icon("../escape", icon)

    def test_atomic_write_resilience_preserves_state_and_cleans_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            store = StateStore(cfg)
            original = _make_app(slug="stable-app", pkgver="1.0.0")
            store.upsert(original)
            original_bytes = cfg.state_file.read_bytes()

            with mock.patch("pkgapps.state.os.replace", side_effect=OSError("simulated disk error")):
                with self.assertRaises(OSError):
                    store.upsert(_make_app(slug="stable-app", pkgver="9.9.9"))

            self.assertEqual(cfg.state_file.read_bytes(), original_bytes)
            self.assertEqual(store.get("stable-app"), original)
            leftovers = list(cfg.config_dir.glob("*.tmp"))
            self.assertEqual(leftovers, [])

    def test_pin_icon_replaces_stale_sibling_and_rejects_bad_ext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _make_config(tmp_path)
            store = StateStore(cfg)

            png_src = tmp_path / "src.png"
            png_src.write_bytes(b"\x89PNG-data")
            pinned_png = store.pin_icon("cool-app", png_src)
            self.assertEqual(pinned_png, cfg.icons_dir / "cool-app.png")
            self.assertEqual(pinned_png.read_bytes(), b"\x89PNG-data")

            svg_src = tmp_path / "src.svg"
            svg_src.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
            pinned_svg = store.pin_icon("cool-app", svg_src)
            self.assertEqual(pinned_svg, cfg.icons_dir / "cool-app.svg")
            self.assertTrue(pinned_svg.is_file())
            self.assertFalse((cfg.icons_dir / "cool-app.png").exists())
            self.assertEqual(list(cfg.icons_dir.glob("*.tmp")), [])

            txt_src = tmp_path / "notes.txt"
            txt_src.write_text("not an icon", encoding="utf-8")
            with self.assertRaises(ValidationError):
                store.pin_icon("cool-app", txt_src)

            with self.assertRaises(ValidationError):
                store.pin_icon("cool-app", tmp_path / "missing.svg")

    def test_corrupt_json_and_wrong_schema_raise_state_lock_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            cfg.config_dir.mkdir(parents=True)
            store = StateStore(cfg)

            cfg.state_file.write_text("{not-valid-json", encoding="utf-8")
            with self.assertRaises(StateLockError):
                store.load()

            cfg.state_file.write_text(json.dumps({"schema_version": 99, "apps": {}}), encoding="utf-8")
            with self.assertRaises(StateLockError):
                store.load()

            cfg.state_file.write_text(json.dumps({"schema_version": True, "apps": {}}), encoding="utf-8")
            with self.assertRaises(StateLockError):
                store.load()

            cfg.state_file.write_text(json.dumps({"schema_version": 1, "apps": []}), encoding="utf-8")
            with self.assertRaises(StateLockError):
                store.load()

            cfg.state_file.write_text(
                json.dumps({"schema_version": 1, "apps": {"demo": {"slug": "demo"}}}),
                encoding="utf-8",
            )
            with self.assertRaises(StateLockError):
                store.load()

    def test_flock_os_error_raises_state_lock_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            cfg.config_dir.mkdir(parents=True)
            cfg.state_file.write_text(json.dumps({"schema_version": 1, "apps": {}}), encoding="utf-8")
            store = StateStore(cfg)

            with mock.patch("pkgapps.state.fcntl.flock", side_effect=OSError("lock failed")):
                with self.assertRaises(StateLockError):
                    store.load()
                with self.assertRaises(StateLockError):
                    store.upsert(_make_app())

    def test_migrate_if_needed_full_fixture_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _make_config(tmp_path)
            cfg.config_dir.mkdir(parents=True)

            downloads = tmp_path / "Downloads"
            downloads.mkdir()
            toolbox_svg = downloads / "toolbox.svg"
            toolbox_svg.write_text("<svg id='toolbox'/>", encoding="utf-8")

            # System icon + /usr/bin symlink for antigravity-ide
            sys_icon = cfg.sys_root / "usr" / "share" / "pixmaps" / "antigravity-ide.png"
            sys_icon.parent.mkdir(parents=True)
            sys_icon.write_bytes(b"\x89PNG-antigravity")

            sys_bin = cfg.sys_root / "usr" / "bin" / "antigravity-ide"
            sys_bin.parent.mkdir(parents=True)
            os.symlink("/opt/antigravity-ide/bin/antigravity-ide", sys_bin)

            sources_conf = cfg.config_dir / "sources.conf"
            sources_text = "\n".join(
                [
                    "# legacy PKGAPPS config",
                    "",
                    "badline_without_pipe",
                    "../bad-slug|https://example.com/bad|bad|Bad||tar.gz",
                    "antigravity-ide|https://antigravity.example/download|antigravity|Antigravity IDE||tar.gz",
                    f"jetbrains-toolbox|http://jetbrains.example/toolbox|toolbox|JetBrains Toolbox|{toolbox_svg}|tar.gz",
                    "minimal-app|https://minimal.example/app",
                ]
            ) + "\n"
            sources_conf.write_text(sources_text, encoding="utf-8")

            store = StateStore(cfg)
            pacman_versions = {
                "antigravity-ide": "1.2.3",
                "jetbrains-toolbox": "2.5.1",
            }
            with self.assertLogs("pkgapps", level="WARNING") as logs:
                migrated = store.migrate_if_needed(
                    pacman_ver_lookup=lambda slug: pacman_versions.get(slug, "0.0.0"),
                )
            self.assertTrue(migrated)
            self.assertTrue(any("malformed" in msg.lower() or "invalid slug" in msg.lower() for msg in logs.output))

            bak_path = cfg.config_dir / "sources.conf.bak"
            self.assertTrue(bak_path.is_file())
            self.assertEqual(bak_path.read_text(encoding="utf-8"), sources_text)

            # Deleting original Downloads/toolbox.svg must leave pinned icon intact
            toolbox_svg.unlink()
            pinned_toolbox = cfg.icons_dir / "jetbrains-toolbox.svg"
            self.assertTrue(pinned_toolbox.is_file())
            self.assertEqual(pinned_toolbox.read_text(encoding="utf-8"), "<svg id='toolbox'/>")

            pinned_ag = cfg.icons_dir / "antigravity-ide.png"
            self.assertTrue(pinned_ag.is_file())
            self.assertEqual(pinned_ag.read_bytes(), b"\x89PNG-antigravity")

            apps = store.load()
            self.assertEqual(set(apps.keys()), {"antigravity-ide", "jetbrains-toolbox", "minimal-app"})

            ag = apps["antigravity-ide"]
            self.assertEqual(ag.orig_slug, "antigravity")
            self.assertEqual(ag.pretty_name, "Antigravity IDE")
            self.assertEqual(ag.pkgver, "1.2.3")
            self.assertEqual(ag.pkgrel, "1")
            self.assertEqual(ag.arch, "x86_64")
            self.assertEqual(ag.rel_bin, "bin/antigravity-ide")
            self.assertEqual(ag.resolved_url, ag.source_url)
            self.assertFalse(ag.allow_http)
            self.assertTrue(ag.icon_pinned)
            self.assertEqual(ag.icon_path, str(pinned_ag))
            self.assertEqual(ag.icon_source, f"system:{sys_icon}")
            self.assertTrue(ag.installed_at and ag.installed_at.endswith("Z"))
            self.assertTrue(ag.updated_at and ag.updated_at.endswith("Z"))

            jb = apps["jetbrains-toolbox"]
            self.assertEqual(jb.pkgver, "2.5.1")
            self.assertEqual(jb.rel_bin, "jetbrains-toolbox")
            self.assertTrue(jb.allow_http)
            self.assertTrue(jb.icon_pinned)
            self.assertEqual(jb.icon_path, str(pinned_toolbox))
            self.assertEqual(jb.icon_source, f"migrated:{toolbox_svg}")

            minimal = apps["minimal-app"]
            self.assertEqual(minimal.orig_slug, "minimal-app")
            self.assertEqual(minimal.pretty_name, "minimal-app")
            self.assertEqual(minimal.pkgver, "0.0.0")
            self.assertEqual(minimal.rel_bin, "minimal-app")
            self.assertFalse(minimal.icon_pinned)
            self.assertIsNone(minimal.icon_path)

            # Re-running migration must be an idempotent no-op
            bak_path.write_text("KEEP-ME\n", encoding="utf-8")
            state_before = cfg.state_file.read_bytes()
            sources_conf.write_text("another-app|https://example.com/other\n", encoding="utf-8")
            self.assertFalse(store.migrate_if_needed())
            self.assertEqual(bak_path.read_text(encoding="utf-8"), "KEEP-ME\n")
            self.assertEqual(cfg.state_file.read_bytes(), state_before)

    def test_migrate_uses_default_pacman_lookup_and_hicolor_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _make_config(tmp_path)
            cfg.config_dir.mkdir(parents=True)

            hicolor = cfg.sys_root / "usr" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "mytool.png"
            hicolor.parent.mkdir(parents=True)
            hicolor.write_bytes(b"\x89PNG-hicolor")

            (cfg.config_dir / "sources.conf").write_text(
                "mytool|https://example.com/mytool|mytool|My Tool||appimage\n",
                encoding="utf-8",
            )
            fake_proc = subprocess.CompletedProcess(
                args=["pacman", "-Q", "mytool-bin"],
                returncode=0,
                stdout="mytool-bin 3.4.5-2\n",
                stderr="",
            )
            store = StateStore(cfg)
            with mock.patch("pkgapps.state.subprocess.run", return_value=fake_proc) as run_mock:
                self.assertTrue(store.migrate_if_needed())
            run_mock.assert_called_once()
            app = store.get("mytool")
            assert app is not None
            self.assertEqual(app.pkgver, "3.4.5")
            self.assertEqual(app.pkg_format, "appimage")
            self.assertTrue(app.icon_pinned)
            self.assertEqual(app.icon_source, f"system:{hicolor}")

    def test_migrate_returns_false_when_sources_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            store = StateStore(cfg)
            self.assertFalse(store.migrate_if_needed())
            self.assertFalse(cfg.state_file.exists())
            self.assertFalse((cfg.config_dir / "sources.conf.bak").exists())


if __name__ == "__main__":
    unittest.main()
