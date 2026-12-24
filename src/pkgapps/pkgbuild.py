"""Hardened PKGBUILD generator with strict shell quoting and chrome-sandbox policy."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath

from pkgapps.errors import DependencyError, PackagingError, ValidationError
from pkgapps.validation import quote_bash_literal, validate_slug
from pkgapps.versioning import normalize_pkgver

_VALID_ICON_EXTS = frozenset({"png", "svg"})
_VALID_ARCHES = frozenset({"x86_64", "aarch64", "armv7h", "i686", "any"})
_PKGREL_RE = re.compile(r"^[1-9][0-9]*(?:\.[0-9]+)?$")
_DEFAULT_USERNS_PROC = Path("/proc/sys/kernel/unprivileged_userns_clone")


def kernel_allows_unprivileged_userns(proc_path: Path = _DEFAULT_USERNS_PROC) -> bool:
    """Return True when the kernel permits unprivileged user namespaces (default on Arch)."""
    try:
        raw = Path(proc_path).read_text(encoding="utf-8").strip()
    except OSError:
        return True
    return raw != "0"


def should_enable_suid_sandbox(
    *,
    suid_sandbox_flag: bool = False,
    proc_path: Path = _DEFAULT_USERNS_PROC,
) -> bool:
    """Enable chrome-sandbox 4755 only when explicitly requested or userns is disabled."""
    return bool(suid_sandbox_flag) or not kernel_allows_unprivileged_userns(proc_path)


def _single_quote_bash(value: str) -> str:
    """Always wrap a validated single-line string in single quotes for PKGBUILD readability."""
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValidationError("INVALID_CHAR", f"Control character in shell literal: {value!r}")
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _validate_rel_bin(rel_bin: str) -> str:
    if not isinstance(rel_bin, str) or not rel_bin or "\x00" in rel_bin or "\n" in rel_bin or "\r" in rel_bin:
        raise ValidationError("INVALID_REL_BIN", f"Invalid relative binary path: {rel_bin!r}")
    if rel_bin.startswith("/"):
        raise ValidationError("INVALID_REL_BIN", f"Relative binary path must not be absolute: {rel_bin!r}")
    parts = PurePosixPath(rel_bin.replace("\\", "/")).parts
    if not parts or ".." in parts:
        raise ValidationError("INVALID_REL_BIN", f"Relative binary path escapes app dir: {rel_bin!r}")
    return rel_bin


def render_pkgbuild(
    *,
    slug: str,
    pkgver: str,
    pkgrel: str,
    arch: str,
    pretty_name: str,
    page_url: str,
    rel_bin: str,
    pkg_format: str,
    icon_ext: str | None = None,
    app_base_dir: Path,
    suid_sandbox: bool = False,
) -> str:
    """Render a strictly quoted, injection-safe PKGBUILD for a precompiled Linux app."""
    safe_slug = validate_slug(slug)
    safe_pkgver = normalize_pkgver(pkgver)
    if not _PKGREL_RE.fullmatch(str(pkgrel).strip()):
        raise ValidationError("INVALID_PKGREL", f"Invalid pkgrel: {pkgrel!r}")
    safe_pkgrel = str(pkgrel).strip()

    if arch not in _VALID_ARCHES:
        raise ValidationError("INVALID_ARCH", f"Unsupported package architecture: {arch!r}")

    safe_rel_bin = _validate_rel_bin(rel_bin)
    safe_icon_ext: str | None = None
    if icon_ext is not None:
        safe_icon_ext = icon_ext.lower().lstrip(".")
        if safe_icon_ext not in _VALID_ICON_EXTS:
            raise ValidationError("INVALID_ICON_EXT", f"Unsupported icon extension: {icon_ext!r}")

    if not str(app_base_dir).startswith("/"):
        raise ValidationError("INVALID_PATH", f"app_base_dir must be absolute: {app_base_dir!r}")

    opt_dir = f"{str(app_base_dir).rstrip('/')}/{safe_slug}"
    is_appimage = pkg_format.lower() == "appimage"

    q_pkgname = quote_bash_literal(f"{safe_slug}-bin")
    q_slug = quote_bash_literal(safe_slug)
    q_pkgver = quote_bash_literal(safe_pkgver)
    q_pkgrel = quote_bash_literal(safe_pkgrel)
    q_arch = _single_quote_bash(arch)
    q_pkgdesc = quote_bash_literal(f"{pretty_name} (Precompiled Package)")
    q_url = quote_bash_literal(page_url)
    q_provides = _single_quote_bash(safe_slug)
    q_conflicts = _single_quote_bash(safe_slug)
    q_opt_dir = quote_bash_literal(opt_dir)
    q_rel_bin = quote_bash_literal(safe_rel_bin)

    icon_var_line = ""
    icon_install_block = ""
    if safe_icon_ext is not None:
        q_icon_ext = quote_bash_literal(safe_icon_ext)
        icon_hicolor_subdir = "scalable" if safe_icon_ext == "svg" else "256x256"
        icon_var_line = f"_icon_ext={q_icon_ext}\n"
        icon_install_block = (
            f'    install -Dm644 "$srcdir/$_slug.$_icon_ext" "$pkgdir/usr/share/icons/hicolor/{icon_hicolor_subdir}/apps/$_slug.$_icon_ext"\n'
            '    install -Dm644 "$srcdir/$_slug.$_icon_ext" "$pkgdir/usr/share/pixmaps/$_slug.$_icon_ext"\n'
        )

    if suid_sandbox:
        sandbox_block = (
            '    find "$pkgdir$_opt_dir" -type f -name "chrome-sandbox" -print0 | while IFS= read -r -d "" _sb; do\n'
            '        if [ -f "$_sb" ] && [ ! -L "$_sb" ]; then\n'
            '            _magic="$(od -An -tx1 -N4 "$_sb" | tr -d " \\n")"\n'
            '            if [ "$_magic" = "7f454c46" ]; then\n'
            '                chmod 4755 "$_sb"\n'
            "            fi\n"
            "        fi\n"
            "    done"
        )
    else:
        sandbox_block = (
            '    find "$pkgdir$_opt_dir" -type f -name "chrome-sandbox" -exec chmod 0755 {} +'
        )

    if is_appimage:
        wrapper_header = quote_bash_literal("#!/bin/sh")
        wrapper_export = quote_bash_literal(f"export APPDIR={_single_quote_bash(opt_dir)}")
        wrapper_exec = quote_bash_literal(f'exec "$APPDIR/"{_single_quote_bash(safe_rel_bin)} "$@"')
        launcher_block = (
            '    install -d "$pkgdir/usr/bin"\n'
            f'    printf \'%s\\n%s\\n%s\\n\' {wrapper_header} {wrapper_export} {wrapper_exec} > "$pkgdir/usr/bin/$_slug"\n'
            '    chmod 0755 "$pkgdir/usr/bin/$_slug"'
        )
    else:
        launcher_block = (
            '    install -d "$pkgdir/usr/bin"\n'
            '    ln -s "$_opt_dir/$_rel_bin" "$pkgdir/usr/bin/$_slug"'
        )

    return (
        f"pkgname={q_pkgname}\n"
        f"_slug={q_slug}\n"
        f"_opt_dir={q_opt_dir}\n"
        f"_rel_bin={q_rel_bin}\n"
        f"{icon_var_line}"
        f"pkgver={q_pkgver}\n"
        f"pkgrel={q_pkgrel}\n"
        f"pkgdesc={q_pkgdesc}\n"
        f"arch=({q_arch})\n"
        f"url={q_url}\n"
        "license=('custom')\n"
        f"provides=({q_provides})\n"
        f"conflicts=({q_conflicts})\n"
        "options=('!strip' '!debug')\n"
        "\n"
        "package() {\n"
        '    install -d "$pkgdir$_opt_dir"\n'
        '    cp -a "$srcdir/app_root/." "$pkgdir$_opt_dir/"\n'
        '    find "$pkgdir$_opt_dir" -exec chmod u-s,g-s {} +\n'
        '    if [ -e "$pkgdir$_opt_dir/$_rel_bin" ] && [ ! -L "$pkgdir$_opt_dir/$_rel_bin" ]; then\n'
        '        chmod 0755 "$pkgdir$_opt_dir/$_rel_bin"\n'
        "    fi\n"
        f"{sandbox_block}\n"
        f"{launcher_block}\n"
        '    install -Dm644 "$srcdir/$_slug.desktop" "$pkgdir/usr/share/applications/$_slug.desktop"\n'
        f"{icon_install_block}"
        "}\n"
    )


def validate_pkgbuild_syntax(pkgbuild_path: Path, *, bash_bin: str = "bash") -> None:
    """Validate generated PKGBUILD syntax with `bash -n`."""
    target = Path(pkgbuild_path)
    try:
        proc = subprocess.run(
            [bash_bin, "-n", str(target)],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DependencyError(
            "MISSING_DEPENDENCY",
            f"Required shell {bash_bin!r} not found for PKGBUILD validation.",
        ) from exc
    except OSError as exc:
        raise PackagingError("PKGBUILD_INVALID", f"Failed executing {bash_bin} -n: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PackagingError(
            "PKGBUILD_INVALID",
            f"PKGBUILD failed bash -n validation: {detail}",
            details={"returncode": proc.returncode, "output": detail},
        )
