# ADR-003: Default `chrome-sandbox` permissions to `0755`

## Status
Accepted

## Date
2026-12-23

## Context
Arch Linux / Omarchy enables `kernel.unprivileged_userns_clone = 1`, allowing Chromium and Electron to sandbox via unprivileged user namespaces. The official Omarchy `antigravity` package ships `/opt/Antigravity/chrome-sandbox` with mode `0755`, whereas legacy PKGAPPS blindly ran `chmod 4755` under `fakeroot` without checking symlink status or ELF magic bytes.

## Decision
Install `chrome-sandbox` with mode `0755` (no SUID bit) by default. Only apply `4755` when `kernel.unprivileged_userns_clone == 0` or the user explicitly passes `--suid-sandbox` / confirms, and always verify `! -L` (not a symlink) and valid ELF header first.

## Alternatives Considered

### Unconditional `chmod 4755`
- Pros: Works on kernels disabling unprivileged user namespaces without flags.
- Cons: Grants SUID root blindly to any file named `chrome-sandbox` from untrusted archives, creating a local root privilege-escalation vector.
- Rejected: Violates least privilege on Arch/Omarchy.

## Consequences
- Safer Electron packaging aligned with Omarchy's official package.
- Users on hardened non-default kernels without user namespaces still have an explicit opt-in path.
