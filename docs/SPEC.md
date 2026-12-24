# Spec: PKGAPPS v2 (Modular Python 3 Refactor & Hardening)

## Objective
Replace the two monolithic Bash scripts (`pkgapps`, 4,407 lines, and `install.sh`, 1,231 lines) with a secure, modular, deterministic, and thoroughly tested Python 3 package (plus a hardened minimal Bash installer) that downloads, inspects, packages into a local Pacman repository (default `[myapps]` in `/var/cache/myapps`), installs, updates, and uninstalls precompiled Linux archives (`.tar.gz`, `.tgz`, `.tar.xz`, `.txz`, `.tar.zst`, `.tar.bz2`, `.tbz2`) and `.AppImage` files under `/opt/<slug>`.

This rewrite addresses all 15 findings from the technical audit:
1. Wrong executable selection after upstream renames (Antigravity 2.42+ `antigravity-app` vs `resources/bin/language_server`, Java/JetBrains `bin/idea.sh` vs `jre/bin/java`).
2. Command injection (RCE) in generated `PKGBUILD` and config files.
3. Executing untrusted `.AppImage` binaries before user confirmation and broken `unsquashfs` fallback without `-offset`.
4. Path traversal / unvalidated `sudo rm -rf` in `Delete`/`install.sh` and over-broad Factory Reset deleting `~/.gemini/config` when non-PKGAPPS sibling packages are installed.
5. Tar-slip / symlink escape on extraction and blind `chmod 4755` SUID on `chrome-sandbox`.
6. Non-deterministic/random icons on install and update (body SVG scraping picking `canva.svg`, unranked `find` picking `extensions/*/icon.png`, no persistence of approved icons).
7. Broken download resolution (GitHub prerelease-only 404, `"source"` substring filtering out legitimate apps, JS scan capped at 5 scripts, discarded `Content-Disposition`, hardcoded Antigravity URLs polluting unrelated sites, `.AppImage` overriding `.tar.gz` during updates).
8. Version truncation (4-part JetBrains builds), ALPM-incompatible prerelease normalization (`1.0_beta1 > 1.0`), and non-monotonic SHA-256 fallback versions.
9. Non-atomic updates, `|| true` disabling `set -e`, stale `/var/lib/pacman/sync/myapps.db` phantom entries, and global `pacman -Sy` violating Arch policy.
10. Incomplete FreeDesktop `.desktop` generation (`MimeType`, `Exec` quoting, `TryExec`, `Icon=<slug>`, single main category) and AppImage symlink breaking `AppRun`.
11. Unenforced HTTPS, non-atomic binary overwrite in `install.sh`, intrusive `sudo()` shell function overrides, and direct `sed -i` edits of `/var/lib/pacman/local/*/files`.
12. Monolithic coupling, duplicated logic, 141 `2>/dev/null` suppressions, no logging/`--debug`, no dependency pre-flight, and zero automated tests.
13. CLI parsing bugs (`-fr foo` / `-k foo` triggering `install`), unescaped `|` delimiters and regex `sed` in `sources.conf`, `printf '%b'` corrupting `%`, leaked temp files/curl PIDs.
14. Noisy `myapps-cleanup.hook` (`Target = *-bin`) emitting blank lines/cursor codes during unrelated AUR removals.
15. TUI rendering bugs (`echo -e` in `strip_ansi`, no terminal-width truncation, hardcoded `arch` in `PKGBUILD`).

## Tech Stack
- **Runtime:** Arch system Python **`/usr/bin/python3`** (verified 3.14.10; requires >= 3.12). Explicit `#!/usr/bin/python3` shebang avoids `mise`/`pyenv` shims that lack `python-dbus`.
- **Dependencies:** Python stdlib only (zero `pip` packages) + system `python-dbus` (1.5.1-1). `libsecret` is dropped from `REQUIRED_PKGS`.
- **System tools (controlled subprocesses, `shell=False`):** `makepkg`, `repo-add`, `repo-remove`, `pacman`, `vercmp`, `unsquashfs`, `desktop-file-validate`, `gtk-update-icon-cache`, `update-desktop-database`, `chafa`, `rsvg-convert`, `magick`, `runuser`.
- **Testing:** `/usr/bin/python3 -m unittest` (stdlib).

