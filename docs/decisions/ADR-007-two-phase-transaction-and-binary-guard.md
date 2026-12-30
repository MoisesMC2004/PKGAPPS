# ADR-007: Two-phase packaging transaction and structural binary-change guard

## Status
Accepted

## Date
2026-12-23

## Context
Legacy `build_and_install_single` deleted the previous `.pkg.tar.zst`, ran `repo-add`, mutated `sources.conf`, and only then called `sudo pacman -U`. Calling it with `|| true` also disabled `set -e` across the entire function, masking failed builds as green successes. When Antigravity 2.42.0 renamed its executable to `antigravity-app`, PKGAPPS silently packaged `resources/bin/language_server` instead.

## Decision
Execute installs/updates as a two-phase transaction:
1. Build and validate in a temp workdir; check active processes before replacing an installed app.
2. Check if `rel_bin` changed vs `state.json`: in interactive mode warn and request confirmation when confidence < `HIGH`; in unattended mode fail only that package with exit code != 0.
3. Run `sudo pacman -U --noconfirm <staged_pkg>` BEFORE mutating `REPO_DIR`, `REPO_DB`, or `state.json`. Only on success promote atomically to `REPO_DIR`, run `repo-add -R`, execute repo-only sync (ADR-006), and write `state.json`.
4. Never mask per-package failures with `|| true`; aggregate exact updated/failed counts and return non-zero if any failed.

## Alternatives Considered

### Repo-first write then `pacman -U`
- Pros: Package already in cache if `pacman -U` fails.
- Cons: Leaves `REPO_DIR`, `REPO_DB`, and `state.json` claiming the new version even after a file-conflict failure (observed on 2026-12-18).
- Rejected: Breaks rollback integrity.

## Consequences
- Failed `pacman -U` transactions leave the local repo and `state.json` untouched.
- Upstream binary renames can no longer silently break apps in unattended updates.
