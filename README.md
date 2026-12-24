# 📦 pkgapps

Universal precompiled archive (`.tar.gz`, `.tgz`, `.tar.xz`, `.txz`, `.tar.zst`, `.tar.bz2`, `.tbz2`) and `.AppImage` package manager for **Arch Linux**, **Omarchy**, and **CachyOS**, featuring an **Omarchy-inspired TrueColor TUI**.

`pkgapps` crawls download pages, resolves dynamic redirects, harvests and previews application icons directly in your terminal via **Chafa** (with native **Sixel** support for `foot` and **Kitty** graphics protocol for `kitty`/`ghostty`), builds native `*-bin.pkg.tar.zst` packages into your own local Pacman repository, and provides an ecosystem-aware **Factory Reset** uninstaller.

## ✨ Key Features

- **Omarchy-Style Interactive TUI:** Launch `pkgapps` with no arguments for a clean dashboard (`[Install]`, `[Update]`, `[Delete]`, `[Quit]`) and real-time name/icon customization.
- **Multi-Select Batch Workflows (`[Space]` & `[a]`):** Select individual apps with `Space` or toggle all apps with `a` when installing updates or uninstalling packages.
- **Standalone Updates (No Forced Full-System Upgrade):** Update only your `pkgapps` applications directly (`pacman -U`) without triggering partial upgrades or forcing a full `pacman -Syu`.
- **Automatic System Integration:** Seamlessly hooks into `sudo pacman -Syu` (Bash, Zsh, Fish) and Omarchy 4+ (`~/.config/omarchy/hooks/post-update.d/pkgapps`), plus shell tab-completions.
- **Smart Ecosystem-Aware Factory Reset:** Inspects `.desktop`, `product.json`, `package.json`, Electron `app.asar` bundles, bundled extensions, `$HOME` vendor directories, `/proc` active processes, and **Linux Secret Service / Keyring** credentials—automatically protecting shared data when a sibling app from the same family remains installed.

## 🚀 One-Line Automated Setup

To install, update, customize/migrate paths, or uninstall `pkgapps`:

```bash
curl -fsSL https://raw.githubusercontent.com/MoisesMC2004/PKGAPPS/master/install.sh | bash
```

## ⌨️ Interactive TUI Controls

| Key | Action |
| :--- | :--- |
| `←` / `→` or `h` / `l` | Navigate horizontal action buttons |
| `↑` / `↓` or `k` / `j` | Move cursor in multi-select application lists |
| `Space` | Toggle selection (`[✓]` / `[ ]`) on the highlighted app |
| `a` | Toggle **Select All / Deselect All** |
| `Enter` | Confirm current button or batch selection |
| `q` / `Esc` | Cancel / Go back / Quit |

## 🛠️ CLI Reference & Flags

| Command / Flag | Description |
| :--- | :--- |
| `pkgapps` | Open the interactive Home TUI (`[Install]`, `[Update]`, `[Delete]`, `[Quit]`) |
| `pkgapps -i <URL\|file>`<br>`pkgapps --install [URL\|file]` | Install from a webpage URL, direct link, or local archive/AppImage (passing `<URL\|file>` directly without `-i` also works; `-i` alone opens the URL prompt) |
| `pkgapps -u [app...]`<br>`pkgapps --update` | Check tracked apps in parallel; with no args opens the multi-select menu of available updates, or pass app names / `-a` (`--all`) to update directly |
| `pkgapps -d [app...]`<br>`pkgapps --delete` *(alias `-r`)* | Uninstall managed app(s); with no app names opens the multi-select `[Delete]` menu |
| `-k`, `--keep`, `-kd` | Modifier for `-d`: uninstall app(s) while keeping user data in `$HOME` |
| `-p`, `--purge`, `--factory-reset`, `-fr` | Modifier for `-d`: perform a full **Factory Reset** (wipe configs, caches & Keyring tokens) |
| `-a`, `--all` | Modifier for `-u` / `-d`: select all applicable tracked applications |
| `-y`, `--yes` | Skip interactive confirmation prompts (active-process safety check always remains enforced) |
| `pkgapps -l`, `--list` | Display table of all tracked applications, versions, formats, and sources |
| `pkgapps -h`, `--help` | Display the full CLI usage and flag reference table |

### Quick Examples

```bash
# Open interactive menu
pkgapps

# Install from an official download page or local file
pkgapps -i https://code.visualstudio.com
pkgapps -i ~/Downloads/Obsidian.AppImage

# Interactively pick & install available app updates
pkgapps -u

# Update all tracked pkgapps with available updates automatically
pkgapps -u -a -y

# Open multi-select uninstaller menu
pkgapps -d

# Uninstall an app keeping user configs/sessions
pkgapps -d -k code-bin

# Uninstall an app with full Factory Reset (wipe configs, caches & Keyring)
pkgapps -d -fr antigravity-ide-bin
```