## Commands
```bash
# Full test suite (offline, stdlib unittest)
PYTHONPATH=src /usr/bin/python3 -m unittest discover -s tests -v

# Focused single test module (TDD RED/GREEN)
PYTHONPATH=src /usr/bin/python3 -m unittest tests.test_versioning -v

# Syntax / bytecode check
/usr/bin/python3 -m compileall -q src tests && bash -n install.sh

# Local run without installing to /usr/local
PYTHONPATH=src /usr/bin/python3 -m pkgapps --help
```

## Project Structure
```text
PKGAPPS/
├── bin/pkgapps                 # Executable entrypoint (#!/usr/bin/python3)
├── src/pkgapps/                # Modular Python package (10 capability modules)
│   ├── __init__.py
│   ├── __main__.py
│   ├── models.py
│   ├── errors.py
│   ├── config.py
│   ├── logging_util.py
│   ├── validation.py
│   ├── state.py
│   ├── versioning.py
│   ├── net.py
│   ├── providers/
│   │   ├── __init__.py
│   │   ├── github.py
│   │   ├── gitlab.py
│   │   ├── forgejo.py
│   │   ├── jetbrains.py
│   │   └── html_crawler.py
│   ├── asar.py
│   ├── extract.py
│   ├── detect_binary.py
│   ├── detect_icon.py
│   ├── desktop.py
│   ├── pkgbuild.py
│   ├── pacman.py
│   ├── repo.py
│   ├── procs.py
│   ├── keyring.py
│   ├── footprint.py
│   ├── workflows.py
│   ├── cli.py
│   └── tui.py
├── completions/                # Bash, Zsh, Fish completions reading state.json
├── docs/                       # CAPABILITY-MAP.md, SPEC.md, decisions/ADR-*.md
├── tasks/                      # plan.md, todo.md
├── tests/                      # Unit, integration, and fixture-based tests
├── install.sh                  # Minimal hardened Bash installer/migrator/uninstaller
└── README.md
```

## Code Style
Typed Python 3.12+ (`from __future__ import annotations`), frozen dataclasses for contracts, single-responsibility modules, explicit errors (`PkgappsError` subclasses), `subprocess.run(argv, shell=False, check=False)`, zero silent `except Exception: pass`:

```python
from __future__ import annotations
import shlex

from pkgapps.errors import ValidationError


def quote_bash_literal(value: str) -> str:
    """Escape untrusted strings safely for PKGBUILD emission."""
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValidationError("INVALID_CHAR", f"Control character in PKGBUILD field: {value!r}")
    return shlex.quote(value)
```

## Contracts & Subsystem Rules

### State Store (`~/.config/<repo>/state.json`, `schema_version: 1`)
- Written atomically (same-dir temp file + `flush` + `os.fsync` + `os.replace`) under `fcntl.flock` (`state.lock`).
- Fields per app: `slug`, `orig_slug`, `pretty_name`, `source_url`, `resolved_url`, `pkg_format`, `arch`, `pkgver`, `pkgrel`, `rel_bin`, `icon_path`, `icon_source`, `icon_pinned`, `http_etag`, `http_last_modified`, `http_content_length`, `archive_sha256`, `allow_http`, `suid_sandbox`, `installed_at`, `updated_at`.
- Idempotent migration from legacy `sources.conf`: backs up to `sources.conf.bak` (without overwriting existing `.bak`), copies any existing local icon file into `~/.config/<repo>/icons/<slug>.<ext>`, rescues missing icons from `/usr/share/pixmaps` or `/usr/share/icons/hicolor`, and populates `pkgver`/`rel_bin` from installed Pacman/symlink state.

