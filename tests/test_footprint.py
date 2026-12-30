"""Tests for hardened Factory Reset footprint discovery and safe deletion."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from pkgapps.errors import ValidationError
from pkgapps.footprint import (
    discover_footprints,
    discover_system_siblings,
    execute_factory_reset,
    validate_app_install_dir,
)
from pkgapps.keyring import KeyringItem, KeyringListResult
from pkgapps.models import AppConfig, AppState, FootprintItem


def _make_config(root: Path, *, app_base_dir: Path | None = None) -> AppConfig:
    sys_root = root / "sys"
    config_dir = root / "home" / ".config" / "myapps"
    return AppConfig(
        repo_name="myapps",
        repo_dir=root / "repo",
        bin_path=root / "bin" / "pkgapps",
        app_base_dir=app_base_dir or (root / "opt"),
        pacman_conf=root / "pacman.conf",
        pacman_hooks_dir=root / "hooks",
        config_dir=config_dir,
        state_file=config_dir / "state.json",
        icons_dir=config_dir / "icons",
        log_file=root / "home" / ".local" / "state" / "pkgapps" / "pkgapps.log",
        sys_root=sys_root,
    )


def _make_app(slug: str, pretty: str, *, orig_slug: str | None = None) -> AppState:
    return AppState(
        slug=slug,
        orig_slug=orig_slug or slug,
        pretty_name=pretty,
        source_url=f"https://example.com/{slug}",
        resolved_url=f"https://example.com/{slug}-1.0.0.tar.gz",
        pkg_format="tar.gz",
        arch="x86_64",
        pkgver="1.0.0",
        pkgrel="1",
        rel_bin=slug,
    )


class FootprintTests(unittest.TestCase):
    def test_antigravity_ide_plus_system_antigravity_protects_shared_and_vendor_infra(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            home = root / "home"

            # Installed app dir for antigravity-ide with vendor dotdir reference (.gemini)
            ide_dir = cfg.app_base_dir / "antigravity-ide"
            ext_dir = ide_dir / "resources" / "app" / "extensions" / "agy"
            ext_dir.mkdir(parents=True)
            (ext_dir / "package.json").write_text(
                json.dumps(
                    {
                        "name": "agy",
                        "displayName": "Antigravity Agent",
                        "configuration": {"title": "Antigravity"},
                        "contributes": {"path": "**/.gemini/antigravity/config"},
                    }
                ),
                encoding="utf-8",
            )
            (ide_dir / "resources" / "app" / "product.json").write_text(
                json.dumps({"applicationName": "antigravity-ide", "dataFolderName": ".antigravity-ide"}),
                encoding="utf-8",
            )

            # System sibling Omarchy package: antigravity (/usr/share/applications/antigravity.desktop)
            sys_apps = cfg.sys_root / "usr" / "share" / "applications"
            sys_apps.mkdir(parents=True)
            (sys_apps / "antigravity.desktop").write_text(
                "[Desktop Entry]\n"
                "Name=Antigravity\n"
                "Exec=/usr/bin/antigravity %U\n"
                "StartupWMClass=Antigravity\n"
                "Type=Application\n",
                encoding="utf-8",
            )

            # Populate $HOME with shared, exclusive, sibling-owned, and generic infra dirs.
            gemini = home / ".gemini"
            for rel, content in (
                (".gemini/antigravity/state.json", "{}"),
                # Contains word "antigravity" to prove NO content-scrape leak!
                (".gemini/config/settings.json", '{"owner": "antigravity-ide"}'),
                (".gemini/bin/helper", "#!/bin/sh\n"),
                (".gemini/plugins/p1", "plugin"),
                (".gemini/skills/s1", "skill"),
                (".config/antigravity-ide/User/settings.json", "{}"),
                (".config/Antigravity/User/settings.json", "{}"),
            ):
                p = home / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")

            kr_items = KeyringListResult(
                items=(
                    KeyringItem("/item/ag", "Antigravity Token", {"service": "antigravity"}),
                    KeyringItem("/item/ide", "Antigravity IDE Token", {"service": "antigravity-ide"}),
                    KeyringItem("/item/unrelated", "GitHub Token", {"service": "github"}),
                ),
                warning=None,
            )

            ide_app = _make_app("antigravity-ide", "Antigravity IDE")
            siblings = discover_system_siblings(
                [ide_app],
                [],
                config=cfg,
                home=home,
                pacman_qq_fn=lambda: ["antigravity", "antigravity-ide-bin", "bash"],
            )
            self.assertTrue(any(s.slug == "antigravity" for s in siblings))

            result = discover_footprints(
                [ide_app],
                [],
                config=cfg,
                home=home,
                proc_root=root / "empty_proc",
                pacman_qq_fn=lambda: ["antigravity", "antigravity-ide-bin", "bash"],
                keyring_list_fn=lambda: kr_items,
            )

            exclusive_targets = {item.target for item in result.exclusive}
            shared_by_target = {item.target: item.shared_with for item in result.shared}

            # ~/.gemini/antigravity MUST be shared with system Antigravity, never exclusive.
            shared_gemini_ag = str(gemini / "antigravity")
            self.assertNotIn(shared_gemini_ag, exclusive_targets)
            self.assertIn(shared_gemini_ag, shared_by_target)
            self.assertIn("Antigravity", shared_by_target[shared_gemini_ag])

            # Generic vendor infra dirs MUST NEVER appear in exclusive OR shared.
            for forbidden_name in ("config", "bin", "plugins", "skills"):
                forbidden = str(gemini / forbidden_name)
                self.assertNotIn(forbidden, exclusive_targets)
                self.assertNotIn(forbidden, shared_by_target)

            # App-specific XDG dir is exclusive; sibling Electron dir is untouched.
            self.assertIn(str(home / ".config" / "antigravity-ide"), exclusive_targets)
            self.assertNotIn(str(home / ".config" / "Antigravity"), exclusive_targets)

            # Keyring separation.
            self.assertIn("/item/ide", exclusive_targets)
            self.assertNotIn("/item/ag", exclusive_targets)
            self.assertIn("/item/ag", shared_by_target)
            self.assertNotIn("/item/unrelated", exclusive_targets)
            self.assertNotIn("/item/unrelated", shared_by_target)

    def test_standalone_factory_reset_selective_deselection_and_refuses_shared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            home = root / "home"
            cfg_dir = home / ".config" / "demo-app"
            cache_dir = home / ".cache" / "demo-app"
            cfg_dir.mkdir(parents=True)
            cache_dir.mkdir(parents=True)
            (cfg_dir / "prefs.json").write_text("{}", encoding="utf-8")
            (cache_dir / "blob").write_bytes(b"12345")

            app = _make_app("demo-app", "Demo App")
            result = discover_footprints(
                [app],
                [],
                config=cfg,
                home=home,
                proc_root=root / "empty_proc",
                pacman_qq_fn=lambda: ["demo-app-bin"],
                keyring_list_fn=lambda: KeyringListResult(
                    items=(KeyringItem("/item/demo", "Demo App Login", {"service": "demo-app"}),),
                    warning=None,
                ),
            )
            excl_map = {item.target: item for item in result.exclusive}
            self.assertIn(str(cfg_dir), excl_map)
            self.assertIn(str(cache_dir), excl_map)
            self.assertIn("/item/demo", excl_map)

            # Delete ONLY cache_dir and keyring item; keep cfg_dir (deselected by user).
            purged_seen: list[str] = []

            def fake_purge(paths):
                from pkgapps.keyring import KeyringPurgeResult

                purged_seen.extend(paths)
                return KeyringPurgeResult(purged=tuple(paths), failed=(), warning=None)

            report = execute_factory_reset(
                [excl_map[str(cache_dir)], excl_map["/item/demo"]],
                config=cfg,
                home=home,
                keyring_purge_fn=fake_purge,
            )
            self.assertFalse(cache_dir.exists())
            self.assertTrue(cfg_dir.exists())
            self.assertEqual(purged_seen, ["/item/demo"])
            self.assertEqual(report.purged_keyring, ("/item/demo",))
            self.assertEqual(report.failed, ())

            # Must refuse any item with shared_with populated.
            shared_item = FootprintItem(
                kind="path",
                target=str(cfg_dir),
                label="cfg",
                size_bytes=2,
                shared_with=("OtherApp",),
            )
            with self.assertRaises(ValidationError):
                execute_factory_reset([shared_item], config=cfg, home=home)

    def test_rejects_symlink_escapes_protected_dirs_and_invalid_install_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            home = root / "home"
            (home / ".config").mkdir(parents=True)
            (home / ".ssh").mkdir(parents=True)
            (home / ".ssh" / "id_ed25519").write_text("SECRET", encoding="utf-8")

            outside = root / "outside_target"
            outside.mkdir()
            (outside / "important.txt").write_text("KEEP", encoding="utf-8")

            (home / ".cache").mkdir(parents=True)
            os.symlink(outside, home / ".config" / "demo-app")
            os.symlink(home / ".ssh", home / ".cache" / "demo-app")

            app = _make_app("demo-app", "Demo App")
            result = discover_footprints(
                [app],
                [],
                config=cfg,
                home=home,
                proc_root=root / "empty_proc",
                pacman_qq_fn=lambda: [],
                keyring_list_fn=lambda: KeyringListResult(items=(), warning="No D-Bus session"),
            )
            self.assertEqual(result.exclusive, ())
            self.assertEqual(result.keyring_warning, "No D-Bus session")
            self.assertTrue((outside / "important.txt").exists())
            self.assertTrue((home / ".ssh" / "id_ed25519").exists())

            # Direct execute_factory_reset must also refuse symlink escape / protected root.
            bad_item = FootprintItem(
                kind="path",
                target=str(home / ".config" / "demo-app"),
                label="escape",
                size_bytes=0,
                shared_with=(),
            )
            reset_rep = execute_factory_reset([bad_item], config=cfg, home=home)
            self.assertEqual(reset_rep.deleted_paths, ())
            self.assertEqual(len(reset_rep.failed), 1)
            self.assertTrue((outside / "important.txt").exists())

            # validate_app_install_dir rejects traversal, globs, and escaping symlinks.
            cfg.app_base_dir.mkdir(parents=True)
            for bad_slug in (".", "..", "*", "../etc", "foo/bar", ""):
                with self.assertRaises(ValidationError):
                    validate_app_install_dir(bad_slug, cfg.app_base_dir)
            os.symlink(outside, cfg.app_base_dir / "escape-app")
            with self.assertRaises(ValidationError):
                validate_app_install_dir("escape-app", cfg.app_base_dir)
            valid_dir = validate_app_install_dir("safe-app", cfg.app_base_dir)
            self.assertEqual(valid_dir, (cfg.app_base_dir / "safe-app").resolve())


if __name__ == "__main__":
    unittest.main()
