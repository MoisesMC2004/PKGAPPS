from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pkgapps.config import load_config
from pkgapps.errors import DependencyError, PkgappsError, ValidationError
from pkgapps.logging_util import configure_logging
from pkgapps.models import AppState, Confidence, ResolvedArtifact
from pkgapps.validation import (
    check_required_binaries,
    ensure_within_root,
    quote_bash_literal,
    slugify,
    validate_slug,
    validate_url,
)


class ValidationTests(unittest.TestCase):
    def test_validate_slug_accepts_valid_names(self) -> None:
        for slug in ("antigravity-ide", "app.1", "foo_bar", "a", "pkg123"):
            with self.subTest(slug=slug):
                self.assertEqual(validate_slug(slug), slug)

    def test_validate_slug_rejects_traversal_and_shell_chars(self) -> None:
        bad_slugs = (
            "",
            ".",
            "..",
            "../etc",
            "foo/bar",
            "app*",
            "-bad",
            ".hidden",
            "$(id)",
            "foo bar",
            "foo|bar",
            "AppUpper",
            "foo\nbar",
        )
        for slug in bad_slugs:
            with self.subTest(slug=slug):
                with self.assertRaises(ValidationError) as ctx:
                    validate_slug(slug)
                self.assertEqual(ctx.exception.code, "INVALID_SLUG")

    def test_slugify_normalizes_display_names(self) -> None:
        self.assertEqual(slugify("Antigravity IDE!"), "antigravity-ide")
        self.assertEqual(slugify("  My_App 2.0  "), "my-app-2-0")
        self.assertEqual(slugify("---"), "")

    def test_ensure_within_root_accepts_nested_and_rejects_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opt"
            root.mkdir()
            app = root / "myapp"
            app.mkdir()
            self.assertEqual(ensure_within_root(app, root, min_depth=1), app.resolve())

            with self.assertRaises(ValidationError) as ctx:
                ensure_within_root(root, root, min_depth=1)
            self.assertEqual(ctx.exception.code, "PATH_ESCAPE")

            with self.assertRaises(ValidationError) as ctx:
                ensure_within_root(root / ".." / "other", root, min_depth=1)
            self.assertEqual(ctx.exception.code, "PATH_ESCAPE")

            link = root / "escape"
            link.symlink_to("/etc/passwd")
            with self.assertRaises(ValidationError) as ctx:
                ensure_within_root(link, root, min_depth=1)
            self.assertEqual(ctx.exception.code, "PATH_ESCAPE")

    def test_validate_url_enforces_https_by_default(self) -> None:
        self.assertEqual(
            validate_url("https://example.com/app.tar.gz"),
            "https://example.com/app.tar.gz",
        )
        with self.assertRaises(ValidationError) as ctx:
            validate_url("http://example.com/app.tar.gz")
        self.assertEqual(ctx.exception.code, "INSECURE_HTTP")

        self.assertEqual(
            validate_url("http://example.com/app.tar.gz", allow_http=True),
            "http://example.com/app.tar.gz",
        )
        self.assertEqual(
            validate_url("file:///tmp/app.AppImage", allow_file=True),
            "file:///tmp/app.AppImage",
        )
        with self.assertRaises(ValidationError) as ctx:
            validate_url("file:///tmp/app.AppImage", allow_file=False)
        self.assertEqual(ctx.exception.code, "INVALID_SCHEME")

        for bad in ("ftp://example.com/a", "javascript:alert(1)", "https://example.com/a\nb", ""):
            with self.subTest(url=bad):
                with self.assertRaises(ValidationError):
                    validate_url(bad, allow_http=True, allow_file=True)

    def test_quote_bash_literal_escapes_shell_metachars_and_rejects_control(self) -> None:
        self.assertEqual(quote_bash_literal("$(id)"), "'$(id)'")
        self.assertEqual(quote_bash_literal("`rm`"), "'`rm`'")
        self.assertEqual(quote_bash_literal("$HOME \"hi\""), "'$HOME \"hi\"'")
        for bad in ("line1\nline2", "bad\x00null", "bad\rcr"):
            with self.subTest(value=bad):
                with self.assertRaises(ValidationError) as ctx:
                    quote_bash_literal(bad)
                self.assertEqual(ctx.exception.code, "INVALID_CHAR")

    def test_check_required_binaries(self) -> None:
        check_required_binaries(["sh"])
        with self.assertRaises(DependencyError) as ctx:
            check_required_binaries(["sh", "pkgapps-nonexistent-tool-xyz"])
        self.assertEqual(ctx.exception.code, "MISSING_DEPENDENCY")
        self.assertIn("pkgapps-nonexistent-tool-xyz", ctx.exception.message)


