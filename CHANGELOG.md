# Changelog

## v2.0.0 - 2026-12-25

### Changed
- Replaced the monolithic Bash scripts (`pkgapps`, 4,407 lines) with a modular Python 3 package under `src/pkgapps/` using stdlib and `python-dbus` (no `pip` packages).
- Installed the runtime to `/usr/local/lib/pkgapps` with launcher `/usr/local/bin/pkgapps` using explicit `#!/usr/bin/python3` to avoid `mise`/`pyenv` Python shims lacking `dbus`.
- Migrated `~/.config/<repo>/sources.conf` automatically to lock-safe atomic `~/.config/<repo>/state.json` (`schema_version: 1`) while saving `sources.conf.bak`.
- Removed the `sudo()` shell function override from `install.sh` and added idempotent cleanup for legacy blocks in `.bashrc`, `.zshrc`, `~/.config/fish/conf.d/pkgapps.fish`, and `~/.config/fish/functions/sudo.fish`.
- Dropped `libsecret` from `REQUIRED_PKGS`.
- Updated Bash, Zsh, and Fish completions to read `state.json` (with `sources.conf` fallback) and include all v2 flags.
- Updated `install.sh` to deploy local or remote tarballs via staging and atomic swap, require `.pkgapps-repo` before deleting `REPO_DIR`, use `id -gn`, and stop mutating `/var/lib/pacman/local/*/files`.

### Fixed
- **Binary detection:** Fixed Antigravity 2.42+/2.43+ selecting `resources/bin/language_server` instead of `antigravity-app`, and JetBrains selecting `jre/bin/java` instead of `bin/idea.sh`. Added structural `rel_bin` change guards for updates.
- **Icon detection and persistence:** Stopped body SVG scraping (such as `canva.svg`) and unranked extension icon selection. Added magic-byte validation, `app.asar` and `resources/linux/` priority, `<head>`-only web metadata fallback, multi-frame `.ico` conversion, and local pinning under `~/.config/<repo>/icons/` (`--refresh-icon` to re-detect).
- **Download resolution:** Added paginated GitHub Releases (with prerelease fallback and `GITHUB_TOKEN`), GitLab, Forgejo/Codeberg/Gitea, JetBrains Data Services, and a `HTMLParser` crawler scanning more than 5 JS bundles while honoring `Content-Disposition`, `ETag`, `Content-Length`, and archive `sha256` (`--force-check`).
- **Versioning:** Preserved 4+ digit versions (JetBrains), normalized prereleases to `alpm-pkgver(7)` forms verified by real `vercmp(8)`, and made fallback versions monotonic (`0.0.YYYYMMDD.N`).
- **Transactions and repo sync:** Implemented two-phase transactions (`pacman -U` before promoting to `REPO_DIR`, DB, and `state.json`) with orphan cleanup if `repo-add` fails, exact `.PKGINFO` matching (`code-bin` vs `code-bin-insiders-bin`), direct `*.db.tar.gz` reading, and repo-only sync inheriting real `[myapps]` settings from `/etc/pacman.conf` (`--sync-db`).
- **CLI and hooks:** Fixed `-fr <app>` and `-k <app>` without `-d` resolving to `install` instead of `delete`, rejected conflicting flags, added `--debug`/`--verbose` rotating logging, supported iconless apps and `Terminal=true` desktop entries (`0` errors, `0` hints in `desktop-file-validate`), and made `--hook-remove` silent on unrelated AUR `*-bin` removals.
- **TUI:** Fixed ANSI stripping, Unicode/emoji visual width truncation to terminal width, and `isatty()` / `PKGAPPS_NO_TTY=1` guards for cursor sequences.

### Security
- Enforced HTTPS by default (including redirects) with explicit `--allow-http` opt-in.
- Added pre-extraction tar validation against traversal, absolute paths, devices, FIFOs, escaping symlinks/hardlinks, and SUID/SGID bits.
- Replaced AppImage execution (`--appimage-extract`) with ELF header offset parsing and `unsquashfs -offset`, with a bounded superblock-validated scan only when `e_shoff == 0`.
- Escaped all interpolated `PKGBUILD` fields with `shlex.quote` and rejected control characters.
- Defaulted `chrome-sandbox` permissions to `0755`, enabling `4755` only when `kernel.unprivileged_userns_clone == 0` or `--suid-sandbox` is passed after checking `[ ! -L ]` and ELF magic `7f454c46`.
- Hardened Factory Reset with system sibling detection (`pacman -Qq` and system/user `.desktop` files), removal of generic vendor infra directories and content scraping, `realpath` containment checks, explicit D-Bus keyring warnings, and per-item selection.
- Added `/proc` ancestor self-hosting checks to refuse terminating an app hosting the active `pkgapps` session.
