"""Tests for Prompter-decoupled PKGAPPS v2 workflows."""

from __future__ import annotations

import hashlib
import io
import os
import struct
import tarfile
import tempfile
import unittest
import zlib
from collections.abc import Sequence
from pathlib import Path

from pkgapps.errors import PackagingError
from pkgapps.footprint import FactoryResetReport, FootprintDiscoveryResult
from pkgapps.keyring import KeyringItem, KeyringListResult, KeyringPurgeResult
from pkgapps.models import (
    AppConfig,
    AppState,
    BinaryCandidate,
    Confidence,
    FootprintItem,
    IconCandidate,
    ResolvedArtifact,
    TransactionResult,
)
from pkgapps.net import HttpResponse
from pkgapps.pacman import run_repo_add
from pkgapps.procs import ProcessGuardReport, RunningProcess
from pkgapps.repo import read_repo_db
from pkgapps.state import StateStore
from pkgapps.workflows import (
    InstallReviewDecision,
    WorkflowDeps,
    workflow_delete,
    workflow_hook_remove,
    workflow_init,
    workflow_install,
    workflow_list,
    workflow_sync_db,
    workflow_update,
)


def _make_config(root: Path) -> AppConfig:
    cfg_dir = root / "home" / ".config" / "myapps"
    return AppConfig(
        repo_name="myapps",
        repo_dir=root / "repo",
        bin_path=root / "bin" / "pkgapps",
        app_base_dir=root / "opt",
        pacman_conf=root / "pacman.conf",
        pacman_hooks_dir=root / "hooks",
        config_dir=cfg_dir,
        state_file=cfg_dir / "state.json",
        icons_dir=cfg_dir / "icons",
        log_file=root / "home" / ".local" / "state" / "pkgapps" / "pkgapps.log",
        sys_root=root / "sys",
    )


def _make_png_bytes(width: int = 128, height: int = 128) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw_row = b"\x00" + (b"\x20\xa0\xff\xff" * width)
    idat = zlib.compress(raw_row * height)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_test_tar(archive_path: Path, slug: str, bin_name: str, *, with_icon: bool = True) -> Path:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "w:gz") as tf:
        script = f"#!/bin/sh\necho {slug}\n".encode("utf-8")
        info = tarfile.TarInfo(name=f"{slug}-pkg/{bin_name}")
        info.size = len(script)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(script))
        if with_icon:
            png = _make_png_bytes(128, 128)
            icon_info = tarfile.TarInfo(name=f"{slug}-pkg/resources/linux/{slug}.png")
            icon_info.size = len(png)
            icon_info.mode = 0o644
            tf.addfile(icon_info, io.BytesIO(png))
    return archive_path


def _make_minimal_pkg_zst(path: Path, pkgname: str, pkgver: str, arch: str = "x86_64") -> Path:
    pkginfo = f"pkgname = {pkgname}\npkgver = {pkgver}-1\narch = {arch}\nsize = 1\n".encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:zst") as tf:
        info = tarfile.TarInfo(name=".PKGINFO")
        info.size = len(pkginfo)
        info.mode = 0o644
        tf.addfile(info, io.BytesIO(pkginfo))
    return path


def _make_state(
    slug: str,
    pkgver: str,
    *,
    rel_bin: str | None = None,
    source_url: str = "",
    icon_path: str | None = None,
    icon_pinned: bool = False,
    etag: str | None = None,
    content_length: int | None = None,
    archive_sha256: str | None = None,
) -> AppState:
    return AppState(
        slug=slug,
        orig_slug=slug,
        pretty_name=slug.replace("-", " ").title(),
        source_url=source_url or f"https://example.com/{slug}",
        resolved_url=f"https://example.com/{slug}-{pkgver}.tar.gz",
        pkg_format="tar.gz",
        arch="x86_64",
        pkgver=pkgver,
        pkgrel="1",
        rel_bin=rel_bin or slug,
        icon_path=icon_path,
        icon_pinned=icon_pinned,
        http_etag=etag,
        http_content_length=content_length,
        archive_sha256=archive_sha256,
    )


