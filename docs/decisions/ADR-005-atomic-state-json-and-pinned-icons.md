# ADR-005: Atomic `state.json` store with `flock` and pinned local icon cache

## Status
Accepted

## Date
2026-12-23

## Context
Legacy `sources.conf` used an unescaped `|`-delimited flat file rewritten with regex `sed -i`, lacked locking, stored no `ETag`/`Content-Length`/`sha256`/`rel_bin`, and persisted raw paths in `~/Downloads/` for custom icons while discarding auto-approved icons.

## Decision
Replace `sources.conf` with `~/.config/<repo>/state.json` (`schema_version: 1`) updated atomically (temp file + `fsync` + `os.replace`) under `fcntl.flock` (`state.lock`). Persist a copy of every approved icon in `~/.config/<repo>/icons/<slug>.<ext>` and reuse it on updates unless `--refresh-icon` is passed. Provide automatic, idempotent migration from `sources.conf` saving `sources.conf.bak`.

## Alternatives Considered

### Keep extending `sources.conf` with more pipe columns
- Pros: Zero migration logic needed.
- Cons: Still vulnerable to delimiter/regex corruption, lacks atomic writes, and cannot cleanly evolve schema fields.
- Rejected: Unsuitable for reliable update tracking.

### SQLite database
- Pros: Rich querying and ACID transactions.
- Cons: Opaque binary file for a 5–50 app desktop tool; harder for users to inspect or diff.
- Rejected: Over-engineered for expected load.

## Consequences
- Human-readable, lock-safe metadata supporting ETag/SHA-256 change detection and binary-change alerts.
- Pinned icons survive cleanup of `~/Downloads/`.
- Shell completions must read `state.json` (with fallback to `sources.conf`).
