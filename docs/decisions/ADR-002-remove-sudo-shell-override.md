# ADR-002: Remove `sudo()` shell function override

## Status
Accepted

## Date
2026-12-23

## Context
Legacy `install.sh` injected a `sudo()` wrapper function into `~/.bashrc`, `~/.zshrc`, and `~/.config/fish/conf.d/pkgapps.fish` to intercept `sudo pacman -Syu` and run `pkgapps --sync-repo`. The parser misses valid `sudo` options taking arguments and triggers on non-upgrade invocations such as `--print` or `--help`.

## Decision
Stop injecting any `sudo()` override into shell profiles. Have `install.sh` safely strip legacy `# --- pkgapps auto-updater start ---` blocks and `pkgapps.fish` during install/refresh. Rely on explicit `pkgapps -u` and the Omarchy `post-update.d/pkgapps` hook (with at most an optional opt-in alias documented separately).

## Alternatives Considered

### Fix the `sudo()` flag parser
- Pros: Preserves transparent `sudo pacman -Syu` hooking.
- Cons: Still shadows a critical privilege-escalation command in interactive shells and risks subtle breakage across Bash/Zsh/Fish versions.
- Rejected: Too intrusive and fragile relative to the benefit.

## Consequences
- Zero interference with the user's `sudo` command in any shell.
- Users on non-Omarchy systems run `pkgapps -u` explicitly (or an optional opt-in alias).