class FakePrompter:
    def __init__(
        self,
        *,
        confirm_answers: Sequence[bool] = (),
        select_many_indices: Sequence[list[int]] = (),
        cancel_review: bool = False,
        review_slug: str | None = None,
        review_pretty: str | None = None,
    ) -> None:
        self.messages: list[tuple[str, str]] = []
        self.confirm_questions: list[str] = []
        self.tables: list[tuple[str, list[tuple[str, str]]]] = []
        self._confirm_iter = iter(confirm_answers)
        self._select_many_iter = iter(select_many_indices)
        self._cancel_review = cancel_review
        self._review_slug = review_slug
        self._review_pretty = review_pretty

    def info(self, msg: str) -> None:
        self.messages.append(("info", msg))

    def warn(self, msg: str) -> None:
        self.messages.append(("warn", msg))

    def error(self, msg: str) -> None:
        self.messages.append(("error", msg))

    def prompt_text(self, label: str, default: str = "") -> str | None:
        del label
        return default

    def confirm(self, question: str, *, default: bool = False) -> bool:
        self.confirm_questions.append(question)
        return next(self._confirm_iter, default)

    def select_one(self, title: str, options: Sequence[str], *, default: int = 0) -> int | None:
        del title, options
        return default

    def select_many(
        self,
        title: str,
        options: Sequence[str],
        *,
        preselected: set[int] | None = None,
    ) -> list[int] | None:
        del title
        nxt = next(self._select_many_iter, None)
        if nxt is not None:
            return nxt
        return sorted(preselected) if preselected is not None else list(range(len(options)))

    def show_table(self, title: str, rows: Sequence[tuple[str, str]]) -> None:
        self.tables.append((title, list(rows)))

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
        if self._cancel_review:
            return None
        return InstallReviewDecision(
            slug=self._review_slug or slug,
            pretty_name=self._review_pretty or pretty_name,
            icon_override=None,
            refresh_icon=False,
        )


def _no_procs(slug: str, install_dir: Path) -> ProcessGuardReport:
    return ProcessGuardReport(slug=slug, install_dir=install_dir, processes=(), self_hosted=False, self_pids=())


def _fake_build_fn(**kwargs) -> Path:
    build_dir = Path(kwargs["build_dir"])
    slug = kwargs["slug"]
    pkgver = kwargs["pkgver"]
    pkgrel = kwargs["pkgrel"]
    arch = kwargs["arch"]
    return _make_minimal_pkg_zst(build_dir / f"{slug}-bin-{pkgver}-{pkgrel}-{arch}.pkg.tar.zst", f"{slug}-bin", pkgver, arch)


