# pkgapps

`pkgapps` downloads precompiled Linux archives (`.tar.gz`, `.tgz`, `.tar.xz`, `.txz`, `.tar.zst`, `.tar.bz2`, `.tbz2`) and `.AppImage` files, builds Pacman packages into a local repository (`[myapps]` in `/var/cache/myapps`), and installs apps under `/opt/<slug>`.

Version 2 replaces the monolithic Bash scripts with a modular Python 3 package using stdlib and `python-dbus` (no `pip` packages). The installer places the library in `/usr/local/lib/pkgapps` and the launcher in `/usr/local/bin/pkgapps` with `#!/usr/bin/python3`.

## Requirements

- Arch Linux, Omarchy, or CachyOS with `pacman`
- Arch system Python (`/usr/bin/python3`, 3.12 or newer)
- Packages installed by `install.sh`: `curl`, `tar`, `base-devel`, `chafa`, `file`, `librsvg`, `imagemagick`, `xz`, `zstd`, `bzip2`, `squashfs-tools`, `python`, `python-dbus`, `desktop-file-utils`, `gtk-update-icon-cache` (`libsecret` is dropped)

## Install and Update

Run from a local checkout:

```bash
./install.sh
```

Or run non-interactively to refresh an existing installation:

```bash
./install.sh --update
```

Or download and run the installer from GitHub:

```bash
curl -fsSL https://raw.githubusercontent.com/MoisesMC2004/PKGAPPS/master/install.sh | bash
```

`install.sh` validates target paths, stages the package in a temp directory, compiles bytecode, swaps `/usr/local/lib/pkgapps` and `/usr/local/bin/pkgapps` atomically, writes a `.pkgapps-repo` marker into `REPO_DIR`, and installs shell completions that read `state.json` (with fallback to `sources.conf`).

`install.sh` does not inject a `sudo()` override into shell RC files. It removes legacy `pkgapps auto-updater` blocks from `.bashrc`, `.zshrc`, `~/.config/fish/conf.d/pkgapps.fish`, and `~/.config/fish/functions/sudo.fish`.

## Interactive TUI Controls

| Key | Action |
| :--- | :--- |
| `Left` / `Right` or `h` / `l` | Switch buttons |
| `Up` / `Down` or `k` / `j` | Move cursor in lists |
| `Space` | Toggle item selection |
| `a` | Toggle Select All / Deselect All |
| `Enter` | Confirm selection |
| `q` / `Esc` | Cancel or quit |
| `i`, `u`, `d`, `v`, `?`, `q` | Home shortcuts (Install, Update, Delete, List, Help, Quit) |

## CLI Reference

| Command / Flag | Description |
| :--- | :--- |
| `pkgapps` | Open the interactive Home TUI |
| `pkgapps -i <URL\|file> [...]`<br>`pkgapps --install [URL\|file...]` | Install package(s) from download pages, direct links, or local archives |
| `pkgapps -u [app...]`<br>`pkgapps --update [app...]` | Check and update tracked apps |
| `pkgapps -d [app...]`<br>`pkgapps --delete`, `-r`, `--remove` | Uninstall tracked app(s) |
| `-k`, `--keep`, `--keep-data`, `-kd`, `-dk` | Delete app while keeping `$HOME` user data (implies delete when passed alone) |
| `-p`, `--purge`, `--reset`, `--factory-reset`, `--wipe`, `-fr`, `-dp`, `-pd` | Delete app with hardened Factory Reset (implies delete when passed alone) |
| `-a`, `--all` | Select all tracked apps |
| `-y`, `--yes`, `--noconfirm` | Skip interactive confirmations |
| `pkgapps -l`, `--list` | List tracked apps, versions, formats, and sources |
| `pkgapps --init` | Verify required binaries and migrate legacy `sources.conf` to `state.json` |
| `pkgapps --sync-db`, `--sync-repo` | Remove ghost entries from `<repo>.db.tar.gz` and sync only `[<repo>]` |
| `pkgapps --hook-upgrade` | Unattended Omarchy post-update upgrade run |
| `pkgapps --hook-remove` | Silent ALPM post-remove hook reading package names on stdin |
| `pkgapps --uninstall-all` | Uninstall all tracked apps |
| `--refresh-icon` | Re-detect the icon instead of reusing the pinned copy |
| `--force-check` | Re-inspect remote or unversioned artifacts |
| `--allow-http` | Allow plain `http://` URLs and HTTPS-to-HTTP redirects |
| `--suid-sandbox` | Apply mode `4755` to verified non-symlink ELF `chrome-sandbox` binaries |
| `--debug` | Print debug logs to stderr and the rotating log file |
| `--verbose` | Print info logs to stderr |
| `pkgapps -h`, `--help` | Show CLI usage |

