# ADR-006: Repo-only Pacman sync preserving real `/etc/pacman.conf` settings

## Status
Accepted

## Date
2026-12-23

## Context
Because legacy PKGAPPS never refreshed `/var/lib/pacman/sync/<repo>.db` after `repo-add`/`repo-remove` (except via unsafe global `pacman -Sy` in `init` and `install.sh`), `/var/lib/pacman/sync/myapps.db` drifted out of sync with `/var/cache/myapps/myapps.db.tar.gz`, leaving phantom packages like `antigravity-bin 2.42.0-1` in `pacman -Sl myapps`. Global `pacman -Sy` violates Arch Linux's policy against partial upgrades.

## Decision
1. Read tracked repo package state directly from `<repo_dir>/<repo>.db.tar.gz` instead of `pacman -Slq`.
2. When refreshing `/var/lib/pacman/sync/<repo>.db`, generate a temporary Pacman config file that extracts and preserves the real `[<repo>]` section (`SigLevel`, `Server`, etc.) and `[options]` essentials (`DBPath`, `Architecture`) from `/etc/pacman.conf` — never hardcoding `SigLevel` or omitting it — and run `sudo pacman --config <tmp_repo_only.conf> -Sy`.

## Alternatives Considered

### Run global `pacman -Sy`
- Pros: Single command.
- Cons: Syncs `core`/`extra`/`multilib`/`omarchy` without upgrading system packages, causing partial upgrades on subsequent installs.
- Rejected: Violates official Arch Linux guidance.

### Never sync `/var/lib/pacman/sync/<repo>.db`
- Pros: Avoids invoking `pacman -Sy` altogether.
- Cons: Leaves `pacman -Sl myapps` permanently stale with ghost packages.
- Rejected: Confirmed broken on the developer host.

### Hardcode synthetic `[myapps]` config without reading `/etc/pacman.conf`
- Pros: Simpler temp config builder.
- Cons: Risks PGP signature rejections or mismatched `DBPath`/`SigLevel` on customized local repos.
- Rejected per approved review adjustment #1.

## Consequences
- `/var/lib/pacman/sync/<repo>.db` stays accurate with zero partial-upgrade risk to official repositories.
- Local unsigned repos keep their real `SigLevel = Optional TrustAll` setting from `/etc/pacman.conf`.
