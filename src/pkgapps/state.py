"""Atomic, locked JSON state storage and legacy sources.conf migration."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from pkgapps.errors import StateLockError, ValidationError
from pkgapps.models import AppConfig, AppState
from pkgapps.validation import ensure_within_root, validate_slug

SCHEMA_VERSION = 1
_ALLOWED_ICON_EXTS = (".svg", ".png")
_HICOLOR_SIZES = ("scalable", "256x256", "512x512")
_logger = logging.getLogger("pkgapps")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_pacman_ver_lookup(slug: str) -> str:
    try:
        proc = subprocess.run(
            ["pacman", "-Q", f"{slug}-bin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "0.0.0"
    if proc.returncode != 0:
        return "0.0.0"
    parts = proc.stdout.strip().split()
    if len(parts) < 2:
        return "0.0.0"
    ver = parts[1].rsplit("-", 1)[0].strip()
    return ver or "0.0.0"


class StateStore:
    """Thread/process-safe JSON state store guarded by fcntl.flock."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._lock_path = config.config_dir / "state.lock"

    @contextmanager
    def _lock(self, lock_type: int) -> Iterator[None]:
        try:
            self.config.config_dir.mkdir(parents=True, exist_ok=True)
            lock_file = self._lock_path.open("a+", encoding="utf-8")
        except OSError as exc:
            raise StateLockError(
                "LOCK_OPEN_FAILED",
                f"Unable to open state lock file {self._lock_path}: {exc}",
            ) from exc
        acquired = False
        try:
            try:
                fcntl.flock(lock_file.fileno(), lock_type)
                acquired = True
            except OSError as exc:
                raise StateLockError(
                    "LOCK_FAILED",
                    f"Unable to acquire lock on {self._lock_path}: {exc}",
                ) from exc
            yield
        finally:
            try:
                if acquired:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                lock_file.close()

    def _load_unlocked(self) -> dict[str, AppState]:
        if not self.config.state_file.exists():
            return {}
        try:
            raw_text = self.config.state_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise StateLockError(
                "STATE_READ_FAILED",
                f"Unable to read state file {self.config.state_file}: {exc}",
            ) from exc
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise StateLockError(
                "CORRUPT_STATE",
                f"Invalid JSON in state file {self.config.state_file}: {exc}",
            ) from exc
        if not isinstance(payload, dict):
            raise StateLockError(
                "INVALID_STATE",
                f"State file {self.config.state_file} must contain a JSON object.",
            )
        version = payload.get("schema_version")
        if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
            raise StateLockError(
                "UNSUPPORTED_SCHEMA",
                f"Unsupported state schema_version {version!r}; expected {SCHEMA_VERSION}.",
            )
        raw_apps = payload.get("apps")
        if not isinstance(raw_apps, dict):
            raise StateLockError(
                "INVALID_STATE",
                f"State file {self.config.state_file} must contain an 'apps' object.",
            )
        apps: dict[str, AppState] = {}
        for key, raw_entry in raw_apps.items():
            try:
                validate_slug(key)
                app = AppState.from_dict(raw_entry)
                validate_slug(app.slug)
                if app.slug != key:
                    raise ValidationError(
                        "INVALID_STATE",
                        f"State key {key!r} does not match entry slug {app.slug!r}.",
                    )
            except ValidationError as exc:
                raise StateLockError(
                    "INVALID_STATE",
                    f"Invalid state entry for {key!r}: {exc.message}",
                ) from exc
            apps[key] = app
        return apps

    def _write_unlocked(self, apps: dict[str, AppState]) -> None:
        self.config.config_dir.mkdir(parents=True, exist_ok=True)
        self.config.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "apps": {slug: app.to_dict() for slug, app in sorted(apps.items())},
        }
        serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.config.config_dir,
                prefix=".state.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, self.config.state_file)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass

    def load(self) -> dict[str, AppState]:
        """Load all application states under a shared lock."""
        if not self.config.config_dir.exists() and not self.config.state_file.exists():
            return {}
        with self._lock(fcntl.LOCK_SH):
            return self._load_unlocked()

    def get(self, slug: str) -> AppState | None:
        """Return state for a validated slug, or None if not tracked."""
        validate_slug(slug)
        return self.load().get(slug)

    def upsert(self, app: AppState) -> None:
        """Insert or update an application state atomically under an exclusive lock."""
        validate_slug(app.slug)
        with self._lock(fcntl.LOCK_EX):
            apps = self._load_unlocked()
            apps[app.slug] = app
            self._write_unlocked(apps)

    def delete(self, slug: str) -> bool:
        """Delete an application state if present; return whether it was removed."""
        validate_slug(slug)
        with self._lock(fcntl.LOCK_EX):
            apps = self._load_unlocked()
            if slug not in apps:
                return False
            del apps[slug]
            self._write_unlocked(apps)
            return True

    def pin_icon(self, slug: str, src_icon: Path) -> Path:
        """Atomically copy an .svg or .png icon into icons_dir and remove stale sibling."""
        validate_slug(slug)
        src = Path(src_icon)
        if not src.is_file():
            raise ValidationError("INVALID_ICON", f"Icon source does not exist or is not a file: {src}")
        ext = src.suffix.lower()
        if ext not in _ALLOWED_ICON_EXTS:
            raise ValidationError(
                "INVALID_ICON_EXT",
                f"Unsupported icon extension {ext!r} for {src}; expected .svg or .png.",
            )
        self.config.icons_dir.mkdir(parents=True, exist_ok=True)
        dest = self.config.icons_dir / f"{slug}{ext}"
        ensure_within_root(dest, self.config.icons_dir, min_depth=1)

        tmp_path: str | None = None
        try:
            with src.open("rb") as src_file, tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.config.icons_dir,
                prefix=f".{slug}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                shutil.copyfileobj(src_file, tmp_file)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, dest)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass

        for other_ext in _ALLOWED_ICON_EXTS:
            if other_ext == ext:
                continue
            stale = self.config.icons_dir / f"{slug}{other_ext}"
            if stale.exists() or stale.is_symlink():
                safe_stale = ensure_within_root(stale, self.config.icons_dir, min_depth=1)
                if safe_stale.is_file() or safe_stale.is_symlink():
                    safe_stale.unlink()

        return dest

    def _default_bin_link_lookup(self, slug: str) -> str:
        link_path = self.config.sys_root / "usr" / "bin" / slug
        try:
            target = os.readlink(link_path)
        except OSError:
            return slug
        prefix = f"{str(self.config.app_base_dir).rstrip('/')}/{slug}/"
        if target.startswith(prefix):
            rel = target[len(prefix) :].lstrip("/")
            return rel or slug
        return slug

    def _default_system_icon_lookup(self, slug: str) -> Path | None:
        candidates = [
            self.config.sys_root / "usr" / "share" / "pixmaps" / f"{slug}.svg",
            self.config.sys_root / "usr" / "share" / "pixmaps" / f"{slug}.png",
        ]
        for size in _HICOLOR_SIZES:
            for ext in _ALLOWED_ICON_EXTS:
                candidates.append(
                    self.config.sys_root / "usr" / "share" / "icons" / "hicolor" / size / "apps" / f"{slug}{ext}"
                )
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None

    def migrate_if_needed(
        self,
        *,
        pacman_ver_lookup: Callable[[str], str | None] | None = None,
        bin_link_lookup: Callable[[str], str | None] | None = None,
        system_icon_lookup: Callable[[str], Path | None] | None = None,
    ) -> bool:
        """Migrate legacy sources.conf to state.json once, backing it up to sources.conf.bak."""
        if self.config.state_file.exists():
            return False
        legacy_path = self.config.config_dir / "sources.conf"
        if not legacy_path.is_file():
            return False

        ver_lookup = _default_pacman_ver_lookup if pacman_ver_lookup is None else pacman_ver_lookup
        link_lookup = self._default_bin_link_lookup if bin_link_lookup is None else bin_link_lookup
        icon_lookup = self._default_system_icon_lookup if system_icon_lookup is None else system_icon_lookup

        with self._lock(fcntl.LOCK_EX):
            if self.config.state_file.exists() or not legacy_path.is_file():
                return False

            backup_path = self.config.config_dir / "sources.conf.bak"
            if not backup_path.exists():
                shutil.copy2(legacy_path, backup_path)

            now = _utc_now_iso()
            apps: dict[str, AppState] = {}
            lines = legacy_path.read_text(encoding="utf-8", errors="replace").splitlines()
            for lineno, raw_line in enumerate(lines, start=1):
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("|")
                if len(parts) < 2:
                    _logger.warning("Skipping malformed sources.conf line %d: %r", lineno, raw_line)
                    continue
                slug_raw = parts[0].strip()
                page_url = parts[1].strip()
                if not slug_raw or not page_url:
                    _logger.warning("Skipping malformed sources.conf line %d: %r", lineno, raw_line)
                    continue
                try:
                    slug = validate_slug(slug_raw)
                except ValidationError as exc:
                    _logger.warning(
                        "Skipping sources.conf line %d with invalid slug %r: %s",
                        lineno,
                        slug_raw,
                        exc.message,
                    )
                    continue

                orig_slug = (parts[2].strip() if len(parts) > 2 else "") or slug
                pretty = (parts[3].strip() if len(parts) > 3 else "") or slug
                custom_icon = parts[4].strip() if len(parts) > 4 else ""
                pkg_format = (parts[5].strip() if len(parts) > 5 else "") or "unknown"

                icon_path: str | None = None
                icon_source: str | None = None
                icon_pinned = False

                if custom_icon:
                    custom_path = Path(custom_icon)
                    if custom_path.is_file() and custom_path.suffix.lower() in _ALLOWED_ICON_EXTS:
                        pinned = self.pin_icon(slug, custom_path)
                        icon_path = str(pinned)
                        icon_source = f"migrated:{custom_icon}"
                        icon_pinned = True
                    else:
                        _logger.warning(
                            "Custom icon %r for %r missing or unsupported; checking system icons.",
                            custom_icon,
                            slug,
                        )

                if not icon_pinned:
                    sys_icon = icon_lookup(slug)
                    if sys_icon is not None:
                        sys_path = Path(sys_icon)
                        if sys_path.is_file() and sys_path.suffix.lower() in _ALLOWED_ICON_EXTS:
                            pinned = self.pin_icon(slug, sys_path)
                            icon_path = str(pinned)
                            icon_source = f"system:{sys_path}"
                            icon_pinned = True
                        else:
                            _logger.warning(
                                "System icon %r for %r missing or unsupported; skipping icon pin.",
                                sys_icon,
                                slug,
                            )

                pkgver = (ver_lookup(slug) or "").strip() or "0.0.0"
                rel_bin = (link_lookup(slug) or "").strip() or slug

                apps[slug] = AppState(
                    slug=slug,
                    orig_slug=orig_slug,
                    pretty_name=pretty,
                    source_url=page_url,
                    resolved_url=page_url,
                    pkg_format=pkg_format,
                    arch="x86_64",
                    pkgver=pkgver,
                    pkgrel="1",
                    rel_bin=rel_bin,
                    icon_path=icon_path,
                    icon_source=icon_source,
                    icon_pinned=icon_pinned,
                    allow_http=page_url.lower().startswith("http://"),
                    installed_at=now,
                    updated_at=now,
                )

            self._write_unlocked(apps)
            return True