class WorkflowTests(unittest.TestCase):
    def test_install_remote_and_local_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            cfg.repo_dir.mkdir(parents=True)
            store = StateStore(cfg)
            local_tar = _make_test_tar(root / "downloads" / "demo-1.0.0.tar.gz", "demo", "demo")

            sync_calls: list[str] = []
            deps = WorkflowDeps(
                config=cfg,
                state_store=store,
                build_pkg_fn=_fake_build_fn,
                pacman_upgrade_fn=lambda _p: None,
                repo_add_fn=lambda db, p: run_repo_add(db, p, use_sudo=False),
                sync_repo_fn=lambda: sync_calls.append("sync"),
                refresh_caches_fn=lambda: None,
                proc_scan_fn=_no_procs,
                home=root / "home",
            )

            # Cancel during review -> exit 2, zero mutation.
            cancel_prompter = FakePrompter(cancel_review=True)
            rc_cancel = workflow_install(str(local_tar), deps=deps, prompter=cancel_prompter)
            self.assertEqual(rc_cancel, 2)
            self.assertIsNone(store.get("demo"))
            self.assertEqual(sync_calls, [])

            # Succeeding local install -> exit 0, pinned icon stored, state saved.
            prompter = FakePrompter()
            rc_ok = workflow_install(str(local_tar), deps=deps, prompter=prompter)
            self.assertEqual(rc_ok, 0)
            saved = store.get("demo")
            assert saved is not None
            self.assertEqual(saved.pkgver, "1.0.0")
            self.assertEqual(saved.rel_bin, "demo")
            self.assertTrue(saved.icon_pinned)
            self.assertIsNotNone(saved.icon_path)
            self.assertTrue(Path(saved.icon_path).is_file())
            self.assertEqual(sync_calls, ["sync"])

            # Remote URL install via injected resolver + downloader.
            remote_tar = _make_test_tar(root / "downloads" / "alpha-2.1.0.tar.gz", "alpha", "alpha")
            sha = hashlib.sha256(remote_tar.read_bytes()).hexdigest()
            artifact = ResolvedArtifact(
                download_url="https://example.com/alpha-2.1.0.tar.gz",
                source_url="https://example.com/alpha",
                filename="alpha-2.1.0.tar.gz",
                pkg_format="tar.gz",
                arch="x86_64",
                version_hint="2.1.0",
                provider="direct",
                etag='"v210"',
                content_length=remote_tar.stat().st_size,
            )
            remote_deps = WorkflowDeps(
                config=cfg,
                state_store=store,
                resolve_fn=lambda _url, _allow_http: [artifact],
                download_fn=lambda _url, dest, _allow_http: (
                    dest.write_bytes(remote_tar.read_bytes()) and None or dest,
                    sha,
                    HttpResponse(
                        url="https://example.com/alpha-2.1.0.tar.gz",
                        status=200,
                        headers={},
                        body=b"",
                        etag='"v210"',
                        content_length=remote_tar.stat().st_size,
                    ),
                ),
                build_pkg_fn=_fake_build_fn,
                pacman_upgrade_fn=lambda _p: None,
                repo_add_fn=lambda db, p: run_repo_add(db, p, use_sudo=False),
                sync_repo_fn=lambda: sync_calls.append("sync"),
                refresh_caches_fn=lambda: None,
                proc_scan_fn=_no_procs,
                home=root / "home",
            )
            rc_remote = workflow_install("https://example.com/alpha", deps=remote_deps, prompter=FakePrompter())
            self.assertEqual(rc_remote, 0)
            alpha = store.get("alpha")
            assert alpha is not None
            self.assertEqual(alpha.pkgver, "2.1.0")
            self.assertEqual(alpha.http_etag, '"v210"')
            self.assertEqual(alpha.archive_sha256, sha)

    def test_update_binary_change_guard_self_host_and_partial_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            cfg.repo_dir.mkdir(parents=True)
            store = StateStore(cfg)
            store.upsert(_make_state("renamed", "1.0.0", rel_bin="old-bin"))
            store.upsert(_make_state("good", "1.0.0", rel_bin="good"))
            store.upsert(_make_state("selfhost", "1.0.0", rel_bin="selfhost"))

            # Archive for `renamed` contains a non-matching binary so confidence < HIGH.
            renamed_tar = _make_test_tar(root / "dl" / "renamed-2.0.0.tar.gz", "renamed", "xyz-mystery")
            good_tar = _make_test_tar(root / "dl" / "good-2.0.0.tar.gz", "good", "good")
            selfhost_tar = _make_test_tar(root / "dl" / "selfhost-2.0.0.tar.gz", "selfhost", "selfhost")
            tars = {"renamed": renamed_tar, "good": good_tar, "selfhost": selfhost_tar}

            def _resolve(url: str, _allow_http: bool) -> list[ResolvedArtifact]:
                slug = url.rsplit("/", 1)[-1]
                return [
                    ResolvedArtifact(
                        download_url=f"https://example.com/{slug}-2.0.0.tar.gz",
                        source_url=url,
                        filename=f"{slug}-2.0.0.tar.gz",
                        pkg_format="tar.gz",
                        arch="x86_64",
                        version_hint="2.0.0",
                        provider="direct",
                    )
                ]

            def _download(url: str, dest: Path, _allow_http: bool):
                slug = os.path.basename(url).split("-2.0.0")[0]
                data = tars[slug].read_bytes()
                dest.write_bytes(data)
                sha = hashlib.sha256(data).hexdigest()
                return dest, sha, HttpResponse(url=url, status=200, headers={}, body=b"")

            def _proc_scan(slug: str, install_dir: Path) -> ProcessGuardReport:
                if slug == "selfhost":
                    return ProcessGuardReport(
                        slug=slug,
                        install_dir=install_dir,
                        processes=(RunningProcess(300, 1, "selfhost", str(install_dir / "selfhost"), (), True),),
                        self_hosted=True,
                        self_pids=(300,),
                    )
                return _no_procs(slug, install_dir)

            deps = WorkflowDeps(
                config=cfg,
                state_store=store,
                resolve_fn=_resolve,
                download_fn=_download,
                build_pkg_fn=_fake_build_fn,
                pacman_upgrade_fn=lambda _p: None,
                repo_add_fn=lambda db, p: run_repo_add(db, p, use_sudo=False),
                sync_repo_fn=lambda: None,
                refresh_caches_fn=lambda: None,
                proc_scan_fn=_proc_scan,
                home=root / "home",
            )

            # Unattended update: `good` succeeds, `renamed` (binary changed) & `selfhost` fail -> exit 1.
            rc_unattended = workflow_update(
                ["renamed", "good", "selfhost"],
                deps=deps,
                prompter=FakePrompter(),
                all_apps=False,
                auto_yes=True,
                unattended=True,
            )
            self.assertEqual(rc_unattended, 1)
            self.assertEqual(store.get("good").pkgver, "2.0.0")  # type: ignore[union-attr]
            self.assertEqual(store.get("renamed").pkgver, "1.0.0")  # type: ignore[union-attr]
            self.assertEqual(store.get("selfhost").pkgver, "1.0.0")  # type: ignore[union-attr]

            # Interactive update on `renamed`: user declines confirmation -> stays 1.0.0 (exit 1).
            decline = FakePrompter(confirm_answers=[False])
            rc_decline = workflow_update(["renamed"], deps=deps, prompter=decline, all_apps=False, auto_yes=False)
            self.assertEqual(rc_decline, 1)
            self.assertTrue(any("old-bin" in q and "xyz-mystery" in q for q in decline.confirm_questions))
            self.assertEqual(store.get("renamed").pkgver, "1.0.0")  # type: ignore[union-attr]

            # Interactive update on `renamed`: user confirms -> updates to 2.0.0 (exit 0).
            accept = FakePrompter(confirm_answers=[True])
            rc_accept = workflow_update(["renamed"], deps=deps, prompter=accept, all_apps=False, auto_yes=False)
            self.assertEqual(rc_accept, 0)
            self.assertEqual(store.get("renamed").pkgver, "2.0.0")  # type: ignore[union-attr]
            self.assertEqual(store.get("renamed").rel_bin, "xyz-mystery")  # type: ignore[union-attr]

    def test_update_unversioned_force_check_and_sha256_skip_or_monotonic_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            cfg.repo_dir.mkdir(parents=True)
            store = StateStore(cfg)
            tar_v1 = _make_test_tar(root / "dl" / "latest.tar.gz", "nightly", "nightly")
            sha_v1 = hashlib.sha256(tar_v1.read_bytes()).hexdigest()
            store.upsert(
                _make_state(
                    "nightly",
                    "0.0.20261225.1",
                    etag='"same"',
                    content_length=tar_v1.stat().st_size,
                    archive_sha256=sha_v1,
                )
            )
            current_bytes = [tar_v1.read_bytes()]

            def _resolve(_url: str, _allow_http: bool) -> list[ResolvedArtifact]:
                return [
                    ResolvedArtifact(
                        download_url="https://example.com/nightly-latest.tar.gz",
                        source_url="https://example.com/nightly",
                        filename="nightly-latest.tar.gz",
                        pkg_format="tar.gz",
                        arch="x86_64",
                        version_hint=None,
                        provider="direct",
                        etag='"same"',
                        content_length=len(current_bytes[0]),
                    )
                ]

            def _download(url: str, dest: Path, _allow_http: bool):
                dest.write_bytes(current_bytes[0])
                sha = hashlib.sha256(current_bytes[0]).hexdigest()
                return dest, sha, HttpResponse(url=url, status=200, headers={}, body=b"", etag='"same"')

            deps = WorkflowDeps(
                config=cfg,
                state_store=store,
                resolve_fn=_resolve,
                download_fn=_download,
                build_pkg_fn=_fake_build_fn,
                pacman_upgrade_fn=lambda _p: None,
                repo_add_fn=lambda db, p: run_repo_add(db, p, use_sudo=False),
                sync_repo_fn=lambda: None,
                refresh_caches_fn=lambda: None,
                proc_scan_fn=_no_procs,
                home=root / "home",
            )

            # Force check with identical SHA-256 -> skips rebuild, stays same version.
            rc_same = workflow_update(["nightly"], deps=deps, prompter=FakePrompter(), force_check=True, auto_yes=True)
            self.assertEqual(rc_same, 0)
            self.assertEqual(store.get("nightly").pkgver, "0.0.20261225.1")  # type: ignore[union-attr]

            # Change archive bytes -> force check detects SHA mismatch and bumps version monotonically!
            tar_v2 = _make_test_tar(root / "dl" / "latest2.tar.gz", "nightly", "nightly", with_icon=False)
            current_bytes[0] = tar_v2.read_bytes()
            rc_changed = workflow_update(["nightly"], deps=deps, prompter=FakePrompter(), force_check=True, auto_yes=True)
            self.assertEqual(rc_changed, 0)
            updated = store.get("nightly")
            assert updated is not None
            self.assertNotEqual(updated.pkgver, "0.0.20261225.1")
            self.assertEqual(updated.archive_sha256, hashlib.sha256(current_bytes[0]).hexdigest())

    def test_delete_factory_reset_selection_warning_and_self_host_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            cfg.repo_dir.mkdir(parents=True)
            store = StateStore(cfg)
            store.upsert(_make_state("demo", "1.0.0"))
            pkg = _make_minimal_pkg_zst(cfg.repo_dir / "demo-bin-1.0.0-1-x86_64.pkg.tar.zst", "demo-bin", "1.0.0")
            repo_db = cfg.repo_dir / "myapps.db.tar.gz"
            run_repo_add(repo_db, pkg, use_sudo=False)

            excl_a = FootprintItem("path", str(root / "home" / ".config" / "demo"), "demo cfg", 10, ())
            excl_b = FootprintItem("keyring", "/item/1", "Demo Key", None, ())
            shared_item = FootprintItem("path", str(root / "home" / ".gemini" / "shared"), "shared", 20, ("OtherApp",))

            removed_pkgs: list[str] = []
            reset_selected: list[str] = []
            sync_calls: list[str] = []

            deps = WorkflowDeps(
                config=cfg,
                state_store=store,
                pacman_remove_fn=lambda name: removed_pkgs.append(name),
                sync_repo_fn=lambda: sync_calls.append("sync"),
                proc_scan_fn=_no_procs,
                discover_footprint_fn=lambda batch, rem: FootprintDiscoveryResult(
                    exclusive=(excl_a, excl_b),
                    shared=(shared_item,),
                    keyring_warning="Collection locked",
                ),
                execute_reset_fn=lambda items: (
                    reset_selected.extend(i.target for i in items),
                    FactoryResetReport(
                        deleted_paths=tuple(i.target for i in items if i.kind == "path"),
                        purged_keyring=(),
                        failed=(),
                    ),
                )[1],
                home=root / "home",
            )
            prompter = FakePrompter(confirm_answers=[True], select_many_indices=[[0]])
            rc = workflow_delete(["demo"], deps=deps, prompter=prompter, data_mode="wipe", auto_yes=False)
            self.assertEqual(rc, 0)
            self.assertEqual(removed_pkgs, ["demo-bin"])
            self.assertEqual(reset_selected, [excl_a.target])  # User deselected excl_b!
            self.assertTrue(any("locked" in msg.lower() for level, msg in prompter.messages if level == "warn"))
            self.assertFalse(pkg.exists())
            self.assertNotIn("demo-bin", read_repo_db(repo_db))
            self.assertIsNone(store.get("demo"))
            self.assertEqual(sync_calls, ["sync"])

    def test_hook_remove_silent_on_unrelated_and_cleans_tracked_without_pacman(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            cfg.repo_dir.mkdir(parents=True)
            store = StateStore(cfg)
            store.upsert(_make_state("demo", "1.0.0"))
            pkg = _make_minimal_pkg_zst(cfg.repo_dir / "demo-bin-1.0.0-1-x86_64.pkg.tar.zst", "demo-bin", "1.0.0")
            repo_db = cfg.repo_dir / "myapps.db.tar.gz"
            run_repo_add(repo_db, pkg, use_sudo=False)

            pacman_called = []
            repo_removed = []
            deps = WorkflowDeps(
                config=cfg,
                state_store=store,
                pacman_remove_fn=lambda name: pacman_called.append(name),
                repo_remove_fn=lambda db, name: repo_removed.append((db, name)),
                home=root / "home",
            )

            out = io.StringIO()
            err = io.StringIO()
            rc_unrelated = workflow_hook_remove(
                ["foo-aur-bin", "yay-bin"],
                deps=deps,
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc_unrelated, 0)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "")
            self.assertEqual(pacman_called, [])
            self.assertEqual(repo_removed, [])
            self.assertIsNotNone(store.get("demo"))

            rc_tracked = workflow_hook_remove(["demo-bin"], deps=deps, stdout=out, stderr=err)
            self.assertEqual(rc_tracked, 0)
            self.assertEqual(pacman_called, [])
            self.assertEqual(repo_removed, [(repo_db, "demo-bin")])
            self.assertFalse(pkg.exists())
            self.assertIsNone(store.get("demo"))

    def test_sync_db_list_and_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            cfg.repo_dir.mkdir(parents=True)
            cfg.config_dir.mkdir(parents=True)
            (cfg.config_dir / "sources.conf").write_text("legacy|https://example.com/legacy|legacy|Legacy||tar.gz\n", encoding="utf-8")
            store = StateStore(cfg)

            ghost_pkg = _make_minimal_pkg_zst(cfg.repo_dir / "ghost-bin-1.0.0-1-x86_64.pkg.tar.zst", "ghost-bin", "1.0.0")
            repo_db = cfg.repo_dir / "myapps.db.tar.gz"
            run_repo_add(repo_db, ghost_pkg, use_sudo=False)
            ghost_pkg.unlink()  # Now ghost-bin is in DB but missing on disk!

            sync_calls: list[str] = []
            deps = WorkflowDeps(
                config=cfg,
                state_store=store,
                sync_repo_fn=lambda: sync_calls.append("sync"),
                check_deps_fn=lambda: None,
                home=root / "home",
            )
            prompter = FakePrompter()
            self.assertEqual(workflow_init(deps=deps, prompter=prompter), 0)
            self.assertIsNotNone(store.get("legacy"))

            self.assertEqual(workflow_list(deps=deps, prompter=prompter), 0)
            self.assertTrue(any("legacy" in row[0] for _title, rows in prompter.tables for row in rows))

            self.assertEqual(workflow_sync_db(deps=deps, prompter=prompter), 0)
            self.assertNotIn("ghost-bin", read_repo_db(repo_db))
            self.assertEqual(sync_calls, ["sync"])


if __name__ == "__main__":
    unittest.main()
