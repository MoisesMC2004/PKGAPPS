# PKGAPPS v2 Refactor — Task Checklist

## Paso 0: Backup, Worktree & Baseline Docs
- [x] Task 0.1: Backup uncommitted working tree to `backup/pre-refactor-bash`, ignore `.worktrees/` & `.superpowers/`, create `.worktrees/refactor-v2` on `refactor/python-modular-v2`, add `.gitignore`
- [x] Task 0.2: Commit `docs/CAPABILITY-MAP.md`, `docs/SPEC.md`, `docs/decisions/ADR-001..008.md`, `tasks/plan.md`, `tasks/todo.md`

## Fase 1: Core Types, Atomic State & Versioning
- [x] Task 1.1: `core-types` (`models`, `errors`, `config`, `logging_util`, `validation`) + TDD tests
- [x] Task 1.2: `state-store` (`state.py`, `flock`, atomic write, `pin_icon`, `sources.conf` migration) + TDD tests `[parallel with 1.3]`
- [x] Task 1.3: `versioning` (`versioning.py`, 4+ digits, ALPM prereleases, `vercmp`, monotonic fallback) + TDD tests `[parallel with 1.2]`
- [x] Checkpoint 1: Full tests + `compileall` + `/ponytail-review` + `/deslop` + `/verification-before-completion`

## Fase 2: Network Client & Multi-Platform Release Resolver
- [x] Task 2.1: Secure HTTP client (`net.py`: HTTPS guard, redirect downgrade check, `Content-Disposition`, streaming Range probe, SHA-256) + TDD tests
- [x] Task 2.2: API providers (`github`, `gitlab`, `forgejo`, `jetbrains`, `providers/__init__`) + TDD tests `[parallel with 2.3]`
- [x] Task 2.3: HTML/SPA/JS crawler (`html_crawler.py`, >5 JS scripts, normalized subpages, concurrent probing) + TDD tests `[parallel with 2.2]`
- [x] Checkpoint 2: Full tests + `compileall` + `/ponytail-review` + `/deslop` + `/verification-before-completion` + `/handoff` #1

## Fase 3: Safe Extraction, Binary Detection & Icon Detection *(Block 2)*
- [x] Task 3.1: `asar.py`, `extract.py` (anti tar-slip, AppImage Type 2 ELF offset + `unsquashfs`) + TDD tests
- [x] Task 3.2: `detect_binary.py` (Antigravity 2.42+/2.43+ & JetBrains regressions) + TDD tests `[parallel with 3.3]`
- [x] Task 3.3: `detect_icon.py` (ASAR/linux/desktop priority, magic bytes, pinned icons) + TDD tests `[parallel with 3.2]`
- [x] Checkpoint 3

## Fase 4: Packaging, FreeDesktop & Atomic Repo Transactions *(Block 2)*
- [x] Task 4.1: `desktop.py`, `pkgbuild.py` (escaped fields, `chrome-sandbox` `0755`, AppImage wrapper) + TDD tests
- [x] Task 4.2: `pacman.py`, `repo.py` (direct `*.db.tar.gz`, real `[myapps]`-only sync config, 2-phase tx + rollback) + TDD tests
- [x] Checkpoint 4 + `/handoff` #2

## Fase 5: Process Guard, Keyring & Hardened Factory Reset *(Block 3)*
- [x] Task 5.1: `procs.py`, `keyring.py` + TDD tests `[parallel with 4.2]`
- [x] Task 5.2: `footprint.py` (system siblings, no `VENDOR_INFRA_DIRS`, `realpath`) + TDD tests
- [x] Checkpoint 5

## Fase 6: Workflows, CLI & Decoupled TUI *(Block 3)*
- [x] Task 6.1: `workflows.py` (`Prompter` protocol, exact failure exits, silent `HookRemove`, `SyncDb`) + TDD tests
- [x] Task 6.2: `cli.py`, `tui.py`, `bin/pkgapps` + TDD tests
- [x] Checkpoint 6 + `/handoff` #3

## Fase 7: Installer, Docs & Controlled Live Cutover *(Block 3)*
- [ ] Task 7.1: Hardened `install.sh` (atomic deploy, clean legacy `sudo()`, drop `libsecret`, strict path validation) + `completions/*` + TDD tests
- [ ] Task 7.2: Update `README.md`, `CHANGELOG.md`, retire legacy `./pkgapps`
- [ ] Task 7.3: Explicit user approval → merge, run `install.sh` update, run `pkgapps --sync-db`, read-only live checks
