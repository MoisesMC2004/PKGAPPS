"""Tests for FreeDesktop .desktop generation and hardened PKGBUILD emission."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from pkgapps.desktop import (
    escape_desktop_exec_arg,
    harvest_desktop_metadata,
    normalize_categories,
    parse_desktop_file,
    render_desktop_entry,
    validate_desktop_file,
)
from pkgapps.errors import PackagingError, ValidationError
from pkgapps.models import DesktopMetadata
from pkgapps.pkgbuild import (
    kernel_allows_unprivileged_userns,
    render_pkgbuild,
    should_enable_suid_sandbox,
    validate_pkgbuild_syntax,
)


def _write_simple_asar(asar_path: Path, files: dict[str, bytes]) -> None:
    payload = bytearray()
    root_files: dict[str, object] = {}
    for rel_path, data in files.items():
        offset = len(payload)
        payload.extend(data)
        root_files[rel_path] = {"offset": str(offset), "size": len(data)}
    header_bytes = json.dumps({"files": root_files}).encode("utf-8")
    pad = (4 - (len(header_bytes) % 4)) % 4
    padded = header_bytes + b"\x00" * pad
    prefix = struct.pack("<4I", 4, 8 + len(padded), 4 + len(padded), len(header_bytes))
    asar_path.write_bytes(prefix + padded + bytes(payload))


class DesktopTests(unittest.TestCase):
    def test_parses_only_desktop_entry_section_and_preserves_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            desktop = Path(tmp) / "antigravity.desktop"
            desktop.write_text(
                "[Desktop Entry]\n"
                "Name=Antigravity\n"
                "Comment=Agentic IDE\n"
                "Exec=/opt/antigravity/antigravity %U\n"
                "Icon=antigravity\n"
                "Terminal=false\n"
                "Type=Application\n"
                "Categories=Utility;Development;WeirdUnknownCat;\n"
                "StartupWMClass=Antigravity\n"
                "MimeType=x-scheme-handler/antigravity;\n"
                "\n"
                "[Desktop Action new-window]\n"
                "Name=New Window\n"
                "Exec=/opt/antigravity/other-action --new-window\n"
                "Icon=wrong-icon\n",
                encoding="utf-8",
            )
            meta = parse_desktop_file(desktop)
            self.assertEqual(meta.name, "Antigravity")
            self.assertEqual(meta.comment, "Agentic IDE")
            self.assertEqual(meta.startup_wm_class, "Antigravity")
            self.assertEqual(meta.mime_types, ("x-scheme-handler/antigravity;",))
            self.assertFalse(meta.terminal)
            self.assertEqual(meta.exec_hint, "/opt/antigravity/antigravity %U")
            self.assertEqual(meta.icon_hint, "antigravity")
            # Multiple main categories normalized to exactly one main category.
            self.assertEqual(meta.categories, ("Development",))

    def test_normalize_categories_keeps_single_main_and_valid_additional(self) -> None:
        self.assertEqual(
            normalize_categories(["Utility", "Development", "IDE", "BogusCat", "IDE"]),
            ("Development", "IDE"),
        )
        self.assertEqual(normalize_categories(["Unknown"]), ("Utility",))
        self.assertEqual(normalize_categories([]), ("Utility",))

    def test_harvest_fallback_startup_wm_class_from_asar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "app"
            res = app_dir / "resources"
            res.mkdir(parents=True)
            _write_simple_asar(
                res / "app.asar",
                {
                    "package.json": json.dumps({"name": "demo-app", "productName": "Demo Studio"}).encode("utf-8"),
                    "product.json": json.dumps({"applicationName": "demo-studio"}).encode("utf-8"),
                },
            )
            meta = harvest_desktop_metadata(app_dir, slug="demo", pretty_name="Demo")
            self.assertEqual(meta.name, "Demo")
            self.assertEqual(meta.startup_wm_class, "Demo Studio")
            self.assertEqual(meta.categories, ("Utility",))

    def test_render_and_validate_antigravity_desktop_zero_errors_zero_hints(self) -> None:
        meta = DesktopMetadata(
            name="Antigravity",
            comment="Agentic coding workspace",
            categories=normalize_categories(["Utility", "Development", "IDE"]),
            startup_wm_class="Antigravity",
            mime_types=("x-scheme-handler/antigravity;",),
            terminal=False,
        )
        content = render_desktop_entry("antigravity", meta)
        self.assertIn("Exec=/usr/bin/antigravity %U\n", content)
        self.assertIn("TryExec=/usr/bin/antigravity\n", content)
        self.assertIn("Icon=antigravity\n", content)
        self.assertIn("StartupWMClass=Antigravity\n", content)
        self.assertIn("MimeType=x-scheme-handler/antigravity;\n", content)
        self.assertIn("Categories=Development;IDE;\n", content)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "antigravity.desktop"
            out.write_text(content, encoding="utf-8")
            # Real /usr/bin/desktop-file-validate must exit 0 with empty stdout/stderr.
            validate_desktop_file(out)

    def test_escape_desktop_exec_arg_quotes_reserved_chars(self) -> None:
        self.assertEqual(escape_desktop_exec_arg("/usr/bin/my-app"), "/usr/bin/my-app")
        self.assertEqual(escape_desktop_exec_arg("/usr/bin/my app"), '"/usr/bin/my app"')
        self.assertEqual(escape_desktop_exec_arg('/tmp/a$b"c'), '"/tmp/a\\$b\\"c"')

    def test_validate_desktop_file_rejects_invalid_and_hints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.desktop"
            bad.write_text("[Desktop Entry]\nName=Bad\nType=Application\nExec=/bin/true\nCategories=Utility;Development;\n", encoding="utf-8")
            with self.assertRaises(PackagingError):
                validate_desktop_file(bad)

    def test_render_iconless_terminal_desktop_passes_validate_zero_hints(self) -> None:
        meta = DesktopMetadata(
            name="CLI Tool",
            comment="Interactive terminal tool",
            categories=("Utility",),
            startup_wm_class="",
            mime_types=(),
            terminal=True,
        )
        content = render_desktop_entry("cli-tool", meta, has_icon=False)
        self.assertIn("Exec=/usr/bin/cli-tool\n", content)
        self.assertNotIn("%U", content)
        self.assertIn("Icon=application-x-executable\n", content)
        self.assertIn("Terminal=true\n", content)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cli-tool.desktop"
            out.write_text(content, encoding="utf-8")
            validate_desktop_file(out)


class PkgbuildTests(unittest.TestCase):
    def test_anti_rce_escaping_in_generated_pkgbuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentinel = root / "pkgapps_rce_test"
            evil_name = f"Evil $(touch {sentinel})"
            evil_url = f"https://example.com/?a=$(id)&b=`uname`"
            evil_bin = "my app$1"

            rendered = render_pkgbuild(
                slug="evil-app",
                pkgver="1.2.3",
                pkgrel="1",
                arch="x86_64",
                pretty_name=evil_name,
                page_url=evil_url,
                rel_bin=evil_bin,
                pkg_format="tar.gz",
                icon_ext="png",
                app_base_dir=Path("/opt"),
                suid_sandbox=False,
            )
            pkgbuild = root / "PKGBUILD"
            pkgbuild.write_text(rendered, encoding="utf-8")
            validate_pkgbuild_syntax(pkgbuild)

            # Evaluate variable assignments in bash and confirm ZERO command execution.
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'source "$1"; printf "%s\\n%s\\n%s\\n" "$pkgdesc" "$url" "$_rel_bin"',
                    "--",
                    str(pkgbuild),
                ],
                shell=False,
                capture_output=True,
                text=True,
                check=True,
            )
            lines = proc.stdout.splitlines()
            self.assertFalse(sentinel.exists(), "Injected shell command executed!")
            self.assertEqual(lines[0], f"{evil_name} (Precompiled Package)")
            self.assertEqual(lines[1], evil_url)
            self.assertEqual(lines[2], evil_bin)

    def test_rejects_control_characters_in_pkgbuild_fields(self) -> None:
        with self.assertRaises(ValidationError):
            render_pkgbuild(
                slug="demo",
                pkgver="1.0.0",
                pkgrel="1",
                arch="x86_64",
                pretty_name="Bad\nInjected",
                page_url="https://example.com",
                rel_bin="demo",
                pkg_format="tar.gz",
                icon_ext="png",
                app_base_dir=Path("/opt"),
            )
        with self.assertRaises(ValidationError):
            render_pkgbuild(
                slug="demo",
                pkgver="1.0.0",
                pkgrel="1",
                arch="x86_64",
                pretty_name="Demo",
                page_url="https://example.com\x00evil",
                rel_bin="demo",
                pkg_format="tar.gz",
                icon_ext="png",
                app_base_dir=Path("/opt"),
            )

    def test_chrome_sandbox_policy_0755_default_and_4755_opt_in_with_elf_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_enabled = Path(tmp) / "userns_on"
            proc_enabled.write_text("1\n", encoding="utf-8")
            proc_disabled = Path(tmp) / "userns_off"
            proc_disabled.write_text("0\n", encoding="utf-8")

            self.assertTrue(kernel_allows_unprivileged_userns(proc_enabled))
            self.assertFalse(kernel_allows_unprivileged_userns(proc_disabled))
            self.assertFalse(should_enable_suid_sandbox(suid_sandbox_flag=False, proc_path=proc_enabled))
            self.assertTrue(should_enable_suid_sandbox(suid_sandbox_flag=True, proc_path=proc_enabled))
            self.assertTrue(should_enable_suid_sandbox(suid_sandbox_flag=False, proc_path=proc_disabled))

        default_pb = render_pkgbuild(
            slug="demo",
            pkgver="1.0.0",
            pkgrel="1",
            arch="x86_64",
            pretty_name="Demo",
            page_url="https://example.com",
            rel_bin="demo",
            pkg_format="tar.gz",
            icon_ext="png",
            app_base_dir=Path("/opt"),
            suid_sandbox=False,
        )
        self.assertIn("0755", default_pb)
        self.assertNotIn("4755", default_pb)

        suid_pb = render_pkgbuild(
            slug="demo",
            pkgver="1.0.0",
            pkgrel="1",
            arch="x86_64",
            pretty_name="Demo",
            page_url="https://example.com",
            rel_bin="demo",
            pkg_format="tar.gz",
            icon_ext="png",
            app_base_dir=Path("/opt"),
            suid_sandbox=True,
        )
        self.assertIn("4755", suid_pb)
        self.assertIn("! -L", suid_pb)
        self.assertIn("7f454c46", suid_pb)

    def test_appimage_wrapper_and_svg_icon_and_arch(self) -> None:
        pb = render_pkgbuild(
            slug="mytool",
            pkgver="2.0.0",
            pkgrel="1",
            arch="aarch64",
            pretty_name="My Tool",
            page_url="https://example.com",
            rel_bin="AppRun",
            pkg_format="AppImage",
            icon_ext="svg",
            app_base_dir=Path("/opt"),
            suid_sandbox=False,
        )
        self.assertIn("arch=('aarch64')", pb)
        self.assertIn("options=('!strip' '!debug')", pb)
        self.assertIn("export APPDIR=", pb)
        self.assertIn('exec "$APPDIR/', pb)
        self.assertIn("hicolor/scalable/apps/$_slug.$_icon_ext", pb)
        self.assertIn("pixmaps/$_slug.$_icon_ext", pb)
        self.assertIn("_icon_ext=svg", pb)
        self.assertNotIn("ln -s", pb)

        with tempfile.TemporaryDirectory() as tmp:
            pkgbuild = Path(tmp) / "PKGBUILD"
            pkgbuild.write_text(pb, encoding="utf-8")
            validate_pkgbuild_syntax(pkgbuild)

        tar_pb = render_pkgbuild(
            slug="mytool",
            pkgver="2.0.0",
            pkgrel="1",
            arch="x86_64",
            pretty_name="My Tool",
            page_url="https://example.com",
            rel_bin="bin/mytool",
            pkg_format="tar.xz",
            icon_ext="png",
            app_base_dir=Path("/opt"),
        )
        self.assertIn("arch=('x86_64')", tar_pb)
        self.assertIn("ln -s", tar_pb)
        self.assertIn("hicolor/256x256/apps/$_slug.$_icon_ext", tar_pb)
        self.assertIn("pixmaps/$_slug.$_icon_ext", tar_pb)
        self.assertIn("_icon_ext=png", tar_pb)

    def test_iconless_pkgbuild_omits_icon_install_and_passes_bash_n(self) -> None:
        pb = render_pkgbuild(
            slug="cli-tool",
            pkgver="1.0.0",
            pkgrel="1",
            arch="x86_64",
            pretty_name="CLI Tool",
            page_url="https://example.com",
            rel_bin="cli-tool",
            pkg_format="tar.gz",
            icon_ext=None,
            app_base_dir=Path("/opt"),
        )
        self.assertNotIn("_icon_ext=", pb)
        self.assertNotIn("hicolor", pb)
        self.assertNotIn("pixmaps", pb)
        with tempfile.TemporaryDirectory() as tmp:
            pkgbuild = Path(tmp) / "PKGBUILD"
            pkgbuild.write_text(pb, encoding="utf-8")
            validate_pkgbuild_syntax(pkgbuild)


if __name__ == "__main__":
    unittest.main()
