# ADR-001: Modular Python 3 stdlib core with explicit `/usr/bin/python3` shebang

## Status
Accepted

## Date
2026-12-23

## Context
The legacy codebase spans 5,638 lines across two monolithic Bash scripts (`pkgapps` and `install.sh`), with 615+ lines of Python 3 embedded inside single-quoted Bash strings, 141 `2>/dev/null` suppressions, and zero automated tests. On the developer host, bare `python3` in `$PATH` resolves to `mise`'s Python 3.15.3 without `python-dbus`, whereas `/usr/bin/python3` (3.14.10) provides system `python-dbus` 1.5.1-1 and full stdlib support.

## Decision
Rewrite `pkgapps` as a modular Python 3 package under `/usr/local/lib/pkgapps/` with entrypoint `/usr/local/bin/pkgapps` using shebang `#!/usr/bin/python3`, zero third-party `pip` dependencies (stdlib + system `python-dbus`), and controlled `subprocess.run(..., shell=False)` wrappers for Arch tooling.

## Alternatives Considered

### Modular Bash (`lib/*.sh` + separate `.py` scripts)
- Pros: Keeps existing Bash syntax and minimal installer footprint.
- Cons: Remains fragile for shell quoting, JSON/HTML parsing, concurrent probing, exception propagation, and unit testing.
- Rejected: Does not fix the root maintainability and safety issues.

### `#!/usr/bin/env python3`
- Pros: Portable to non-standard prefixes.
- Cons: Breaks silently on machines using `mise`/`pyenv`/`uv` shims lacking system `python-dbus`.
- Rejected: Verified failing (`ModuleNotFoundError: No module named 'dbus'`) on the target host.

## Consequences
- Full offline unit and integration testing via `/usr/bin/python3 -m unittest`.
- Immune to user-level Python version managers.
- `install.sh` must deploy the `/usr/local/lib/pkgapps/` directory tree cleanly (fetching a tarball in remote `curl | bash` mode rather than a single file).
