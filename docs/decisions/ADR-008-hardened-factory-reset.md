# ADR-008: Hardened Factory Reset aware of system sibling apps

## Status
Accepted

## Date
2026-12-23

## Context
Legacy `delete_apps_flow` only treated other PKGAPPS-tracked packages as siblings and expanded generic `VENDOR_INFRA_DIRS` (`config`, `bin`, `plugins`, `skills`, etc.) inside dot-directories like `~/.gemini`. On the host machine where official Omarchy `antigravity` lives outside PKGAPPS, running `pkgapps -d -fr antigravity-ide-bin` would misclassify `~/.gemini/config` and `~/.gemini/antigravity` as exclusive to `antigravity-ide` and wipe them.

## Decision
Keep Factory Reset (`-d -fr`) hardened with four controls:
1. Build sibling profiles from both remaining `state.json` apps and system packages (`pacman -Qq`) + `/usr/share/applications/*.desktop` + `~/.local/share/applications/*.desktop`.
2. Remove generic `VENDOR_INFRA_DIRS` from automatic deletion discovery.
3. Canonicalize all candidate paths with `os.path.realpath` and enforce strict containment inside `realpath($HOME)` below protected roots.
4. Present exclusive (deselectable) and shared (protected) paths and keyring items explicitly before deletion, reporting D-Bus failures instead of hiding them.

## Alternatives Considered

### Remove Factory Reset entirely
- Pros: Eliminates heuristic risk completely.
- Cons: Loses a core user feature for cleanly removing isolated apps and keyring tokens.
- Rejected: Hardening plus explicit per-item selection preserves value safely.

## Consequences
- Official/AUR apps sharing a vendor ecosystem are protected automatically.
- Residual vendor infra folders require manual deletion rather than risking accidental data loss.
