# ADR-004: Extract AppImage Type 2 via ELF header offset and `unsquashfs`

## Status
Accepted

## Date
2026-12-23

## Context
Legacy PKGAPPS ran `chmod +x "$FILENAME"` followed by `"$WORKDIR/$FILENAME" --appimage-extract` before asking the user to confirm installation, executing untrusted code immediately. Its `unsquashfs` fallback lacked `-offset`, causing it to fail on every Type 2 AppImage because the SquashFS image follows the ELF runtime.

## Decision
Never execute downloaded AppImages. Parse the ELF64/ELF32 header with Python `struct` to compute the payload offset (`e_shoff + e_shnum * e_shentsize`), verify the `hsqs` SquashFS magic bytes (with bounded fallback scan if needed), and extract solely with `unsquashfs -offset <N> -d squashfs-root <file>`.

## Alternatives Considered

### Keep `--appimage-extract`
- Pros: Handles both Type 1 and custom runtimes without parsing headers.
- Cons: Immediate arbitrary code execution before user confirmation; fails on foreign architectures or missing runtime deps.
- Rejected: Unacceptable security boundary violation.

## Consequences
- Zero code execution during inspection of untrusted `.AppImage` files.
- Works without FUSE and regardless of host runtime libraries.
- Rare legacy Type 1 (ISO9660) AppImages are outside the default path unless explicitly added via `bsdtar`.