Combined short flags work: `-iy`, `-ua`, `-uy`, `-uay`.

### Examples

```bash
# Install from a web page, GitHub/GitLab/Forgejo/JetBrains release, or local file
pkgapps -i https://code.visualstudio.com
pkgapps -i ~/Downloads/Obsidian.AppImage

# Update all tracked apps without prompts
pkgapps -uay

# Force re-check of an unversioned URL and re-detect its icon
pkgapps -u --force-check --refresh-icon demo

# Uninstall while keeping configs
pkgapps -k code-bin

# Uninstall with Factory Reset review
pkgapps -fr antigravity-ide-bin

# Reconcile local repo database and sync only [myapps]
pkgapps --sync-db
```

## Security and Packaging Behavior

- **HTTPS enforcement:** Plain `http://` requests and HTTPS-to-HTTP redirects fail unless you pass `--allow-http`.
- **Safe extraction:** Tar extraction validates every member against path traversal, absolute paths, devices, FIFOs, and escaping symlinks or hardlinks, then strips SUID/SGID bits. AppImage Type 2 extraction parses the ELF header to locate the `hsqs` SquashFS offset and calls `unsquashfs -offset` without executing the AppImage.
- **Deterministic binary and icon detection:** Binary selection validates ELF executables (`ET_EXEC` or `ET_DYN` with `PT_INTERP`) and shebang scripts while excluding helpers such as `resources/bin/language_server`, `jre/bin/java`, and `chrome-sandbox`. Structural `rel_bin` changes during `update` prompt in interactive mode and fail that package in unattended mode. Icon selection validates magic bytes, checks `.DirIcon`, `.desktop`, `resources/linux/`, and `app.asar`, uses only `<head>` web metadata as fallback, and pins approved icons under `~/.config/<repo>/icons/`.
- **Hardened `PKGBUILD` and `chrome-sandbox`:** All interpolated fields use `shlex.quote`. `chrome-sandbox` installs with mode `0755` by default. Mode `4755` applies only when `kernel.unprivileged_userns_clone` equals `0` or when you pass `--suid-sandbox`, after checking `[ ! -L ]` and ELF magic `7f454c46`.
- **Two-phase transactions and repo-only sync:** Updates run `pacman -U` on the staged `.pkg.tar.zst` before touching `REPO_DIR`, `<repo>.db.tar.gz`, or `state.json`. `--sync-db` generates a temporary Pacman config from `/etc/pacman.conf` keeping only `[options]` (`DBPath`, `Architecture`) and the real `[<repo>]` block (`SigLevel`, `Server`) so official repos are not refreshed with a global `pacman -Sy`.
- **Hardened Factory Reset:** Discovers sibling apps from `state.json`, `pacman -Qq`, and system/user `.desktop` files, excludes generic vendor folders (`config`, `bin`, `plugins`, `skills`, `logs`, `cache`, `state`, `data`), checks `realpath` containment inside `$HOME`, reports D-Bus keyring warnings explicitly, and lets you deselect individual exclusive items.
- **State and logs:** App metadata lives in `~/.config/<repo>/state.json` under `fcntl.flock` with automatic one-time migration from `sources.conf` (saving `sources.conf.bak`). Rotating logs write to `~/.local/state/pkgapps/pkgapps.log`.