class ConfigAndLoggingTests(unittest.TestCase):
    def test_load_config_parses_file_without_shell_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            marker = tmp_path / "pwned"
            conf = tmp_path / "pkgapps.conf"
            conf.write_text(
                "\n".join(
                    [
                        "# comment line",
                        'REPO_NAME="customrepo"',
                        f'REPO_DIR="{tmp_path}/repo"',
                        f'BIN_PATH={tmp_path}/bin/pkgapps',
                        f'APP_BASE_DIR="{tmp_path}/opt"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            env = {
                "PKGAPPS_CONF": str(conf),
                "HOME": str(tmp_path / "home"),
                "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
                "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
            }
            cfg = load_config(env)
            self.assertEqual(cfg.repo_name, "customrepo")
            self.assertEqual(cfg.repo_dir, tmp_path / "repo")
            self.assertEqual(cfg.state_file, tmp_path / "xdg-config" / "customrepo" / "state.json")
            self.assertEqual(cfg.icons_dir, tmp_path / "xdg-config" / "customrepo" / "icons")
            self.assertEqual(cfg.log_file, tmp_path / "xdg-state" / "pkgapps" / "pkgapps.log")
            self.assertFalse(marker.exists())

            # Injecting $(touch ...) must fail slug validation instead of executing
            evil_conf = tmp_path / "evil.conf"
            evil_conf.write_text(f'REPO_NAME="$(touch {marker})"\n', encoding="utf-8")
            with self.assertRaises(ValidationError) as ctx:
                load_config({"PKGAPPS_CONF": str(evil_conf), "HOME": str(tmp_path)})
            self.assertEqual(ctx.exception.code, "INVALID_SLUG")
            self.assertFalse(marker.exists())

    def test_load_config_respects_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_config(
                {
                    "PKGAPPS_CONF": str(tmp_path / "missing.conf"),
                    "PKGAPPS_PACMAN_CONF": str(tmp_path / "pacman.conf"),
                    "PKGAPPS_HOOKS_DIR": str(tmp_path / "hooks"),
                    "PKGAPPS_SYS_ROOT": str(tmp_path / "sysroot"),
                    "HOME": str(tmp_path / "home"),
                }
            )
            self.assertEqual(cfg.repo_name, "myapps")
            self.assertEqual(cfg.pacman_conf, tmp_path / "pacman.conf")
            self.assertEqual(cfg.pacman_hooks_dir, tmp_path / "hooks")
            self.assertEqual(cfg.sys_root, tmp_path / "sysroot")

    def test_configure_logging_writes_to_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "state" / "pkgapps.log"
            logger = configure_logging(log_file, debug=True, verbose=False)
            logger.debug("debug-marker-123")
            for handler in list(logger.handlers):
                handler.flush()
                handler.close()
                logger.removeHandler(handler)
            self.assertTrue(log_file.is_file())
            self.assertIn("debug-marker-123", log_file.read_text(encoding="utf-8"))

    def test_models_round_trip_and_boundary_validation(self) -> None:
        state = AppState(
            slug="antigravity",
            orig_slug="antigravity",
            pretty_name="Antigravity",
            source_url="https://antigravity.google/download",
            resolved_url="https://storage.googleapis.com/example/Antigravity.tar.gz",
            pkg_format="tar.gz",
            arch="x86_64",
            pkgver="2.43.0",
            pkgrel="1",
            rel_bin="antigravity-app",
            icon_path="/home/u/.config/myapps/icons/antigravity.png",
            icon_source="asar:icon.png",
            icon_pinned=True,
            http_etag='"abc"',
            http_last_modified="Tue, 22 Dec 2026 21:57:00 GMT",
            http_content_length=12345,
            archive_sha256="deadbeef",
            allow_http=False,
            suid_sandbox=False,
            installed_at="2026-12-23T22:00:00Z",
            updated_at="2026-12-23T22:00:00Z",
        )
        restored = AppState.from_dict(state.to_dict())
        self.assertEqual(restored, state)
        self.assertEqual(Confidence.HIGH.value, "high")
        self.assertIsInstance(ValidationError("X", "msg"), PkgappsError)

        with self.assertRaises(ValidationError):
            AppState.from_dict({"slug": "only-slug"})

        artifact = ResolvedArtifact(
            download_url="https://example.com/a.tar.gz",
            source_url="https://example.com",
            filename="a.tar.gz",
            pkg_format="tar.gz",
            arch="x86_64",
            version_hint="1.0.0",
            provider="direct",
        )
        self.assertFalse(artifact.is_prerelease)


if __name__ == "__main__":
    unittest.main()
