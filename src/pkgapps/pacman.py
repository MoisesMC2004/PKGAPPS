"""Controlled subprocess wrappers for makepkg, repo-add, repo-remove, and pacman."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from pkgapps.errors import DependencyError, PackagingError
from pkgapps.validation import validate_slug

_logger = logging.getLogger("pkgapps")
_SECTION_RE = re.compile(r"^\[([^\]]+)\]$")


def _run_tool(
    argv: list[str],
    *,
    error_code: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    use_sudo: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = ["sudo", *argv] if use_sudo else list(argv)
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DependencyError(
            "MISSING_DEPENDENCY",
            f"Required tool {cmd[0]!r} not found.",
        ) from exc
    except OSError as exc:
        raise PackagingError(error_code, f"Failed executing {' '.join(cmd)}: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PackagingError(
            error_code,
            f"Command failed (exit {proc.returncode}): {' '.join(cmd)}: {detail}",
            details={"returncode": proc.returncode, "stderr": proc.stderr, "stdout": proc.stdout},
        )
    return proc


def build_repo_only_pacman_conf(pacman_conf_path: Path, repo_name: str) -> str:
    """Build a minimal pacman.conf containing only [options] essentials and real [repo_name]."""
    safe_repo = validate_slug(repo_name)
    conf = Path(pacman_conf_path)
    if not conf.is_file():
        raise PackagingError("PACMAN_CONF_MISSING", f"Pacman config not found: {conf}")

    raw_lines = conf.read_text(encoding="utf-8", errors="replace").splitlines()
    options_lines: list[str] = []
    options_siglevel: str | None = None
    repo_lines: list[str] = []
    repo_has_siglevel = False
    found_repo = False
    current_section: str | None = None

    for raw in raw_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        sec_match = _SECTION_RE.fullmatch(stripped)
        if sec_match:
            current_section = sec_match.group(1).strip()
            if current_section == safe_repo:
                found_repo = True
            continue
        if current_section == "options":
            if "=" in stripped:
                key = stripped.split("=", 1)[0].strip().lower()
                if key in {"dbpath", "architecture"}:
                    options_lines.append(stripped)
                elif key == "siglevel":
                    options_siglevel = stripped
        elif current_section == safe_repo:
            repo_lines.append(stripped)
            if "=" in stripped and stripped.split("=", 1)[0].strip().lower() == "siglevel":
                repo_has_siglevel = True

    if not found_repo or not repo_lines:
        raise PackagingError(
            "REPO_SECTION_MISSING",
            f"Repository section [{safe_repo}] not found in {conf}.",
        )

    if not repo_has_siglevel and options_siglevel is not None:
        options_lines.append(options_siglevel)

    lines = ["[options]", *options_lines, "", f"[{safe_repo}]", *repo_lines, ""]
    return "\n".join(lines)


def run_makepkg(
    build_dir: Path,
    *,
    makepkg_bin: str = "makepkg",
    pkgext: str = ".pkg.tar.zst",
) -> Path:
    """Run makepkg -e -f --nodeps --noconfirm strictly inside build_dir."""
    work = Path(build_dir)
    env = dict(os.environ)
    env.pop("BUILDDIR", None)
    env["PKGDEST"] = str(work)
    env["SRCDEST"] = str(work)
    env["PKGEXT"] = pkgext

    _run_tool(
        [makepkg_bin, "-e", "-f", "--nodeps", "--noconfirm"],
        error_code="MAKEPKG_FAILED",
        cwd=work,
        env=env,
        use_sudo=False,
    )

    built = sorted(work.glob(f"*{pkgext}"))
    if not built:
        raise PackagingError(
            "MAKEPKG_NO_OUTPUT",
            f"makepkg succeeded but produced no {pkgext} file in {work}.",
        )
    return built[-1]


def run_repo_add(
    repo_db: Path,
    pkg_file: Path,
    *,
    repo_add_bin: str = "repo-add",
    use_sudo: bool = False,
) -> None:
    """Register pkg_file in repo_db using repo-add -R."""
    _run_tool(
        [repo_add_bin, "-R", str(repo_db), str(pkg_file)],
        error_code="REPO_ADD_FAILED",
        use_sudo=use_sudo,
    )


def run_repo_remove(
    repo_db: Path,
    pkg_name: str,
    *,
    repo_remove_bin: str = "repo-remove",
    use_sudo: bool = False,
) -> None:
    """Remove pkg_name from repo_db using repo-remove."""
    _run_tool(
        [repo_remove_bin, str(repo_db), pkg_name],
        error_code="REPO_REMOVE_FAILED",
        use_sudo=use_sudo,
    )


def run_pacman_upgrade(
    pkg_file: Path,
    *,
    pacman_bin: str = "pacman",
    use_sudo: bool = True,
) -> None:
    """Install or upgrade a staged local package archive with pacman -U --noconfirm."""
    _run_tool(
        [pacman_bin, "-U", "--noconfirm", str(pkg_file)],
        error_code="PACMAN_FAILED",
        use_sudo=use_sudo,
    )


def run_pacman_remove(
    pkg_name: str,
    *,
    pacman_bin: str = "pacman",
    use_sudo: bool = True,
) -> None:
    """Remove an installed package with pacman -Rns --noconfirm."""
    _run_tool(
        [pacman_bin, "-Rns", "--noconfirm", pkg_name],
        error_code="PACMAN_REMOVE_FAILED",
        use_sudo=use_sudo,
    )


def sync_local_repo_db(
    pacman_conf_path: Path,
    repo_name: str,
    *,
    pacman_bin: str = "pacman",
    use_sudo: bool = True,
) -> None:
    """Refresh only [repo_name]'s sync DB using a temporary repo-only pacman.conf."""
    rendered = build_repo_only_pacman_conf(pacman_conf_path, repo_name)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f"pkgapps-{repo_name}-",
            suffix=".conf",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        _run_tool(
            [pacman_bin, "--config", tmp_path, "-Sy", "--noconfirm"],
            error_code="REPO_SYNC_FAILED",
            use_sudo=use_sudo,
        )
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def query_installed_version(pkg_name: str, *, pacman_bin: str = "pacman") -> str | None:
    """Return installed pkgver-pkgrel from pacman -Q, or None if not installed."""
    try:
        proc = subprocess.run(
            [pacman_bin, "-Q", pkg_name],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    parts = proc.stdout.strip().split()
    return parts[1] if len(parts) >= 2 else None


def refresh_desktop_caches(*, sys_root: Path = Path("/"), use_sudo: bool = True) -> None:
    """Refresh desktop database and hicolor icon cache; warn instead of failing on tool errors."""
    apps_dir = Path(sys_root) / "usr" / "share" / "applications"
    hicolor_dir = Path(sys_root) / "usr" / "share" / "icons" / "hicolor"

    desktop_db_bin = shutil.which("update-desktop-database")
    if apps_dir.is_dir() and desktop_db_bin is not None:
        try:
            _run_tool(
                [desktop_db_bin, "-q", str(apps_dir)],
                error_code="CACHE_REFRESH_FAILED",
                use_sudo=use_sudo,
            )
        except (DependencyError, PackagingError) as exc:
            _logger.warning("Failed refreshing desktop database via update-desktop-database: %s", exc)

    icon_cache_bin = shutil.which("gtk-update-icon-cache")
    if hicolor_dir.is_dir() and icon_cache_bin is not None:
        try:
            _run_tool(
                [icon_cache_bin, "-q", "-t", "-f", str(hicolor_dir)],
                error_code="CACHE_REFRESH_FAILED",
                use_sudo=use_sudo,
            )
        except (DependencyError, PackagingError) as exc:
            _logger.warning("Failed refreshing hicolor icon cache via gtk-update-icon-cache: %s", exc)
