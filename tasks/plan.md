# Implementation Plan: PKGAPPS v2 (Modular Python 3 Refactor)

## Overview
Refactor PKGAPPS from two monolithic Bash scripts into a modular, stdlib-only Python 3 package (`src/pkgapps/` + `bin/pkgapps` with `#!/usr/bin/python3`) plus a minimal hardened `install.sh`, executed strictly inside `.worktrees/refactor-v2` on branch `refactor/python-modular-v2` with zero host mutations until Task 7.3.

## Key Architecture Decisions
- See `docs/SPEC.md` and `docs/decisions/ADR-001..008.md`.
- Three approved adjustments locked in:
  1. Repo-only sync config (`ADR-006`) extracts real `[myapps]` (`SigLevel`, `Server`) and `[options]` (`DBPath`, `Architecture`) from `/etc/pacman.conf`.
  2. `myapps-cleanup.hook` (`--hook-remove`) exits fast and completely silent on unrelated AUR `*-bin` removals.
  3. Live deployment and host cleanup execute exclusively in Task 7.3 after explicit user approval.

## Execution Blocks & Phases

### Block 1 (Current Approved Execution)
- **Paso 0 — Backup, Worktree & Docs (Sequential)**
  - Task 0.1: Backup uncommitted working tree to `backup/pre-refactor-bash`, configure `.git/info/exclude`, create `.worktrees/refactor-v2` (`refactor/python-modular-v2`), add `.gitignore`.
  - Task 0.2: Persist `docs/CAPABILITY-MAP.md`, `docs/SPEC.md`, `docs/decisions/ADR-001..008.md`, `tasks/plan.md`, `tasks/todo.md`.
- **Fase 1 — Core, State & Versioning**
  - Task 1.1 (`core-types`): `models`, `errors`, `config`, `logging_util`, `validation` + TDD tests.
  - Task 1.2 (`state-store`, parallel with 1.3): atomic `state.json`, `flock`, `pin_icon`, `sources.conf` migration + TDD tests.
  - Task 1.3 (`versioning`, parallel with 1.2): multi-part version extraction, ALPM prerelease normalization, `vercmp` wrapper, monotonic fallback + TDD tests.
  - Checkpoint & Quality Gate 1 (`/ponytail-review`, `/deslop`, `/verification-before-completion`).
- **Fase 2 — Network Client & Multi-Platform Providers**
  - Task 2.1 (`net.py`): HTTPS-enforced client, redirect downgrade block, `Content-Disposition`, streaming `Range: bytes=0-0` probe, SHA-256 download + TDD tests.
  - Task 2.2 (`providers/{__init__,github,gitlab,forgejo,jetbrains}.py`, parallel with 2.3): API providers + `select_update_artifact` + TDD tests.
  - Task 2.3 (`providers/html_crawler.py`, parallel with 2.2): `HTMLParser` crawler, >5 JS bundle scan, normalized subpages, concurrent probing + TDD tests.
  - Checkpoint & Quality Gate 2 + `/handoff` #1 (`/tmp/pkgapps-v2-handoff-block1.md`). **STOP here pending approval for Block 2.**

### Block 2 (Pending Approval After Block 1)
- **Fase 3 — Safe Extraction, Binary Detection & Icon Detection**
  - Task 3.1: `asar.py`, `extract.py` (anti tar-slip + AppImage Type 2 ELF offset + `unsquashfs`).
  - Task 3.2 (parallel with 3.3): `detect_binary.py` (Antigravity 2.42+/2.43+ & JetBrains regressions, confidence scoring).
  - Task 3.3 (parallel with 3.2): `detect_icon.py` (ASAR/linux/desktop priority, magic bytes, pinned persistence, no `canva.svg` scrape).
  - Checkpoint & Quality Gate 3.
- **Fase 4 — Packaging, FreeDesktop & Atomic Repo Transactions**
  - Task 4.1: `desktop.py` (`desktop-file-validate` 0 errors/hints), `pkgbuild.py` (escaped fields, `chrome-sandbox` `0755`, AppImage wrapper).
  - Task 4.2: `pacman.py`, `repo.py` (direct `*.db.tar.gz` reader, real `[myapps]`-only sync config, 2-phase transaction + rollback).
  - Checkpoint & Quality Gate 4 + `/handoff` #2.

### Block 3 (Pending Approval After Block 2)
- **Fase 5 — Process Guard, Keyring & Hardened Factory Reset**
  - Task 5.1 (parallel with 4.2): `procs.py`, `keyring.py`.
  - Task 5.2: `footprint.py` (system siblings via `pacman -Qq` + `.desktop`, no `VENDOR_INFRA_DIRS`, `realpath`).
  - Checkpoint & Quality Gate 5.
- **Fase 6 — Workflows, CLI & Decoupled TUI**
  - Task 6.1: `workflows.py` (`Prompter` protocol, exact failure exit codes, silent `HookRemove`, `SyncDb`).
  - Task 6.2: `cli.py`, `tui.py`, `bin/pkgapps`.
  - Checkpoint & Quality Gate 6 + `/handoff` #3.
- **Fase 7 — Installer, Docs & Controlled Live Cutover**
  - Task 7.1: Hardened `install.sh` (atomic multi-file deploy, strip legacy `sudo()`, drop `libsecret`, strict path validation, no `/var/lib/pacman/local/*/files` `sed`) + `completions/*`.
  - Task 7.2: Update `README.md`, `CHANGELOG.md`, retire legacy `./pkgapps` monolith.
  - Task 7.3 (explicit user approval required): merge, run `install.sh` update, run `pkgapps --sync-db` to purge ghost `antigravity-bin`, read-only live checks.

## Risks and Mitigations
| Risk | Impact | Mitigation |
|---|---|---|
| Losing uncommitted legacy edits (`+3,312 / -1,042`) | High | Backed up in `backup/pre-refactor-bash` before branching worktree. |
| `python3` shadowed by `mise` missing `dbus` | High | Explicit `/usr/bin/python3` shebang and test command (ADR-001). |
| Git index lock races with parallel subagents | Medium | Subagents edit disjoint files only; coordinator runs all `git commit` calls sequentially. |
| Flaky external network in tests | Medium | 100% offline tests using local `ThreadingHTTPServer` and frozen fixtures. |
| Local repo PGP rejection on sync | High | Extract real `[myapps]` `SigLevel`/`Server` and `[options]` `DBPath`/`Architecture` from `/etc/pacman.conf` (ADR-006). |
