"""Safe configuration loading for /etc/pkgapps.conf and XDG paths."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from pkgapps.models import AppConfig
from pkgapps.validation import validate_slug

_CONF_LINE_RE = re.compile(r"^([A-Z_][A-Z0-9_]*)=(.*)$")
_ALLOWED_KEYS = frozenset({"REPO_NAME", "REPO_DIR", "BIN_PATH", "APP_BASE_DIR"})


def _parse_conf_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _CONF_LINE_RE.match(line)
        if not match:
            continue
        key, val = match.group(1), match.group(2).strip()
        if key not in _ALLOWED_KEYS:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        values[key] = val
    return values


def load_config(env: Mapping[str, str] | None = None) -> AppConfig:
    """Load AppConfig without executing shell code from /etc/pkgapps.conf."""
    source_env = os.environ if env is None else env
    conf_path = Path(source_env.get("PKGAPPS_CONF") or "/etc/pkgapps.conf")
    parsed = _parse_conf_file(conf_path)

    repo_name = validate_slug(parsed.get("REPO_NAME") or "myapps")
    repo_dir = Path(parsed.get("REPO_DIR") or f"/var/cache/{repo_name}")
    bin_path = Path(parsed.get("BIN_PATH") or "/usr/local/bin/pkgapps")
    app_base_dir = Path(parsed.get("APP_BASE_DIR") or "/opt")

    pacman_conf = Path(source_env.get("PKGAPPS_PACMAN_CONF") or "/etc/pacman.conf")
    pacman_hooks_dir = Path(source_env.get("PKGAPPS_HOOKS_DIR") or "/etc/pacman.d/hooks")
    sys_root = Path(source_env.get("PKGAPPS_SYS_ROOT") or "/")

    home = Path(source_env.get("HOME") or str(Path.home()))
    xdg_config_home = Path(source_env.get("XDG_CONFIG_HOME") or (home / ".config"))
    xdg_state_home = Path(source_env.get("XDG_STATE_HOME") or (home / ".local" / "state"))

    config_dir = xdg_config_home / repo_name
    state_file = config_dir / "state.json"
    icons_dir = config_dir / "icons"
    log_file = xdg_state_home / "pkgapps" / "pkgapps.log"

    return AppConfig(
        repo_name=repo_name,
        repo_dir=repo_dir,
        bin_path=bin_path,
        app_base_dir=app_base_dir,
        pacman_conf=pacman_conf,
        pacman_hooks_dir=pacman_hooks_dir,
        config_dir=config_dir,
        state_file=state_file,
        icons_dir=icons_dir,
        log_file=log_file,
        sys_root=sys_root,
    )
