"""Hardened, ecosystem-aware Factory Reset footprint engine (ADR-008)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pkgapps.asar import read_asar_json
from pkgapps.desktop import parse_desktop_file
from pkgapps.errors import ExtractionError, ValidationError
from pkgapps.keyring import (
    KeyringItem,
    KeyringListResult,
    KeyringPurgeResult,
    list_keyring_items,
    purge_keyring_items,
)
from pkgapps.models import AppConfig, AppState, FootprintItem
from pkgapps.procs import get_proc_root
from pkgapps.validation import ensure_within_root, validate_slug

_logger = logging.getLogger("pkgapps")

_STOP_WORDS = frozenset(
    {
        "app",
        "apps",
        "bin",
        "client",
        "desktop",
        "editor",
        "gui",
        "ide",
        "linux",
        "main",
        "new",
        "official",
        "pkg",
        "precompiled",
        "pro",
        "release",
        "run",
        "software",
        "stable",
        "studio",
        "tool",
        "tools",
        "web",
    }
)

_BENIGN_SUFFIXES = (
    "cache",
    "config",
    "data",
    "state",
    "logs",
    "log",
    "crash",
    "crashes",
    "backup",
    "backups",
    "userdata",
    "profile",
    "profiles",
    "session",
    "sessions",
    "storage",
    "runtime",
    "tmp",
    "temp",
)

# Never auto-match generic vendor infrastructure directories inside dotdirs like ~/.gemini/.
_EXCLUDED_VENDOR_INFRA_NAMES = frozenset(
    {
        "config",
        "bin",
        "plugins",
        "skills",
        "logs",
        "cache",
        "state",
        "data",
        "sidecars",
        "extensions",
        "auth",
        "credentials",
        "sessions",
        "tmp",
        "temp",
        "lib",
        "share",
        "var",
        "etc",
    }
)

_SYSTEM_DOTDIRS = frozenset({".config", ".cache", ".local", ".pki", ".ssh", ".gnupg", ".agents"})
_IGNORED_EXT_DOTDIRS = _SYSTEM_DOTDIRS | {".git", ".github", ".vscode"}
_VARIANT_STEM_RE = re.compile(
    r"^([a-z0-9][a-z0-9_-]{2,}?)-(ide|app|desktop|client|insiders|nightly|canary|ptb|beta|dev|ce|ee|oss|bin)$"
)
_WORD_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_VENDOR_DOTDIR_RE = re.compile(r"(?:^|/|\\|\*\*/)(\.[a-z][a-z0-9_-]{2,24})/")
_DESKTOP_EXEC_BIN_RE = re.compile(r'^"?(?:/usr/(?:local/)?bin/)?([A-Za-z0-9._-]+)')


@dataclass(frozen=True)
class FootprintDiscoveryResult:
    """Result of Factory Reset discovery split into exclusive and protected shared items."""

    exclusive: tuple[FootprintItem, ...]
    shared: tuple[FootprintItem, ...]
    keyring_warning: str | None = None


@dataclass(frozen=True)
class FactoryResetReport:
    """Execution summary of a selective Factory Reset deletion."""

    deleted_paths: tuple[str, ...]
    purged_keyring: tuple[str, ...]
    failed: tuple[tuple[str, str], ...]
    keyring_warning: str | None = None


@dataclass(frozen=True)
class _AppProfile:
    slug: str
    slug_low: str
    pretty: str
    install_dir: str
    specific_tokens: frozenset[str]
    specific_exact: frozenset[str]
    ecosystem_tokens: frozenset[str]
    vendor_dirs: frozenset[str]
    proc_paths: frozenset[str]


def validate_app_install_dir(slug: str, app_base_dir: Path) -> Path:
    """Validate slug and ensure <app_base_dir>/<slug> stays strictly within app_base_dir."""
    safe_slug = validate_slug(slug)
    return ensure_within_root(Path(app_base_dir) / safe_slug, Path(app_base_dir), min_depth=1)


def _protected_sets(home: Path, repo_name: str) -> tuple[frozenset[str], tuple[str, ...]]:
    exact = frozenset(
        {
            ".config",
            ".cache",
            ".local",
            ".local/share",
            ".local/state",
            ".bashrc",
            ".zshrc",
            ".profile",
            ".bash_profile",
        }
    )
    subtrees = (
        ".ssh",
        ".gnupg",
        ".pki",
        ".mozilla",
        ".agents",
        f".config/{repo_name}",
        ".local/state/pkgapps",
        ".config/omarchy",
        ".config/hypr",
    )
    del home
    return exact, subtrees


def _is_protected_path(candidate: Path, home: Path, repo_name: str) -> bool:
    """Return True if candidate escapes realpath(home) or hits a protected root/subtree."""
    resolved_home = Path(os.path.realpath(home))
    resolved_cand = Path(os.path.realpath(candidate))
    try:
        rel = resolved_cand.relative_to(resolved_home)
    except ValueError:
        return True
    if not rel.parts:
        return True

    rel_posix = rel.as_posix()
    exact, subtrees = _protected_sets(resolved_home, repo_name)
    if rel_posix in exact:
        return True
    for subtree in subtrees:
        if rel_posix == subtree or rel_posix.startswith(f"{subtree}/"):
            return True
    return False


def _is_safe_candidate_entry(candidate: Path, home: Path, repo_name: str) -> bool:
    """Verify candidate stays inside home even after resolving symlinks (rejects escaping links)."""
    if not candidate.exists() and not candidate.is_symlink():
        return False
    if candidate.is_symlink() and not candidate.exists():
        return False
    return not _is_protected_path(candidate, home, repo_name)


def _add_token_variants(
    raw: str,
    out_tokens: set[str],
    out_exact: set[str],
    primary_slug_low: str = "",
) -> None:
    text = raw.strip()
    if not text:
        return
    out_exact.add(text)
    no_dot = text.lstrip(".")
    if no_dot:
        out_exact.add(no_dot)
        out_exact.add(no_dot.replace("-", " ").title())
    base = no_dot.lower()
    variants = {
        base,
        base.replace(" ", ""),
        base.replace(" ", "-"),
        base.replace(" ", "_"),
    }
    if "-" in base:
        variants.update({base.replace("-", " "), base.replace("-", "_"), base.replace("-", "")})
    for item in variants:
        cleaned = item.strip()
        if len(cleaned) >= 3 and (cleaned == primary_slug_low or cleaned not in _STOP_WORDS):
            out_tokens.add(cleaned)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_asar_json_safe(asar_path: Path, internal_path: str) -> dict[str, Any] | None:
    if not asar_path.is_file():
        return None
    try:
        return read_asar_json(asar_path, internal_path)
    except (ExtractionError, OSError, ValueError):
        return None


def _matches_token_safely(name_low: str, token_set: frozenset[str], other_specific: frozenset[str]) -> bool:
    if name_low in token_set:
        return True
    for tok in token_set:
        for sep in ("-", "_", " "):
            prefix = f"{tok}{sep}"
            if name_low.startswith(prefix):
                if name_low in other_specific:
                    continue
                suffix = name_low[len(prefix) :]
                if suffix.startswith(_BENIGN_SUFFIXES) or suffix.isdigit():
                    return True
    return False


def _extract_proc_fd_paths(install_dir: str, slug: str, home: Path, proc_root: Path) -> set[str]:
    paths: set[str] = set()
    if not proc_root.is_dir():
        return paths
    resolved_home = os.path.realpath(home)
    home_prefix = f"{resolved_home}/"
    for entry in proc_root.iterdir():
        if not entry.name.isascii() or not entry.name.isdigit():
            continue
        try:
            exe_target = os.readlink(entry / "exe")
        except OSError:
            continue
        if exe_target.endswith(" (deleted)"):
            exe_target = exe_target[: -len(" (deleted)")]
        matches_app = (
            bool(install_dir)
            and (exe_target == install_dir or exe_target.startswith(f"{install_dir}/"))
        ) or (bool(slug) and os.path.basename(exe_target) == slug)
        if not matches_app:
            continue
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith(home_prefix):
                paths.add(target)
    return paths


def _extract_app_profile(
    slug: str,
    pretty: str,
    orig: str,
    install_dir: str,
    *,
    home: Path,
    sys_root: Path,
    proc_root: Path,
    extra_desktop_paths: Iterable[Path] = (),
) -> _AppProfile:
    slug_low = slug.lower()
    specific_tokens: set[str] = set()
    specific_exact: set[str] = set()
    ecosystem_tokens: set[str] = set()
    vendor_dirs: set[str] = set()

    for raw in (slug, orig, pretty):
        _add_token_variants(raw, specific_tokens, specific_exact, slug_low)

    for base_name in (slug_low, orig.lower()):
        match = _VARIANT_STEM_RE.match(base_name)
        if match:
            stem = match.group(1)
            if len(stem) >= 4 and stem not in _STOP_WORDS:
                ecosystem_tokens.add(stem)

    desktop_candidates: list[Path] = [
        sys_root / "usr" / "share" / "applications" / f"{slug}.desktop",
        home / ".local" / "share" / "applications" / f"{slug}.desktop",
        *extra_desktop_paths,
    ]
    idir = Path(install_dir) if install_dir else None
    if idir is not None and idir.is_dir():
        desktop_candidates.extend(sorted(idir.glob("*.desktop")))
        desktop_candidates.extend(sorted(idir.glob("*/*.desktop")))

    seen_desktops: set[Path] = set()
    for df in desktop_candidates:
        if df in seen_desktops or not df.is_file():
            continue
        seen_desktops.add(df)
        try:
            meta = parse_desktop_file(df)
        except OSError:
            continue
        if meta.name:
            _add_token_variants(meta.name, specific_tokens, specific_exact, slug_low)
        if meta.startup_wm_class:
            _add_token_variants(meta.startup_wm_class, specific_tokens, specific_exact, slug_low)

    if idir is not None and idir.is_dir():
        json_objs: list[dict[str, Any]] = []
        for rel_json in (
            "product.json",
            "package.json",
            "resources/app/product.json",
            "resources/app/package.json",
        ):
            data = _read_json_safe(idir / rel_json)
            if data is not None:
                json_objs.append(data)

        asar_path = idir / "resources" / "app.asar"
        for asar_json in ("package.json", "product.json"):
            data = _read_asar_json_safe(asar_path, asar_json)
            if data is not None:
                json_objs.append(data)

        for data in json_objs:
            for key in (
                "dataFolderName",
                "serverDataFolderName",
                "name",
                "productName",
                "applicationName",
                "nameShort",
                "nameLong",
            ):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    _add_token_variants(val, specific_tokens, specific_exact, slug_low)

        update_yml = idir / "resources" / "app-update.yml"
        if update_yml.is_file():
            try:
                for line in update_yml.read_text(encoding="utf-8", errors="replace").splitlines():
                    if "updaterCacheDirName:" in line:
                        _add_token_variants(line.split(":", 1)[1], specific_tokens, specific_exact, slug_low)
            except OSError:
                pass

        ext_manifests = [
            *sorted(idir.glob("resources/app/extensions/*/package.json")),
            *sorted(idir.glob("resources/app.asar.unpacked/*/package.json")),
        ]
        for emp in ext_manifests:
            ext_folder = emp.parent.name.lower()
            if ext_folder.startswith(("ms-vscode.", "vscode-", "theme-", "html-", "css-", "json-", "markdown-", "git-")):
                continue
            try:
                raw_ext = emp.read_text(encoding="utf-8", errors="replace")[:200_000]
            except OSError:
                continue
            for vdir in _VENDOR_DOTDIR_RE.findall(raw_ext):
                if vdir not in _IGNORED_EXT_DOTDIRS:
                    vendor_dirs.add(vdir)
            try:
                edata = json.loads(raw_ext)
            except json.JSONDecodeError:
                continue
            if not isinstance(edata, dict):
                continue
            cfg_obj = edata.get("configuration")
            if isinstance(cfg_obj, dict):
                title = str(cfg_obj.get("title") or "").strip().lower()
                if len(title) >= 4 and title not in _STOP_WORDS and (title in slug_low or slug_low.startswith(title)):
                    ecosystem_tokens.add(title)
            disp = str(edata.get("displayName") or "").strip().lower()
            for part in disp.split():
                if len(part) >= 4 and part not in _STOP_WORDS and (part in slug_low or slug_low.startswith(part)):
                    ecosystem_tokens.add(part)

    if len(slug_low) >= 4 and slug_low not in _STOP_WORDS and "-" not in slug_low:
        ecosystem_tokens.add(slug_low)

    proc_paths = _extract_proc_fd_paths(install_dir, slug, home, proc_root)
    return _AppProfile(
        slug=slug,
        slug_low=slug_low,
        pretty=pretty,
        install_dir=install_dir,
        specific_tokens=frozenset(specific_tokens),
        specific_exact=frozenset(specific_exact),
        ecosystem_tokens=frozenset(ecosystem_tokens),
        vendor_dirs=frozenset(vendor_dirs),
        proc_paths=frozenset(proc_paths),
    )


def _default_pacman_qq() -> list[str]:
    try:
        proc = subprocess.run(
            ["pacman", "-Qq"],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _logger.warning("Failed running pacman -Qq for sibling detection: %s", exc)
        return []
    if proc.returncode != 0:
        _logger.warning("pacman -Qq exited %d during sibling detection: %s", proc.returncode, proc.stderr.strip())
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _profile_intersects_tokens(profile: _AppProfile, target_tokens: frozenset[str]) -> bool:
    return bool((profile.specific_tokens | profile.ecosystem_tokens) & target_tokens)


def discover_system_siblings(
    batch_apps: Sequence[AppState],
    remaining_apps: Sequence[AppState],
    *,
    config: AppConfig,
    home: Path | None = None,
    proc_root: Path | None = None,
    pacman_qq_fn: Callable[[], Iterable[str]] | None = None,
) -> tuple[AppState, ...]:
    """Discover non-batch system sibling apps from pacman -Qq and system/user .desktop files."""
    resolved_home = Path(home) if home is not None else Path.home()
    resolved_proc = get_proc_root(proc_root)
    batch_slugs = {app.slug.lower() for app in batch_apps}
    batch_pkgnames = {f"{slug}-bin" for slug in batch_slugs} | batch_slugs
    remaining_slugs = {app.slug.lower() for app in remaining_apps}

    batch_tokens: set[str] = set()
    for app in batch_apps:
        prof = _extract_app_profile(
            app.slug,
            app.pretty_name,
            app.orig_slug,
            str(config.app_base_dir / app.slug),
            home=resolved_home,
            sys_root=config.sys_root,
            proc_root=resolved_proc,
        )
        batch_tokens.update(prof.specific_tokens | prof.ecosystem_tokens)
    target_tokens = frozenset(batch_tokens)
    if not target_tokens:
        return ()

    siblings: dict[str, AppState] = {}

    def _maybe_add(slug: str, pretty: str, desktop_path: Path | None = None) -> None:
        s_low = slug.lower()
        if not s_low or s_low in batch_slugs or s_low in batch_pkgnames or s_low in remaining_slugs:
            return
        if s_low in siblings:
            return
        extras = (desktop_path,) if desktop_path is not None else ()
        prof = _extract_app_profile(
            s_low,
            pretty or s_low,
            s_low,
            str(config.app_base_dir / s_low),
            home=resolved_home,
            sys_root=config.sys_root,
            proc_root=resolved_proc,
            extra_desktop_paths=extras,
        )
        if _profile_intersects_tokens(prof, target_tokens):
            siblings[s_low] = AppState(
                slug=s_low,
                orig_slug=s_low,
                pretty_name=pretty or s_low,
                source_url="system://local",
                resolved_url="system://local",
                pkg_format="system",
                arch="x86_64",
                pkgver="0",
                pkgrel="1",
                rel_bin=s_low,
            )

    qq_lookup = _default_pacman_qq if pacman_qq_fn is None else pacman_qq_fn
    for pkg in qq_lookup():
        pkg_low = pkg.strip().lower()
        if not pkg_low or pkg_low in batch_pkgnames:
            continue
        base_slug = pkg_low[:-4] if pkg_low.endswith("-bin") and len(pkg_low) > 4 else pkg_low
        if base_slug in batch_slugs or base_slug in remaining_slugs:
            continue
        if any(tok == base_slug or tok == pkg_low for tok in target_tokens):
            _maybe_add(base_slug, base_slug.replace("-", " ").title())

    for apps_dir in (
        config.sys_root / "usr" / "share" / "applications",
        resolved_home / ".local" / "share" / "applications",
    ):
        if not apps_dir.is_dir():
            continue
        for desktop_file in sorted(apps_dir.glob("*.desktop")):
            if not desktop_file.is_file():
                continue
            try:
                meta = parse_desktop_file(desktop_file)
            except OSError:
                continue
            stem = desktop_file.stem.strip()
            exec_slug = ""
            if meta.exec_hint:
                match = _DESKTOP_EXEC_BIN_RE.match(meta.exec_hint.strip())
                if match:
                    exec_slug = match.group(1)
            candidate_slug = stem or exec_slug
            if candidate_slug.lower() in batch_slugs:
                continue
            _maybe_add(candidate_slug, meta.name or candidate_slug, desktop_file)

    return tuple(siblings[k] for k in sorted(siblings))


def _entry_size_bytes(path: Path) -> int | None:
    try:
        if path.is_file() or path.is_symlink():
            return path.lstat().st_size
        total = 0
        for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
            base = Path(dirpath)
            for fname in filenames:
                fp = base / fname
                try:
                    total += fp.lstat().st_size
                except OSError:
                    continue
        return total
    except OSError:
        return None


def _compute_profile_footprint(
    prof: _AppProfile,
    all_profiles: Sequence[_AppProfile],
    *,
    home: Path,
    repo_name: str,
    kr_items: Sequence[KeyringItem],
) -> tuple[set[str], dict[str, str]]:
    other_specific: set[str] = set()
    other_specific_exact: set[str] = set()
    for other in all_profiles:
        if other.slug_low != prof.slug_low:
            other_specific.update(other.specific_tokens)
            other_specific_exact.update(other.specific_exact)
    other_spec_frozen = frozenset(other_specific)

    spec_toks = prof.specific_tokens
    eco_toks = prof.ecosystem_tokens
    all_toks = spec_toks | eco_toks

    paths: set[str] = set()
    active_vendors = set(prof.vendor_dirs)
    resolved_home = Path(os.path.realpath(home))

    def _record_if_safe(candidate: Path) -> None:
        if _is_safe_candidate_entry(candidate, home, repo_name):
            paths.add(os.path.normpath(str(candidate)))

    # 1. Open file descriptors from /proc
    for proc_path in prof.proc_paths:
        try:
            rel = Path(proc_path).relative_to(resolved_home)
        except ValueError:
            continue
        parts = rel.parts
        cand: Path | None = None
        if parts[0] in {".config", ".cache"} and len(parts) >= 2:
            cand = home / parts[0] / parts[1]
        elif parts[0] == ".local" and len(parts) >= 3 and parts[1] in {"share", "state"}:
            cand = home / ".local" / parts[1] / parts[2]
        elif parts[0].startswith(".") and len(parts) >= 2 and parts[0] not in _SYSTEM_DOTDIRS:
            active_vendors.add(parts[0])
            cand = home / parts[0] / parts[1]
        elif parts[0].startswith(".") and parts[0] not in _SYSTEM_DOTDIRS:
            cand = home / parts[0]
        if cand is not None and _is_safe_candidate_entry(cand, home, repo_name):
            b_low = cand.name.lstrip(".").lower()
            if b_low not in other_spec_frozen or b_low in spec_toks:
                paths.add(os.path.normpath(str(cand)))

    # 2. XDG standard roots (.config, .cache, .local/share, .local/state)
    for xdg in (
        home / ".config",
        home / ".cache",
        home / ".local" / "share",
        home / ".local" / "state",
    ):
        if not xdg.is_dir():
            continue
        is_config_root = xdg.name == ".config"
        try:
            entries = sorted(xdg.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not _is_safe_candidate_entry(entry, home, repo_name):
                continue
            el = entry.name.lower()
            if _matches_token_safely(el, spec_toks, other_spec_frozen):
                _record_if_safe(entry)
                continue
            if _matches_token_safely(el, eco_toks, other_spec_frozen):
                if is_config_root and entry.name != el and entry.name in other_specific_exact and entry.name not in prof.specific_exact:
                    continue
                _record_if_safe(entry)
                continue
            if entry.is_dir() and not entry.is_symlink():
                try:
                    sub_entries = sorted(entry.iterdir())
                except OSError:
                    continue
                for sub in sub_entries:
                    if not _is_safe_candidate_entry(sub, home, repo_name):
                        continue
                    sl = sub.name.lower()
                    if _matches_token_safely(sl, spec_toks, other_spec_frozen):
                        _record_if_safe(sub)
                    elif _matches_token_safely(sl, eco_toks, other_spec_frozen):
                        if sub.name != sl and sub.name in other_specific_exact and sub.name not in prof.specific_exact:
                            continue
                        _record_if_safe(sub)

    # 3. Top-level dotfiles/dotdirs and vendor namespace discovery
    if home.is_dir():
        try:
            home_entries = sorted(home.iterdir())
        except OSError:
            home_entries = []
        for entry in home_entries:
            if not entry.name.startswith(".") or not _is_safe_candidate_entry(entry, home, repo_name):
                continue
            bname = entry.name[1:]
            blow = bname.lower()
            if _matches_token_safely(blow, spec_toks, other_spec_frozen):
                _record_if_safe(entry)
                continue
            if _matches_token_safely(blow, eco_toks, other_spec_frozen):
                if bname != blow and bname in other_specific_exact and bname not in prof.specific_exact:
                    continue
                _record_if_safe(entry)
                continue
            if entry.is_dir() and not entry.is_symlink() and entry.name not in _SYSTEM_DOTDIRS:
                try:
                    children = list(entry.iterdir())
                except OSError:
                    continue
                for child in children:
                    ch_low = child.name.lower()
                    if ch_low in _EXCLUDED_VENDOR_INFRA_NAMES:
                        continue
                    if _matches_token_safely(ch_low, spec_toks, other_spec_frozen) or _matches_token_safely(
                        ch_low, eco_toks, other_spec_frozen
                    ):
                        active_vendors.add(entry.name)
                        break

    # 4. Vendor namespace matching (explicitly NO VENDOR_INFRA_DIRS and NO content scraping!)
    vendor_services: set[str] = set()
    for vdir in sorted(active_vendors):
        vp = home / vdir
        if not vp.is_dir() or vp.is_symlink() or not _is_safe_candidate_entry(vp, home, repo_name):
            continue
        vendor_services.add(vdir.lstrip(".").lower())
        try:
            siblings = sorted(vp.iterdir())
        except OSError:
            continue
        for sib in siblings:
            if not _is_safe_candidate_entry(sib, home, repo_name):
                continue
            sib_low = sib.name.lower()
            if sib_low in _EXCLUDED_VENDOR_INFRA_NAMES:
                continue
            if sib_low in other_spec_frozen and sib_low not in all_toks:
                continue
            if _matches_token_safely(sib_low, spec_toks, other_spec_frozen) or _matches_token_safely(
                sib_low, eco_toks, other_spec_frozen
            ):
                _record_if_safe(sib)

    # 5. Keyring item matching (strict token/attribute boundaries)
    other_only_spec = other_spec_frozen - all_toks
    matched_kr: dict[str, str] = {}
    for item in kr_items:
        attrs = {k.lower(): str(v).lower() for k, v in item.attributes.items()}
        label_words = set(_WORD_TOKEN_RE.findall(item.label.lower()))
        attr_vals = set(attrs.values())
        attr_words: set[str] = set()
        for val in attr_vals:
            attr_words.update(_WORD_TOKEN_RE.findall(val))

        # Never claim a keyring secret whose attributes or label explicitly name a different variant.
        if (attr_vals & other_only_spec) and not (attr_vals & spec_toks):
            continue
        if (label_words & other_only_spec) and not (label_words & spec_toks) and not (attr_vals & spec_toks):
            continue

        hit = any(tok in attr_vals or tok in label_words or tok in attr_words for tok in spec_toks)
        if not hit:
            for tok in eco_toks:
                if tok in attr_vals or tok in label_words or tok in attr_words:
                    svc = attrs.get("service", "")
                    if not svc or svc in vendor_services or svc in all_toks or tok in attr_vals or tok in label_words:
                        hit = True
                        break
        if hit and item.path:
            matched_kr[item.path] = item.label

    return paths, matched_kr


def discover_footprints(
    batch_apps: Sequence[AppState],
    remaining_apps: Sequence[AppState],
    *,
    config: AppConfig,
    home: Path | None = None,
    proc_root: Path | None = None,
    pacman_qq_fn: Callable[[], Iterable[str]] | None = None,
    keyring_list_fn: Callable[[], KeyringListResult] | None = None,
) -> FootprintDiscoveryResult:
    """Discover exclusive and shared user-data/keyring footprints for batch_apps."""
    resolved_home = Path(home) if home is not None else Path.home()
    resolved_proc = get_proc_root(proc_root)

    system_siblings = discover_system_siblings(
        batch_apps,
        remaining_apps,
        config=config,
        home=resolved_home,
        proc_root=resolved_proc,
        pacman_qq_fn=pacman_qq_fn,
    )
    all_remaining = [*remaining_apps, *system_siblings]

    kr_result = list_keyring_items() if keyring_list_fn is None else keyring_list_fn()
    batch_profs = [
        _extract_app_profile(
            app.slug,
            app.pretty_name,
            app.orig_slug,
            str(config.app_base_dir / app.slug),
            home=resolved_home,
            sys_root=config.sys_root,
            proc_root=resolved_proc,
        )
        for app in batch_apps
    ]
    rem_profs = [
        _extract_app_profile(
            app.slug,
            app.pretty_name,
            app.orig_slug,
            str(config.app_base_dir / app.slug),
            home=resolved_home,
            sys_root=config.sys_root,
            proc_root=resolved_proc,
        )
        for app in all_remaining
    ]
    all_profs = [*batch_profs, *rem_profs]

    batch_paths: set[str] = set()
    batch_kr: dict[str, str] = {}
    for prof in batch_profs:
        p_set, k_map = _compute_profile_footprint(
            prof, all_profs, home=resolved_home, repo_name=config.repo_name, kr_items=kr_result.items
        )
        batch_paths.update(p_set)
        batch_kr.update(k_map)

    rem_path_owners: dict[str, set[str]] = {}
    rem_kr_owners: dict[str, set[str]] = {}
    for prof in rem_profs:
        p_set, k_map = _compute_profile_footprint(
            prof, all_profs, home=resolved_home, repo_name=config.repo_name, kr_items=kr_result.items
        )
        for path_str in p_set:
            rem_path_owners.setdefault(path_str, set()).add(prof.pretty)
        for kr_path in k_map:
            rem_kr_owners.setdefault(kr_path, set()).add(prof.pretty)

    exclusive: list[FootprintItem] = []
    shared: list[FootprintItem] = []

    for path_str in sorted(batch_paths):
        path_obj = Path(path_str)
        if _is_protected_path(path_obj, resolved_home, config.repo_name):
            continue
        size = _entry_size_bytes(path_obj)
        owners = tuple(sorted(rem_path_owners.get(path_str, ())))
        item = FootprintItem(kind="path", target=path_str, label=path_str, size_bytes=size, shared_with=owners)
        if owners:
            shared.append(item)
        else:
            exclusive.append(item)

    for kr_path in sorted(batch_kr):
        owners = tuple(sorted(rem_kr_owners.get(kr_path, ())))
        item = FootprintItem(
            kind="keyring",
            target=kr_path,
            label=batch_kr[kr_path],
            size_bytes=None,
            shared_with=owners,
        )
        if owners:
            shared.append(item)
        else:
            exclusive.append(item)

    return FootprintDiscoveryResult(
        exclusive=tuple(exclusive),
        shared=tuple(shared),
        keyring_warning=kr_result.warning,
    )


def execute_factory_reset(
    selected_items: Sequence[FootprintItem],
    *,
    config: AppConfig,
    home: Path | None = None,
    keyring_purge_fn: Callable[[Iterable[str]], KeyringPurgeResult] | None = None,
) -> FactoryResetReport:
    """Safely delete selected exclusive FootprintItems, refusing any shared or escaping target."""
    resolved_home = Path(home) if home is not None else Path.home()
    for item in selected_items:
        if item.shared_with:
            raise ValidationError(
                "SHARED_FOOTPRINT_PROTECTED",
                f"Refusing to delete shared item {item.target!r} (used by: {', '.join(item.shared_with)}).",
            )

    deleted_paths: list[str] = []
    failed: list[tuple[str, str]] = []
    kr_targets: list[str] = []

    for item in selected_items:
        if item.kind == "keyring":
            kr_targets.append(item.target)
            continue
        if item.kind != "path":
            failed.append((item.target, f"Unsupported footprint kind: {item.kind!r}"))
            continue
        target = Path(item.target)
        try:
            safe_target = ensure_within_root(target, resolved_home, min_depth=1)
        except ValidationError as exc:
            failed.append((item.target, exc.message))
            continue
        if _is_protected_path(safe_target, resolved_home, config.repo_name):
            failed.append((item.target, "Target resolves to a protected path."))
            continue
        if target.is_symlink():
            failed.append((item.target, "Refusing to follow symlink during Factory Reset."))
            continue
        try:
            if safe_target.is_dir():
                shutil.rmtree(safe_target)
            elif safe_target.exists():
                safe_target.unlink()
            deleted_paths.append(item.target)
        except OSError as exc:
            failed.append((item.target, str(exc)))

    purged_kr: tuple[str, ...] = ()
    kr_warning: str | None = None
    if kr_targets:
        purger = purge_keyring_items if keyring_purge_fn is None else keyring_purge_fn
        kr_res = purger(kr_targets)
        purged_kr = kr_res.purged
        failed.extend(kr_res.failed)
        kr_warning = kr_res.warning

    return FactoryResetReport(
        deleted_paths=tuple(deleted_paths),
        purged_keyring=purged_kr,
        failed=tuple(failed),
        keyring_warning=kr_warning,
    )
