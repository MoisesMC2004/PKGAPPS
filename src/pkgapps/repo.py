"""Direct local repo DB reader, package staging, and two-phase atomic transactions."""

from __future__ import annotations

import os
import re
import shutil
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path

from pkgapps.desktop import render_desktop_entry, validate_desktop_file
from pkgapps.errors import PackagingError
from pkgapps.models import AppConfig, AppState, DesktopMetadata, TransactionResult
from pkgapps.pacman import (
    refresh_desktop_caches,
    run_makepkg,
    run_pacman_upgrade,
    run_repo_add,
    sync_local_repo_db,
)
from pkgapps.pkgbuild import render_pkgbuild, validate_pkgbuild_syntax
from pkgapps.state import StateStore
from pkgapps.validation import ensure_within_root, validate_slug

_PKG_SUFFIX_RE = re.compile(r"\.pkg\.tar(?:\.(?:zst|xz|gz|bz2))?$", re.IGNORECASE)


def _parse_alpm_desc(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        header = lines[idx].strip()
        if header.startswith("%") and header.endswith("%") and len(header) > 2:
            key = header[1:-1].strip()
            values: list[str] = []
            idx += 1
            while idx < len(lines) and lines[idx].strip() != "":
                values.append(lines[idx].strip())
                idx += 1
            fields[key] = "\n".join(values)
        idx += 1
    return fields


def read_repo_db(db_path: Path) -> dict[str, dict[str, str]]:
    """Read package entries directly from a *.db.tar.gz archive without calling pacman -Slq."""
    path = Path(db_path)
    if not path.exists():
        return {}
    entries: dict[str, dict[str, str]] = {}
    try:
        with tarfile.open(path, mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if os.path.basename(member.name) != "desc":
                    continue
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                desc = _parse_alpm_desc(extracted.read().decode("utf-8", errors="replace"))
                pkg_name = desc.get("NAME")
                if pkg_name:
                    entries[pkg_name] = desc
    except (tarfile.TarError, OSError, ValueError) as exc:
        raise PackagingError("REPO_DB_CORRUPT", f"Failed reading repo DB {path}: {exc}") from exc
    return entries


def read_pkginfo_name(pkg_file: Path) -> str | None:
    """Extract pkgname from a .pkg.tar.* archive's .PKGINFO member."""
    try:
        with tarfile.open(pkg_file, mode="r:*") as tf:
            try:
                member = tf.getmember(".PKGINFO")
            except KeyError:
                return None
            extracted = tf.extractfile(member)
            if extracted is None:
                return None
            for raw in extracted.read().decode("utf-8", errors="replace").splitlines():
                line = raw.strip()
                if line.startswith("pkgname"):
                    parts = line.split("=", 1)
                    if len(parts) == 2:
                        return parts[1].strip() or None
    except (tarfile.TarError, OSError, ValueError):
        return None
    return None


def find_repo_packages(repo_dir: Path, slug: str) -> list[Path]:
    """Return exact-match package files for <slug>-bin in repo_dir (no prefix collisions)."""
    safe_slug = validate_slug(slug)
    expected_name = f"{safe_slug}-bin"
    directory = Path(repo_dir)
    if not directory.is_dir():
        return []

    exact_re = re.compile(
        rf"^{re.escape(expected_name)}-[A-Za-z0-9._+:]+-[A-Za-z0-9._]+-[A-Za-z0-9_]+\.pkg\.tar(?:\.(?:zst|xz|gz|bz2))?$"
    )
    matches: list[Path] = []
    for candidate in sorted(directory.iterdir()):
        if not candidate.is_file():
            continue
        if not _PKG_SUFFIX_RE.search(candidate.name):
            continue
        if not candidate.name.startswith(f"{expected_name}-"):
            continue
        pkginfo_name = read_pkginfo_name(candidate)
        if pkginfo_name is not None:
            if pkginfo_name == expected_name:
                matches.append(candidate)
        elif exact_re.fullmatch(candidate.name):
            matches.append(candidate)
    return matches


def _atomic_copy_into_dir(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    ensure_within_root(dest, dest_dir, min_depth=1)
    tmp_path: str | None = None
    try:
        with src.open("rb") as in_fh, tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dest_dir,
            prefix=f".{src.name}.",
            suffix=".tmp",
            delete=False,
        ) as out_fh:
            tmp_path = out_fh.name
            shutil.copyfileobj(in_fh, out_fh)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest)
        tmp_path = None
        return dest
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def stage_and_build_package(
    *,
    build_dir: Path,
    app_root: Path,
    icon_path: Path | None = None,
    slug: str,
    pkgver: str,
    pkgrel: str,
    arch: str,
    pretty_name: str,
    page_url: str,
    rel_bin: str,
    pkg_format: str,
    desktop_meta: DesktopMetadata,
    app_base_dir: Path,
    suid_sandbox: bool = False,
    makepkg_bin: str = "makepkg",
    validator_bin: str = "desktop-file-validate",
    bash_bin: str = "bash",
) -> Path:
    """Stage app_root, validated .desktop, icon, and PKGBUILD, then build .pkg.tar.zst."""
    safe_slug = validate_slug(slug)
    work = Path(build_dir)
    srcdir = work / "src"
    staged_root = srcdir / "app_root"
    if staged_root.exists():
        shutil.rmtree(staged_root)
    srcdir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(app_root, staged_root, symlinks=True)

    icon_ext: str | None = None
    if icon_path is not None:
        icon_src = Path(icon_path)
        icon_ext = icon_src.suffix.lower().lstrip(".")
        shutil.copyfile(icon_src, srcdir / f"{safe_slug}.{icon_ext}")

    desktop_path = srcdir / f"{safe_slug}.desktop"
    desktop_content = render_desktop_entry(safe_slug, desktop_meta, has_icon=icon_ext is not None)
    desktop_path.write_text(desktop_content, encoding="utf-8")
    validate_desktop_file(desktop_path, validator_bin=validator_bin)

    pkgbuild_path = work / "PKGBUILD"
    pkgbuild_content = render_pkgbuild(
        slug=safe_slug,
        pkgver=pkgver,
        pkgrel=pkgrel,
        arch=arch,
        pretty_name=pretty_name,
        page_url=page_url,
        rel_bin=rel_bin,
        pkg_format=pkg_format,
        icon_ext=icon_ext,
        app_base_dir=app_base_dir,
        suid_sandbox=suid_sandbox,
    )
    pkgbuild_path.write_text(pkgbuild_content, encoding="utf-8")
    validate_pkgbuild_syntax(pkgbuild_path, bash_bin=bash_bin)

    return run_makepkg(work, makepkg_bin=makepkg_bin)


def install_or_update_package(
    *,
    config: AppConfig,
    state_store: StateStore,
    staged_pkg: Path,
    new_state: AppState,
    old_version: str | None = None,
    action: str = "install",
    pacman_upgrade_fn: Callable[[Path], None] | None = None,
    repo_add_fn: Callable[[Path, Path], None] | None = None,
    sync_fn: Callable[[], None] | None = None,
    refresh_caches_fn: Callable[[], None] | None = None,
) -> TransactionResult:
    """Execute a two-phase package transaction: pacman -U first, then promote repo & state."""
    safe_slug = validate_slug(new_state.slug)
    upgrade = (lambda p: run_pacman_upgrade(p, use_sudo=True)) if pacman_upgrade_fn is None else pacman_upgrade_fn
    add_to_repo = (
        (lambda db, p: run_repo_add(db, p, use_sudo=False)) if repo_add_fn is None else repo_add_fn
    )
    sync_repo = (
        (lambda: sync_local_repo_db(config.pacman_conf, config.repo_name, use_sudo=True))
        if sync_fn is None
        else sync_fn
    )
    refresh_caches = (
        (lambda: refresh_desktop_caches(sys_root=config.sys_root, use_sudo=True))
        if refresh_caches_fn is None
        else refresh_caches_fn
    )

    # Phase 1: Install/upgrade from staging BEFORE touching repo_dir, repo DB, or state.json.
    try:
        upgrade(staged_pkg)
    except PackagingError as exc:
        return TransactionResult(
            slug=safe_slug,
            action=action,
            ok=False,
            old_version=old_version,
            new_version=new_state.pkgver,
            error_code=exc.code,
            error_message=exc.message,
            rolled_back=True,
        )

    # Phase 2: Promote package atomically, update repo DB, remove stale exact matches, sync & persist state.
    repo_db = config.repo_dir / f"{config.repo_name}.db.tar.gz"
    old_exact_pkgs = find_repo_packages(config.repo_dir, safe_slug)
    existed_before = (config.repo_dir / staged_pkg.name).exists()
    promoted_pkg = _atomic_copy_into_dir(staged_pkg, config.repo_dir)
    try:
        add_to_repo(repo_db, promoted_pkg)
    except BaseException:
        if not existed_before and promoted_pkg.exists():
            safe_promoted = ensure_within_root(promoted_pkg, config.repo_dir, min_depth=1)
            safe_promoted.unlink()
        raise

    for stale in old_exact_pkgs:
        if stale.resolve() != promoted_pkg.resolve() and stale.exists():
            safe_stale = ensure_within_root(stale, config.repo_dir, min_depth=1)
            safe_stale.unlink()

    sync_repo()
    state_store.upsert(new_state)
    refresh_caches()

    return TransactionResult(
        slug=safe_slug,
        action=action,
        ok=True,
        old_version=old_version,
        new_version=new_state.pkgver,
        pkg_file=promoted_pkg,
    )
