# Capability Map: PKGAPPS v2 (Python 3 Modular Refactor)

| Module id | Python Package / Files | Responsibility | Depends on |
|---|---|---|---|
| `core-types` | `pkgapps.models`, `pkgapps.errors`, `pkgapps.config`, `pkgapps.logging_util`, `pkgapps.validation` | Immutable dataclasses, error hierarchy, safe `/etc/pkgapps.conf` loader, dependency pre-flight, rotating file logger, strict slug/URL/path validation | — |
| `state-store` | `pkgapps.state` | Atomic `state.json` persistence with `fcntl.flock`, pinned icon cache `~/.config/<repo>/icons/`, idempotent migration from `sources.conf` (saving `sources.conf.bak`) | `core-types` |
| `versioning` | `pkgapps.versioning` | Multi-segment version extraction (4+ digits), `alpm-pkgver(7)` / `vercmp(8)` prerelease normalization (`1.0beta1 < 1.0`), `vercmp` wrapper, monotonic fallback versions | `core-types` |
| `net-resolver` | `pkgapps.net`, `pkgapps.providers.*` | Secure HTTPS client (blocks `http://` unless `--allow-http`), redirect downgrade guard, `Content-Disposition`/`ETag`/`Content-Length`, GitHub/GitLab/Forgejo/JetBrains APIs, HTML/SPA/JS DOM crawler | `core-types`, `versioning` |
| `archive-inspect` | `pkgapps.asar`, `pkgapps.extract`, `pkgapps.detect_binary`, `pkgapps.detect_icon` | Safe tar extraction (anti tar-slip/symlink), AppImage Type 2 ELF offset + `unsquashfs` (never executes AppImage), shared ASAR reader, deterministic binary and icon scoring | `core-types`, `versioning` |
| `packaging-repo` | `pkgapps.desktop`, `pkgapps.pkgbuild`, `pkgapps.pacman`, `pkgapps.repo` | FreeDesktop `.desktop` generation + `desktop-file-validate`, AppImage `AppRun` wrapper, escaped `PKGBUILD` + `chrome-sandbox` `0755` policy, 2-phase transaction with rollback, direct `*.db.tar.gz` reader, `[myapps]`-only sync | `core-types`, `versioning`, `state-store` |
| `footprint-guard` | `pkgapps.procs`, `pkgapps.keyring`, `pkgapps.footprint` | `/proc` active-process & self-hosting guard, D-Bus Secret Service client with explicit diagnostics, hardened Factory Reset aware of system/non-pkgapps sibling apps via `pacman -Qq` + `.desktop` | `core-types`, `archive-inspect` |
| `workflows` | `pkgapps.workflows` | Pure orchestration of `Install`, `Update` (with binary-change guard), `Delete`, `List`, `Init`, `HookRemove` (silent on unrelated `*-bin`), `SyncDb` decoupled via `Prompter` protocol | `state-store`, `net-resolver`, `archive-inspect`, `packaging-repo`, `footprint-guard` |
| `cli-tui` | `pkgapps.cli`, `pkgapps.tui`, `bin/pkgapps` | Backward-compatible CLI parser (`argparse`), Omarchy TrueColor TUI + multiselect + Chafa preview (terminal-width safe, TTY-guarded cursor sequences) | `core-types`, `workflows` |
| `installer-ops` | `install.sh`, `completions/*` | Hardened Bash bootstrapper deploying `/usr/local/lib/pkgapps/` + `/usr/local/bin/pkgapps`, cleaning legacy `sudo()` overrides, dropping `libsecret`, avoiding `/var/lib/pacman/local/*/files` mutation | `cli-tui` |

**Build order (acyclic DAG):**
`core-types` → (`state-store`, `versioning`) → (`net-resolver`, `archive-inspect`, `footprint-guard`) → `packaging-repo` → `workflows` → `cli-tui` → `installer-ops`