### Error Hierarchy (`pkgapps.errors`)
Base `PkgappsError(code, message, details=None, recoverable=False)` with subclasses: `ValidationError`, `DependencyError`, `NetworkError`, `ExtractionError`, `DetectionError`, `PackagingError`, `StateLockError`, `UserCancelledError`.

### UI Boundary (`Prompter` Protocol)
`workflows.py` emits no ANSI codes and never reads `/dev/tty`. All interaction flows through a `Prompter` protocol implemented by `InteractiveTuiPrompter`, `NonInteractivePrompter`, and `FakePrompter` (tests).

### Download Resolution & Versioning
- HTTPS only by default; `http://` and HTTPS->HTTP redirects rejected unless `--allow-http` is explicitly set.
- `probe()` tries `HEAD` and falls back to streaming `GET` with `Range: bytes=0-0` (reading at most 1 byte and closing immediately so servers ignoring `Range` never download full archives).
- `Content-Disposition` filename (including RFC 5987 `filename*`) is sanitized to basename and propagated for format/version/name detection.
- Providers: direct URL, GitHub Releases API (paginated, prerelease fallback when no stable Linux asset exists, tag URLs, optional `GITHUB_TOKEN`, never filtering legitimate app names containing `"source"`, ignoring markdown body links), GitLab Releases API, Forgejo/Codeberg/Gitea Releases API, JetBrains Data Services API (with `checksumLink`), and HTML/SPA/JS `HTMLParser` crawler (up to 20 prioritized scripts, normalized `www.`/`apex` subpages, zero hardcoded vendor URL hacks).
- Update matching filters by `(arch, pkg_format)` before slug tie-breaking so `.AppImage` never replaces `.tar.gz`.
- Version extraction preserves 4+ numeric segments (`3.10.1.90348`); prerelease normalization emits separator-free ALPM forms (`1.0beta1 < 1.0`, `1.0rc2 < 1.0`) verified with real `vercmp(8)`; fallback versions are monotonic (`0.0.YYYYMMDD.<rev>`).

### Extraction, Binary & Icon Detection
- Tar extraction pre-validates every `TarInfo` (rejects absolute paths, `..`, devices/FIFOs, escaping symlinks/hardlinks, strips SUID/SGID bits) and uses `filter="data"`.
- AppImage Type 2 extraction reads the ELF header (`e_shoff + e_shnum * e_shentsize`), locates the `hsqs` SquashFS offset, and invokes `unsquashfs -offset` without ever executing the AppImage.
- Binary scoring evaluates `basename`, relative depth, `.desktop` `Exec=`, `AppRun`, and `package.json`/`product.json`, excluding `resources/bin/`, `jre/`, `jdk/`, `libexec/`, `node_modules/`, `language_server`, `chrome-sandbox`, `*crashpad*`, `*helper*`, `*.so*`. Structural `rel_bin` changes during `Update` prompt in interactive mode (when confidence < `HIGH`) and fail that package cleanly (exit != 0) in unattended mode.
- Icon scoring pins approved icons under `~/.config/<repo>/icons/<slug>.<ext>` and reuses them on update unless `--refresh-icon` is passed; inspects `.desktop` `Icon=`, `.DirIcon`, package assets excluding `extensions/`/`plugins/`/`themes/`/`node_modules/`, `resources/app.asar` (`icon.png`/`icon.ico`), and structured web metadata (`<link rel="icon">`, `apple-touch-icon`, `manifest.json`) instead of body SVG scraping. Magic-byte validation rejects spoofed extensions.

