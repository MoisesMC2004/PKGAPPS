"""Module entrypoint (`python3 -m pkgapps`). CLI wiring lands in Phase 6."""

from __future__ import annotations

import sys


def main() -> int:
    print("pkgapps v2 CLI is not yet wired (Phase 6).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
