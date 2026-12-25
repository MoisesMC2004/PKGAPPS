"""Pure, Prompter-decoupled orchestration workflows for PKGAPPS v2."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, TextIO

from pkgapps.desktop import harvest_desktop_metadata
from pkgapps.detect_binary import evaluate_binary_change, select_primary_binary
from pkgapps.detect_icon import normalize_icon, select_best_icon
from pkgapps.errors import (
    DependencyError,
    DetectionError,
    ExtractionError,
    NetworkError,
    PackagingError,
    PkgappsError,
    StateLockError,
    UserCancelledError,
    ValidationError,
)
from pkgapps.extract import extract_archive
from pkgapps.footprint import (
    FactoryResetReport,
    FootprintDiscoveryResult,
    discover_footprints,
    execute_factory_reset,
    validate_app_install_dir,
)
from pkgapps.models import (
    AppConfig,
    AppState,
    BinaryCandidate,
    FootprintItem,
    IconCandidate,
    ResolvedArtifact,
)
from pkgapps.net import (
    HttpClient,
    HttpResponse,
    detect_arch,
    detect_package_format,
    host_arch,
)
from pkgapps.pacman import (
    refresh_desktop_caches,
    run_pacman_remove,
    run_pacman_upgrade,
    run_repo_add,
    run_repo_remove,
    sync_local_repo_db,
)
from pkgapps.pkgbuild import should_enable_suid_sandbox
from pkgapps.procs import ProcessGuardReport, find_running_processes, terminate_processes
from pkgapps.providers import resolve_artifacts, select_update_artifact
from pkgapps.repo import (
    find_repo_packages,
    install_or_update_package,
    read_repo_db,
    stage_and_build_package,
)
from pkgapps.state import StateStore
from pkgapps.validation import (
    check_required_binaries,
    ensure_within_root,
    slugify,
    validate_slug,
    validate_url,
)
from pkgapps.versioning import (
    compare_versions,
    extract_version_from_text,
    next_monotonic_fallback_version,
    normalize_pkgver,
)

_logger = logging.getLogger("pkgapps")
_REQUIRED_BINARIES = (
    "makepkg",
    "repo-add",
    "repo-remove",
    "pacman",
    "vercmp",
    "unsquashfs",
    "desktop-file-validate",
    "magick",
    "rsvg-convert",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class InstallReviewDecision:
    """User-approved metadata returned by Prompter.review_install."""

    slug: str
    pretty_name: str
    icon_override: str | None = None
    refresh_icon: bool = False


class Prompter(Protocol):
    """UI boundary decoupling workflows from ANSI/TTY rendering."""

    def info(self, msg: str) -> None: ...
    def warn(self, msg: str) -> None: ...
    def error(self, msg: str) -> None: ...
    def prompt_text(self, label: str, default: str = "") -> str | None: ...
    def confirm(self, question: str, *, default: bool = False) -> bool: ...
    def select_one(self, title: str, options: Sequence[str], *, default: int = 0) -> int | None: ...
    def select_many(
        self,
        title: str,
        options: Sequence[str],
        *,
        preselected: set[int] | None = None,
    ) -> list[int] | None: ...
    def show_table(self, title: str, rows: Sequence[tuple[str, str]]) -> None: ...
    def review_install(
        self,
        *,
        slug: str,
        pretty_name: str,
        version: str,
        binary: BinaryCandidate,
        icon: IconCandidate | None,
        pkg_format: str,
    ) -> InstallReviewDecision | None: ...


class NonInteractivePrompter:
    """Prompter implementation for headless/unattended CLI and hook runs."""

    def __init__(self, *, stdout: TextIO | None = None, stderr: TextIO | None = None, auto_yes: bool = False) -> None:
        self._stdout = sys.stdout if stdout is None else stdout
        self._stderr = sys.stderr if stderr is None else stderr
        self._auto_yes = auto_yes

    def info(self, msg: str) -> None:
        self._stdout.write(f"{msg}\n")

    def warn(self, msg: str) -> None:
        self._stderr.write(f"warning: {msg}\n")

    def error(self, msg: str) -> None:
        self._stderr.write(f"error: {msg}\n")

    def prompt_text(self, label: str, default: str = "") -> str | None:
        del label
        return default or None

    def confirm(self, question: str, *, default: bool = False) -> bool:
        del question
        return True if self._auto_yes else default

    def select_one(self, title: str, options: Sequence[str], *, default: int = 0) -> int | None:
        del title
        if not options:
            return None
        return default if 0 <= default < len(options) else 0

    def select_many(
        self,
        title: str,
        options: Sequence[str],
        *,
        preselected: set[int] | None = None,
    ) -> list[int] | None:
        del title
        if preselected is not None:
            return sorted(preselected)
        return list(range(len(options))) if self._auto_yes else []

    def show_table(self, title: str, rows: Sequence[tuple[str, str]]) -> None:
        if title:
            self._stdout.write(f"{title}\n")
        for key, val in rows:
            self._stdout.write(f"  {key}: {val}\n")

    def review_install(
        self,
        *,
        slug: str,
        pretty_name: str,
        version: str,
        binary: BinaryCandidate,
        icon: IconCandidate | None,
        pkg_format: str,
    ) -> InstallReviewDecision | None:
        del version, binary, icon, pkg_format
        return InstallReviewDecision(slug=slug, pretty_name=pretty_name)


@dataclass
class WorkflowDeps:
    """Injectable external dependencies enabling deterministic offline workflow tests."""

    config: AppConfig
    state_store: StateStore
    resolve_fn: Callable[[str, bool], list[ResolvedArtifact]] | None = None
    download_fn: Callable[[str, Path, bool], tuple[Path, str, HttpResponse]] | None = None
    build_pkg_fn: Callable[..., Path] = stage_and_build_package
    pacman_upgrade_fn: Callable[[Path], None] | None = None
    pacman_remove_fn: Callable[[str], None] | None = None
    repo_add_fn: Callable[[Path, Path], None] | None = None
    repo_remove_fn: Callable[[Path, str], None] | None = None
    sync_repo_fn: Callable[[], None] | None = None
    refresh_caches_fn: Callable[[], None] | None = None
    proc_scan_fn: Callable[[str, Path], ProcessGuardReport] | None = None
    proc_kill_fn: Callable[[ProcessGuardReport], tuple[list[int], list[int]]] = terminate_processes
    discover_footprint_fn: (
        Callable[[Sequence[AppState], Sequence[AppState]], FootprintDiscoveryResult] | None
    ) = None
    execute_reset_fn: Callable[[Sequence[FootprintItem]], FactoryResetReport] | None = None
    check_deps_fn: Callable[[], None] | None = None
    home: Path | None = None
    target_arch: str = ""
    github_token: str | None = None


def build_default_deps(config: AppConfig) -> WorkflowDeps:
    """Create production WorkflowDeps wired to local system tools."""
    store = StateStore(config)
    return WorkflowDeps(
        config=config,
        state_store=store,
        target_arch=host_arch(),
        github_token=os.environ.get("GITHUB_TOKEN") or None,
    )


def _repo_db_path(config: AppConfig) -> Path:
    return config.repo_dir / f"{config.repo_name}.db.tar.gz"


def _effective_arch(deps: WorkflowDeps) -> str:
    return deps.target_arch or host_arch()


def _resolve_with_deps(deps: WorkflowDeps, url: str, allow_http: bool) -> list[ResolvedArtifact]:
    if deps.resolve_fn is not None:
        return deps.resolve_fn(url, allow_http)
    client = HttpClient(allow_http=allow_http)
    return resolve_artifacts(url, client, github_token=deps.github_token)


def _download_with_deps(
    deps: WorkflowDeps,
    url: str,
    dest: Path,
    allow_http: bool,
) -> tuple[Path, str, HttpResponse]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if deps.download_fn is not None:
        return deps.download_fn(url, dest, allow_http)
    client = HttpClient(allow_http=allow_http)
    return client.download_file(url, dest)


def _scan_procs(deps: WorkflowDeps, slug: str, install_dir: Path) -> ProcessGuardReport:
    if deps.proc_scan_fn is not None:
        return deps.proc_scan_fn(slug, install_dir)
    return find_running_processes(slug, install_dir)


def _repo_add_action(deps: WorkflowDeps) -> Callable[[Path, Path], None]:
    if deps.repo_add_fn is not None:
        return deps.repo_add_fn
    use_sudo = not os.access(deps.config.repo_dir, os.W_OK)
    return lambda db, pkg: run_repo_add(db, pkg, use_sudo=use_sudo)


def _repo_remove_action(deps: WorkflowDeps) -> Callable[[Path, str], None]:
    if deps.repo_remove_fn is not None:
        return deps.repo_remove_fn
    use_sudo = not os.access(deps.config.repo_dir, os.W_OK)
    return lambda db, name: run_repo_remove(db, name, use_sudo=use_sudo)


def _sync_repo_action(deps: WorkflowDeps) -> Callable[[], None]:
    if deps.sync_repo_fn is not None:
        return deps.sync_repo_fn
    return lambda: sync_local_repo_db(deps.config.pacman_conf, deps.config.repo_name, use_sudo=True)


def _pacman_upgrade_action(deps: WorkflowDeps) -> Callable[[Path], None]:
    if deps.pacman_upgrade_fn is not None:
        return deps.pacman_upgrade_fn
    return lambda pkg: run_pacman_upgrade(pkg, use_sudo=True)


def _pacman_remove_action(deps: WorkflowDeps) -> Callable[[str], None]:
    if deps.pacman_remove_fn is not None:
        return deps.pacman_remove_fn
    return lambda name: run_pacman_remove(name, use_sudo=True)


def _refresh_caches_action(deps: WorkflowDeps) -> Callable[[], None]:
    if deps.refresh_caches_fn is not None:
        return deps.refresh_caches_fn
    return lambda: refresh_desktop_caches(sys_root=deps.config.sys_root, use_sudo=True)


def _derive_slug_from_filename(filename: str) -> str:
    low = filename.lower()
    for suffix in (".tar.gz", ".tar.xz", ".tar.zst", ".tar.bz2", ".tgz", ".txz", ".tbz2", ".appimage"):
        if low.endswith(suffix):
            filename = filename[: -len(suffix)]
            break
    # Strip trailing version/arch hints conservatively.
    tokens = [tok for tok in slugify(filename).split("-") if tok]
    kept: list[str] = []
    for tok in tokens:
        if tok in {"x86", "64", "x8664", "amd64", "x64", "aarch64", "arm64", "linux", "gnu"}:
            break
        if tok[0].isdigit() and kept:
            break
        kept.append(tok)
    candidate = "-".join(kept) or slugify(filename) or "app"
    return validate_slug(candidate)


def _handle_active_processes(
    slug: str,
    install_dir: Path,
    *,
    deps: WorkflowDeps,
    prompter: Prompter,
    auto_yes: bool,
    unattended: bool,
) -> bool:
    report = _scan_procs(deps, slug, install_dir)
    if not report.processes:
        return True
    if report.self_hosted:
        pids_str = ", ".join(str(p) for p in report.self_pids)
        prompter.error(
            f"{slug}: cannot modify while hosting this session (ancestor PID(s): {pids_str}). Close it externally and retry."
        )
        return False
    pids_str = ", ".join(str(p.pid) for p in report.processes)
    if unattended:
        prompter.error(f"{slug}: active process(es) detected ({pids_str}); aborting unattended update.")
        return False
    if not auto_yes and not prompter.confirm(
        f"{slug} is currently running (PID(s): {pids_str}). Terminate and continue?",
        default=False,
    ):
        prompter.warn(f"Skipped {slug}: active processes left running.")
        return False
    try:
        _term, failed = deps.proc_kill_fn(report)
    except PkgappsError as exc:
        prompter.error(f"{slug}: {exc.message}")
        return False
    if failed:
        prompter.error(f"{slug}: failed to terminate PID(s): {', '.join(str(p) for p in failed)}")
        return False
    return True


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def _normalize_and_pin_icon(
    *,
    icon_candidate: IconCandidate | None,
    override_path: str | None,
    staging_dir: Path,
    slug: str,
    state_store: StateStore,
) -> tuple[Path | None, str | None, bool]:
    source: Path | None = None
    source_desc: str | None = None
    if override_path:
        ov = Path(override_path).expanduser()
        if not ov.is_file():
            raise ValidationError("INVALID_ICON", f"Custom icon file not found: {ov}")
        source = ov
        source_desc = f"custom:{ov}"
    elif icon_candidate is not None and icon_candidate.local_temp_path is not None:
        source = icon_candidate.local_temp_path
        source_desc = icon_candidate.source_ref

    if source is None:
        return None, None, False
    normalized = normalize_icon(source, staging_dir / "icon", slug)
    pinned = state_store.pin_icon(slug, normalized)
    return pinned, source_desc, True


def _resolve_target_artifact(
    source_input: str,
    deps: WorkflowDeps,
    prompter: Prompter,
    *,
    allow_http: bool,
) -> tuple[Path | None, ResolvedArtifact | None]:
    local_path = Path(source_input).expanduser()
    if local_path.is_file():
        fmt = detect_package_format(local_path.name)
        if fmt is None:
            raise ValidationError(
                "UNSUPPORTED_FORMAT",
                f"Unsupported package format for local file: {local_path.name}",
            )
        return local_path, None

    validate_url(source_input, allow_http=allow_http)
    artifacts = _resolve_with_deps(deps, source_input, allow_http)
    if not artifacts:
        raise NetworkError("NO_ARTIFACTS", f"No downloadable Linux packages found at {source_input}.")

    target_arch = _effective_arch(deps)
    eligible = [a for a in artifacts if a.arch in {target_arch, "unknown"}] or list(artifacts)
    if len(eligible) == 1:
        return None, eligible[0]

    labels = [f"{a.filename} ({a.pkg_format}, {a.arch})" for a in eligible]
    choice = prompter.select_one("Select package artifact to install:", labels, default=0)
    if choice is None:
        raise UserCancelledError()
    return None, eligible[choice]


def workflow_init(*, deps: WorkflowDeps, prompter: Prompter) -> int:
    """Validate dependencies, ensure directories exist, and migrate legacy sources.conf."""
    try:
        if deps.check_deps_fn is not None:
            deps.check_deps_fn()
        else:
            check_required_binaries(_REQUIRED_BINARIES)
        deps.config.config_dir.mkdir(parents=True, exist_ok=True)
        deps.config.icons_dir.mkdir(parents=True, exist_ok=True)
        deps.config.repo_dir.mkdir(parents=True, exist_ok=True)
        migrated = deps.state_store.migrate_if_needed()
    except PkgappsError as exc:
        prompter.error(exc.message)
        return 1

    if migrated:
        prompter.info("Migrated legacy sources.conf to state.json (backup saved to sources.conf.bak).")
    prompter.info(f"Initialized PKGAPPS environment for [{deps.config.repo_name}] at {deps.config.repo_dir}.")
    return 0


def workflow_list(*, deps: WorkflowDeps, prompter: Prompter) -> int:
    """Display tracked applications from state.json."""
    try:
        apps = deps.state_store.load()
    except StateLockError as exc:
        prompter.error(exc.message)
        return 1

    if not apps:
        prompter.info("No applications tracked yet.")
        return 0

    rows = [
        (
            f"{slug}-bin",
            f"{app.pkgver}-{app.pkgrel} | {app.pkg_format} | {app.arch} | {app.source_url}",
        )
        for slug, app in sorted(apps.items())
    ]
    prompter.show_table(f"Tracked Applications [{deps.config.repo_name}]", rows)
    return 0


def workflow_install(
    source_input: str,
    *,
    deps: WorkflowDeps,
    prompter: Prompter,
    allow_http: bool = False,
    suid_sandbox: bool = False,
    refresh_icon: bool = False,
    auto_yes: bool = False,
) -> int:
    """Download/open, inspect, review, package, and install an application atomically."""
    del auto_yes
    try:
        local_path, artifact = _resolve_target_artifact(source_input, deps, prompter, allow_http=allow_http)
    except UserCancelledError:
        return 2
    except PkgappsError as exc:
        prompter.error(exc.message)
        return 1

    with tempfile.TemporaryDirectory(prefix="pkgapps-install-") as tmp_str:
        work = Path(tmp_str)
        try:
            if local_path is not None:
                archive_path = local_path
                archive_sha = _sha256_file(local_path)
                filename = local_path.name
                pkg_format = detect_package_format(filename) or "tar.gz"
                arch = detect_arch(filename)
                if arch == "unknown":
                    arch = _effective_arch(deps)
                pkgver = extract_version_from_text(filename) or next_monotonic_fallback_version(None)
                resolved_url = local_path.resolve().as_uri()
                source_url = str(local_path.resolve())
                etag: str | None = None
                last_modified: str | None = None
                content_length: int | None = local_path.stat().st_size
            else:
                assert artifact is not None
                dl_dest = work / "download" / artifact.filename
                archive_path, archive_sha, meta = _download_with_deps(
                    deps, artifact.download_url, dl_dest, allow_http
                )
                filename = meta.content_disposition_filename or artifact.filename
                pkg_format = detect_package_format(filename) or artifact.pkg_format
                arch = artifact.arch if artifact.arch != "unknown" else _effective_arch(deps)
                pkgver = (
                    normalize_pkgver(artifact.version_hint)
                    if artifact.version_hint
                    else (extract_version_from_text(filename) or next_monotonic_fallback_version(None))
                )
                resolved_url = meta.url or artifact.download_url
                source_url = artifact.source_url
                etag = meta.etag or artifact.etag
                last_modified = meta.last_modified or artifact.last_modified
                content_length = meta.content_length if meta.content_length is not None else artifact.content_length

            app_root = extract_archive(archive_path, pkg_format, work / "extract")
            base_slug = _derive_slug_from_filename(filename)
            pretty_default = base_slug.replace("-", " ").title()
            binary = select_primary_binary(
                app_root,
                slug=base_slug,
                pretty_name=pretty_default,
                orig_slug=base_slug,
                is_appimage=(pkg_format.lower() == "appimage"),
            )
            http_client = None if local_path is not None else HttpClient(allow_http=allow_http)
            icon_cand = select_best_icon(
                app_root,
                slug=base_slug,
                pretty_name=pretty_default,
                orig_slug=base_slug,
                refresh_icon=refresh_icon,
                source_url=None if local_path is not None else source_url,
                http_client=http_client,
                staging_dir=work / "icon_stage",
            )

            decision = prompter.review_install(
                slug=base_slug,
                pretty_name=pretty_default,
                version=pkgver,
                binary=binary,
                icon=icon_cand,
                pkg_format=pkg_format,
            )
            if decision is None:
                return 2

            final_slug = validate_slug(decision.slug)
            final_pretty = decision.pretty_name.strip() or pretty_default
            if decision.refresh_icon and not refresh_icon:
                icon_cand = select_best_icon(
                    app_root,
                    slug=final_slug,
                    pretty_name=final_pretty,
                    orig_slug=base_slug,
                    refresh_icon=True,
                    source_url=None if local_path is not None else source_url,
                    http_client=http_client,
                    staging_dir=work / "icon_stage",
                )

            pinned_icon, icon_source, icon_pinned = _normalize_and_pin_icon(
                icon_candidate=icon_cand,
                override_path=decision.icon_override,
                staging_dir=work,
                slug=final_slug,
                state_store=deps.state_store,
            )
            desktop_meta = harvest_desktop_metadata(app_root, slug=final_slug, pretty_name=final_pretty)
            enable_suid = should_enable_suid_sandbox(suid_sandbox_flag=suid_sandbox)
            staged_pkg = deps.build_pkg_fn(
                build_dir=work / "build",
                app_root=app_root,
                icon_path=pinned_icon,
                slug=final_slug,
                pkgver=pkgver,
                pkgrel="1",
                arch=arch,
                pretty_name=final_pretty,
                page_url=source_url,
                rel_bin=binary.rel_path,
                pkg_format=pkg_format,
                desktop_meta=desktop_meta,
                app_base_dir=deps.config.app_base_dir,
                suid_sandbox=enable_suid,
            )

            now = _utc_now_iso()
            existing = deps.state_store.get(final_slug)
            new_state = AppState(
                slug=final_slug,
                orig_slug=base_slug,
                pretty_name=final_pretty,
                source_url=source_url,
                resolved_url=resolved_url,
                pkg_format=pkg_format,
                arch=arch,
                pkgver=pkgver,
                pkgrel="1",
                rel_bin=binary.rel_path,
                icon_path=str(pinned_icon) if pinned_icon is not None else None,
                icon_source=icon_source,
                icon_pinned=icon_pinned,
                http_etag=etag,
                http_last_modified=last_modified,
                http_content_length=content_length,
                archive_sha256=archive_sha,
                allow_http=allow_http,
                suid_sandbox=suid_sandbox,
                installed_at=existing.installed_at if existing and existing.installed_at else now,
                updated_at=now,
            )
            tx = install_or_update_package(
                config=deps.config,
                state_store=deps.state_store,
                staged_pkg=staged_pkg,
                new_state=new_state,
                old_version=existing.pkgver if existing else None,
                action="update" if existing else "install",
                pacman_upgrade_fn=_pacman_upgrade_action(deps),
                repo_add_fn=_repo_add_action(deps),
                sync_fn=_sync_repo_action(deps),
                refresh_caches_fn=_refresh_caches_action(deps),
            )
        except UserCancelledError:
            return 2
        except PkgappsError as exc:
            prompter.error(f"Install failed: {exc.message}")
            return 1

    if not tx.ok:
        prompter.error(f"Install failed for {tx.slug}: {tx.error_message}")
        return 1
    prompter.info(f"Installed {tx.slug}-bin {tx.new_version}-1.")
    return 0


def _update_single_app(
    app: AppState,
    *,
    deps: WorkflowDeps,
    prompter: Prompter,
    auto_yes: bool,
    unattended: bool,
    force_check: bool,
    refresh_icon: bool,
    allow_http_override: bool,
    suid_sandbox_override: bool,
) -> tuple[str, str]:
    """Update a single tracked app, returning (status, message) with status in {updated, skipped, failed}."""
    allow_http = allow_http_override or app.allow_http
    suid_sandbox = suid_sandbox_override or app.suid_sandbox
    target_arch = app.arch if app.arch and app.arch != "unknown" else _effective_arch(deps)

    try:
        artifacts = _resolve_with_deps(deps, app.source_url, allow_http)
    except PkgappsError as exc:
        return "failed", f"{app.slug}: resolution failed ({exc.message})"

    artifact = select_update_artifact(artifacts, app, target_arch)
    if artifact is None:
        return "failed", f"{app.slug}: no compatible Linux ({app.pkg_format}, {target_arch}) update found"

    remote_ver: str | None = None
    if artifact.version_hint:
        try:
            remote_ver = normalize_pkgver(artifact.version_hint)
        except ValidationError:
            remote_ver = None

    if remote_ver is not None and not force_check:
        try:
            cmp_res = compare_versions(remote_ver, app.pkgver)
        except PkgappsError as exc:
            return "failed", f"{app.slug}: vercmp failed ({exc.message})"
        if cmp_res <= 0:
            return "skipped", f"{app.slug}: up to date ({app.pkgver})"
    elif remote_ver is None and not force_check:
        same_etag = bool(app.http_etag and artifact.etag and app.http_etag == artifact.etag)
        same_len = (
            app.http_content_length is not None
            and artifact.content_length is not None
            and app.http_content_length == artifact.content_length
        )
        if same_etag and same_len:
            return "skipped", f"{app.slug}: remote metadata unchanged (ETag/Content-Length)"

    with tempfile.TemporaryDirectory(prefix=f"pkgapps-update-{app.slug}-") as tmp_str:
        work = Path(tmp_str)
        try:
            dl_dest = work / "download" / artifact.filename
            archive_path, archive_sha, meta = _download_with_deps(
                deps, artifact.download_url, dl_dest, allow_http
            )
            if remote_ver is None and app.archive_sha256 and archive_sha == app.archive_sha256:
                return "skipped", f"{app.slug}: archive SHA-256 unchanged"

            new_ver = remote_ver or next_monotonic_fallback_version(app.pkgver)
            app_root = extract_archive(archive_path, artifact.pkg_format, work / "extract")
            binary = select_primary_binary(
                app_root,
                slug=app.slug,
                pretty_name=app.pretty_name,
                orig_slug=app.orig_slug,
                is_appimage=(artifact.pkg_format.lower() == "appimage"),
            )
            decision = evaluate_binary_change(app.rel_bin, binary)
            if decision.changed:
                if unattended:
                    return (
                        "failed",
                        f"{app.slug}: structural binary change blocked in unattended mode ({app.rel_bin} -> {binary.rel_path}, {binary.confidence.value})",
                    )
                if not auto_yes and not prompter.confirm(
                    f"{app.slug}: primary binary changed ({app.rel_bin} -> {binary.rel_path}, {binary.confidence.value} confidence). Continue?",
                    default=False,
                ):
                    return "failed", f"{app.slug}: binary change declined ({app.rel_bin} -> {binary.rel_path})"

            install_dir = validate_app_install_dir(app.slug, deps.config.app_base_dir)
            if not _handle_active_processes(
                app.slug,
                install_dir,
                deps=deps,
                prompter=prompter,
                auto_yes=auto_yes,
                unattended=unattended,
            ):
                return "failed", f"{app.slug}: active/self-hosted process guard blocked update"

            http_client = HttpClient(allow_http=allow_http)
            icon_cand = select_best_icon(
                app_root,
                slug=app.slug,
                pretty_name=app.pretty_name,
                orig_slug=app.orig_slug,
                existing_state=app,
                refresh_icon=refresh_icon,
                source_url=app.source_url,
                http_client=http_client,
                staging_dir=work / "icon_stage",
            )
            pinned_icon, icon_source, icon_pinned = _normalize_and_pin_icon(
                icon_candidate=icon_cand,
                override_path=None,
                staging_dir=work,
                slug=app.slug,
                state_store=deps.state_store,
            )
            if pinned_icon is None and app.icon_path and not refresh_icon:
                existing_icon = Path(app.icon_path)
                if existing_icon.is_file():
                    pinned_icon = existing_icon
                    icon_source = app.icon_source
                    icon_pinned = app.icon_pinned

            desktop_meta = harvest_desktop_metadata(app_root, slug=app.slug, pretty_name=app.pretty_name)
            enable_suid = should_enable_suid_sandbox(suid_sandbox_flag=suid_sandbox)
            staged_pkg = deps.build_pkg_fn(
                build_dir=work / "build",
                app_root=app_root,
                icon_path=pinned_icon,
                slug=app.slug,
                pkgver=new_ver,
                pkgrel="1",
                arch=target_arch,
                pretty_name=app.pretty_name,
                page_url=app.source_url,
                rel_bin=binary.rel_path,
                pkg_format=artifact.pkg_format,
                desktop_meta=desktop_meta,
                app_base_dir=deps.config.app_base_dir,
                suid_sandbox=enable_suid,
            )
            new_state = AppState(
                slug=app.slug,
                orig_slug=app.orig_slug,
                pretty_name=app.pretty_name,
                source_url=app.source_url,
                resolved_url=meta.url or artifact.download_url,
                pkg_format=artifact.pkg_format,
                arch=target_arch,
                pkgver=new_ver,
                pkgrel="1",
                rel_bin=binary.rel_path,
                icon_path=str(pinned_icon) if pinned_icon is not None else None,
                icon_source=icon_source,
                icon_pinned=icon_pinned,
                http_etag=meta.etag or artifact.etag,
                http_last_modified=meta.last_modified or artifact.last_modified,
                http_content_length=meta.content_length if meta.content_length is not None else artifact.content_length,
                archive_sha256=archive_sha,
                allow_http=allow_http,
                suid_sandbox=suid_sandbox,
                installed_at=app.installed_at,
                updated_at=_utc_now_iso(),
            )
            tx = install_or_update_package(
                config=deps.config,
                state_store=deps.state_store,
                staged_pkg=staged_pkg,
                new_state=new_state,
                old_version=app.pkgver,
                action="update",
                pacman_upgrade_fn=_pacman_upgrade_action(deps),
                repo_add_fn=_repo_add_action(deps),
                sync_fn=_sync_repo_action(deps),
                refresh_caches_fn=_refresh_caches_action(deps),
            )
        except PkgappsError as exc:
            return "failed", f"{app.slug}: {exc.message}"

    if not tx.ok:
        return "failed", f"{app.slug}: {tx.error_message}"
    return "updated", f"{app.slug}: {app.pkgver} -> {new_ver}"


def _resolve_selected_slugs(
    apps: dict[str, AppState],
    requested: Sequence[str],
    *,
    all_apps: bool,
    prompter: Prompter,
    action_label: str,
) -> list[str] | None:
    if requested:
        resolved: list[str] = []
        for raw in requested:
            key = raw.strip()
            if key.endswith("-bin") and key[:-4] in apps:
                key = key[:-4]
            if key not in apps:
                raise ValidationError("APP_NOT_FOUND", f"Application not tracked: {raw!r}")
            if key not in resolved:
                resolved.append(key)
        return resolved

    ordered = sorted(apps)
    if all_apps:
        return ordered

    labels = [f"{slug} ({apps[slug].pkgver})" for slug in ordered]
    picked = prompter.select_many(f"Select applications to {action_label}:", labels, preselected=set())
    if picked is None:
        return None
    return [ordered[i] for i in picked if 0 <= i < len(ordered)]


def workflow_update(
    targets: Sequence[str],
    *,
    deps: WorkflowDeps,
    prompter: Prompter,
    all_apps: bool = False,
    auto_yes: bool = False,
    unattended: bool = False,
    force_check: bool = False,
    refresh_icon: bool = False,
    allow_http: bool = False,
    suid_sandbox: bool = False,
) -> int:
    """Check and update selected tracked applications with real failure aggregation."""
    try:
        apps = deps.state_store.load()
        if not apps:
            prompter.info("No applications tracked yet.")
            return 0
        selected = _resolve_selected_slugs(
            apps, targets, all_apps=all_apps, prompter=prompter, action_label="update"
        )
    except PkgappsError as exc:
        prompter.error(exc.message)
        return 1

    if selected is None:
        return 2
    if not selected:
        prompter.info("No applications selected for update.")
        return 0

    updated = 0
    skipped = 0
    failed = 0
    for slug in selected:
        status, msg = _update_single_app(
            apps[slug],
            deps=deps,
            prompter=prompter,
            auto_yes=auto_yes,
            unattended=unattended,
            force_check=force_check,
            refresh_icon=refresh_icon,
            allow_http_override=allow_http,
            suid_sandbox_override=suid_sandbox,
        )
        if status == "updated":
            updated += 1
            prompter.info(msg)
        elif status == "skipped":
            skipped += 1
            prompter.info(msg)
        else:
            failed += 1
            prompter.error(msg)

    prompter.info(f"Update summary: {updated} updated, {skipped} skipped, {failed} failed.")
    return 1 if failed > 0 else 0


def workflow_delete(
    targets: Sequence[str],
    *,
    deps: WorkflowDeps,
    prompter: Prompter,
    data_mode: str = "",
    all_apps: bool = False,
    auto_yes: bool = False,
) -> int:
    """Uninstall selected apps with active-process guard and hardened Factory Reset."""
    try:
        apps = deps.state_store.load()
        if not apps:
            prompter.info("No applications tracked yet.")
            return 0
        selected = _resolve_selected_slugs(
            apps, targets, all_apps=all_apps, prompter=prompter, action_label="delete"
        )
    except PkgappsError as exc:
        prompter.error(exc.message)
        return 1

    if selected is None:
        return 2
    if not selected:
        prompter.info("No applications selected for deletion.")
        return 0

    effective_mode = data_mode
    if not effective_mode:
        if auto_yes:
            effective_mode = "keep"
        else:
            idx = prompter.select_one(
                "Choose deletion mode:",
                ("Uninstall app only (keep user data)", "Factory Reset (review & wipe user data)"),
                default=0,
            )
            if idx is None:
                return 2
            effective_mode = "wipe" if idx == 1 else "keep"

    batch_apps = [apps[s] for s in selected]
    remaining_apps = [app for s, app in apps.items() if s not in set(selected)]

    # Active-process and self-hosting guard before mutating anything.
    for app in batch_apps:
        try:
            install_dir = validate_app_install_dir(app.slug, deps.config.app_base_dir)
        except ValidationError as exc:
            prompter.error(exc.message)
            return 1
        if not _handle_active_processes(
            app.slug,
            install_dir,
            deps=deps,
            prompter=prompter,
            auto_yes=auto_yes,
            unattended=False,
        ):
            return 1

    chosen_wipe_items: list[FootprintItem] = []
    if effective_mode == "wipe":
        if deps.discover_footprint_fn is not None:
            discovery = deps.discover_footprint_fn(batch_apps, remaining_apps)
        else:
            discovery = discover_footprints(
                batch_apps,
                remaining_apps,
                config=deps.config,
                home=deps.home,
            )
        if discovery.keyring_warning:
            prompter.warn(f"Keyring warning: {discovery.keyring_warning}")
        if discovery.shared:
            prompter.show_table(
                "Shared (protected — will NOT be deleted)",
                [(item.label, f"shared with {', '.join(item.shared_with)}") for item in discovery.shared],
            )
        if discovery.exclusive:
            labels = [f"[{item.kind}] {item.label}" for item in discovery.exclusive]
            picked = prompter.select_many(
                "Exclusive user data / keyring items to delete (deselect to keep):",
                labels,
                preselected=set(range(len(discovery.exclusive))),
            )
            if picked is None:
                return 2
            chosen_wipe_items = [discovery.exclusive[i] for i in picked if 0 <= i < len(discovery.exclusive)]

    if not auto_yes and not prompter.confirm(
        f"Proceed to remove {', '.join(f'{s}-bin' for s in selected)}?",
        default=False,
    ):
        return 2

    remove_pkg = _pacman_remove_action(deps)
    repo_remove = _repo_remove_action(deps)
    sync_repo = _sync_repo_action(deps)
    repo_db = _repo_db_path(deps.config)

    failed = 0
    for app in batch_apps:
        pkg_name = f"{app.slug}-bin"
        try:
            remove_pkg(pkg_name)
        except PkgappsError as exc:
            prompter.error(f"Failed removing {pkg_name}: {exc.message}")
            failed += 1
            continue
        for pkg_file in find_repo_packages(deps.config.repo_dir, app.slug):
            safe_pkg = ensure_within_root(pkg_file, deps.config.repo_dir, min_depth=1)
            safe_pkg.unlink()
        if repo_db.exists():
            try:
                repo_remove(repo_db, pkg_name)
            except PkgappsError as exc:
                _logger.warning("repo-remove warning for %s: %s", pkg_name, exc)
        deps.state_store.delete(app.slug)

    if chosen_wipe_items:
        reset_fn = (
            deps.execute_reset_fn
            if deps.execute_reset_fn is not None
            else (lambda items: execute_factory_reset(items, config=deps.config, home=deps.home))
        )
        reset_rep = reset_fn(chosen_wipe_items)
        if reset_rep.keyring_warning:
            prompter.warn(f"Keyring purge warning: {reset_rep.keyring_warning}")
        for target, reason in reset_rep.failed:
            prompter.warn(f"Could not wipe {target}: {reason}")
            failed += 1

    try:
        sync_repo()
    except PkgappsError as exc:
        prompter.warn(f"Local repo sync warning: {exc.message}")
        failed += 1

    return 1 if failed > 0 else 0


def workflow_hook_remove(
    removed_pkgnames: Iterable[str],
    *,
    deps: WorkflowDeps,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Silent ALPM post-remove hook handler. Never calls pacman under db.lck."""
    del stdout, stderr
    names = [line.strip() for line in removed_pkgnames if line.strip()]
    if not names:
        return 0
    try:
        apps = deps.state_store.load()
    except StateLockError:
        return 0
    if not apps:
        return 0

    matched_slugs = [
        name[:-4]
        for name in names
        if name.endswith("-bin") and name[:-4] in apps
    ]
    if not matched_slugs:
        return 0

    repo_db = _repo_db_path(deps.config)
    repo_remove = _repo_remove_action(deps)
    for slug in matched_slugs:
        for pkg_file in find_repo_packages(deps.config.repo_dir, slug):
            safe_pkg = ensure_within_root(pkg_file, deps.config.repo_dir, min_depth=1)
            safe_pkg.unlink()
        if repo_db.exists():
            try:
                repo_remove(repo_db, f"{slug}-bin")
            except PkgappsError as exc:
                _logger.warning("Hook repo-remove warning for %s-bin: %s", slug, exc)
        deps.state_store.delete(slug)
    return 0


def workflow_sync_db(*, deps: WorkflowDeps, prompter: Prompter) -> int:
    """Reconcile *.db.tar.gz against files present on disk, then refresh only [myapps] sync DB."""
    repo_db = _repo_db_path(deps.config)
    removed = 0
    if repo_db.exists():
        try:
            entries = read_repo_db(repo_db)
        except PackagingError as exc:
            prompter.error(exc.message)
            return 1
        repo_remove = _repo_remove_action(deps)
        for pkg_name, desc in sorted(entries.items()):
            filename = desc.get("FILENAME", "").strip()
            if not filename or not (deps.config.repo_dir / filename).is_file():
                try:
                    repo_remove(repo_db, pkg_name)
                    removed += 1
                    prompter.info(f"Removed ghost repo entry: {pkg_name}")
                except PkgappsError as exc:
                    prompter.error(f"Failed removing ghost entry {pkg_name}: {exc.message}")
                    return 1
    try:
        _sync_repo_action(deps)()
    except PkgappsError as exc:
        prompter.error(exc.message)
        return 1
    prompter.info(f"Repository [{deps.config.repo_name}] synced ({removed} ghost entries removed).")
    return 0