### Packaging, Two-Phase Transaction & Repo-Only Sync
- `.desktop` preserves `MimeType`, `Terminal`, `StartupWMClass`; uses `Exec=/usr/bin/<slug> %U`, `TryExec=/usr/bin/<slug>`, `Icon=<slug>`, and a single valid main FreeDesktop category; validated by `desktop-file-validate`.
- AppImages install a wrapper script at `/usr/bin/<slug>` exporting `APPDIR`.
- `PKGBUILD` escapes all interpolated fields with `shlex.quote`, sets exact `arch`, and defaults `chrome-sandbox` to `0755` (only `4755` when `unprivileged_userns_clone == 0` or explicit `--suid-sandbox`, checking `! -L` and ELF magic).
- Two-phase transaction: (1) check active processes, (2) build in temp workdir, (3) `sudo pacman -U --noconfirm <staged_pkg>` BEFORE touching repo or `state.json`, (4) atomic copy into `REPO_DIR` + `repo-add -R`, (5) **repo-only sync** using a temporary pacman config extracted from `/etc/pacman.conf` preserving the real `[myapps]` block (`SigLevel`, `Server`) and `[options]` (`DBPath`, `Architecture`) so unsigned local repos are never rejected by PGP policy and global `core`/`extra`/`multilib`/`omarchy` DBs are never touched, (6) atomic `state.json` update + desktop/icon cache refresh.
- `myapps-cleanup.hook` handler (`--hook-remove`) MUST exit fast and emit zero output (no ANSI, no `tput`, no blank lines) when uninstalling unrelated AUR `*-bin` packages not tracked in `state.json`.

### Hardened Factory Reset
- Combines remaining `state.json` apps with system packages (`pacman -Qq`) and `.desktop` files as sibling apps (protecting `~/.gemini/antigravity` when Omarchy's `antigravity` is installed).
- Removes generic `VENDOR_INFRA_DIRS` (`config`, `bin`, `plugins`, `skills`, `logs`, `cache`, `state`, `data`, `sidecars`) from automatic wipe discovery.
- Uses `os.path.realpath` boundary checks against `$HOME` and protected paths.
- Separates exclusive (user-deselectable) vs shared (protected) paths and keyring items; reports D-Bus errors explicitly.

## Testing Strategy
- Offline `unittest` suite using `/usr/bin/python3` covering unit (~80%), local-boundary integration (~15%: `ThreadingHTTPServer`, real `vercmp`, real `mksquashfs`/`unsquashfs`, real `desktop-file-validate`, real `repo-add`, fake `pacman`), and CLI E2E (~5% with `FakePrompter`).
- Regression fixtures required for: Antigravity 2.42+/2.43+ (`antigravity-app` vs `language_server`), Antigravity IDE (`resources/linux/code.png` vs `extensions/`), Antigravity web HTML (`canva.svg` trap), JetBrains 4-part version, ALPM prereleases, AppImage Type 2 offset, tar-slip, PKGBUILD injection, repo-only sync config preservation, silent `HookRemove`, and Factory Reset with system sibling app.

## Boundaries
- **Always:** Validate untrusted inputs at boundaries; run `/usr/bin/python3 -m unittest discover -s tests -v`, `compileall`, and `bash -n` before every commit; use `shlex.quote` for bash/PKGBUILD output; check `realpath` before destructive filesystem ops; keep `myapps-cleanup.hook` silent on unrelated packages.
- **Ask first:** Deploy to `/usr/local`, modify `/etc/pkgapps.conf`, `/etc/pacman.conf`, `/var/cache/myapps`, or `~/.config/myapps` (strictly deferred to Task 7.3); add new system/pip dependencies; merge to `master` or push to remote.
- **Never:** Run global `pacman -Sy`; execute downloaded AppImages; set `chrome-sandbox` `4755` by default; call `subprocess(..., shell=True)`; swallow errors with `except Exception: pass`; inject `sudo()` overrides into shell RC files.

## Success Criteria
1. All unit, integration, and E2E tests pass under `/usr/bin/python3 -m unittest discover -s tests -v` with 0 failures/errors.
2. `compileall` and `bash -n install.sh` exit 0.
3. Quality gates (`/ponytail-review`, `/deslop`, `/verification-before-completion`) pass on every phase.
4. No live system path is modified until explicit user approval in Task 7.3.

## Open Questions
None — all 8 design decisions and 3 plan adjustments were approved on 2026-12-23.
