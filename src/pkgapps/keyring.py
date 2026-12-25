"""Explicit D-Bus Secret Service client with mock-file testing support."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_logger = logging.getLogger("pkgapps")

_SECRET_BUS_NAME = "org.freedesktop.secrets"
_SECRET_SERVICE_PATH = "/org/freedesktop/secrets"
_DBUS_PROPS_IFACE = "org.freedesktop.DBus.Properties"
_SECRET_SERVICE_IFACE = "org.freedesktop.Secret.Service"
_SECRET_COLLECTION_IFACE = "org.freedesktop.Secret.Collection"
_SECRET_ITEM_IFACE = "org.freedesktop.Secret.Item"
_DISABLED_WARNING = "Live D-Bus Secret Service access disabled by PKGAPPS_DISABLE_LIVE_DBUS."


@dataclass(frozen=True)
class KeyringItem:
    """Single item stored in a Secret Service collection."""

    path: str
    label: str
    attributes: dict[str, str]


@dataclass(frozen=True)
class KeyringListResult:
    """Result of listing Secret Service items."""

    items: tuple[KeyringItem, ...]
    warning: str | None = None


@dataclass(frozen=True)
class KeyringPurgeResult:
    """Result of deleting Secret Service items."""

    purged: tuple[str, ...]
    failed: tuple[tuple[str, str], ...]
    warning: str | None = None


def _resolve_mock_file(mock_file: Path | None) -> Path | None:
    if mock_file is not None:
        return Path(mock_file)
    env_value = os.environ.get("PKGAPPS_MOCK_KEYRING_FILE", "").strip()
    if env_value:
        return Path(env_value)
    return None


def _is_live_dbus_disabled(disable_live_dbus: bool | None) -> bool:
    if disable_live_dbus is not None:
        return disable_live_dbus
    return os.environ.get("PKGAPPS_DISABLE_LIVE_DBUS") == "1"


def _load_dbus_module(dbus_module: Any) -> tuple[Any | None, str | None]:
    if dbus_module is not None:
        return dbus_module, None
    try:
        import dbus  # type: ignore[import-not-found]
    except ImportError as exc:
        msg = f"python-dbus is unavailable for Secret Service access: {exc}"
        _logger.warning("%s", msg)
        return None, msg
    return dbus, None


def _read_mock_entries(mock_path: Path) -> tuple[list[Any] | None, str | None]:
    if not mock_path.exists():
        msg = f"Mock keyring file not found: {mock_path}"
        _logger.warning("%s", msg)
        return None, msg
    try:
        raw_text = mock_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        msg = f"Failed to read mock keyring file {mock_path}: {exc}"
        _logger.warning("%s", msg)
        return None, msg
    if not isinstance(data, list):
        msg = f"Mock keyring file {mock_path} must contain a JSON list."
        _logger.warning("%s", msg)
        return None, msg
    return data, None


def _write_mock_entries_atomic(mock_path: Path, entries: list[Any]) -> str | None:
    tmp_path: Path | None = None
    try:
        payload = json.dumps(entries, indent=2) + "\n"
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=mock_path.parent,
            prefix=f".{mock_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, mock_path)
        tmp_path = None
        return None
    except (OSError, TypeError, ValueError) as exc:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        msg = f"Failed to update mock keyring file {mock_path}: {exc}"
        _logger.warning("%s", msg)
        return msg


def _list_from_mock(mock_path: Path) -> KeyringListResult:
    entries, error = _read_mock_entries(mock_path)
    if error is not None or entries is None:
        return KeyringListResult(items=(), warning=error)

    items: list[KeyringItem] = []
    warnings: list[str] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            msg = f"Skipping non-object mock keyring entry at index {index}."
            _logger.warning("%s", msg)
            warnings.append(msg)
            continue
        item_path = entry.get("path")
        raw_attrs = entry.get("attributes", {})
        if not isinstance(item_path, str) or not isinstance(raw_attrs, Mapping):
            msg = f"Skipping malformed mock keyring entry at index {index}."
            _logger.warning("%s", msg)
            warnings.append(msg)
            continue
        label = str(entry.get("label", ""))
        attributes = {str(k): str(v) for k, v in raw_attrs.items()}
        items.append(KeyringItem(path=item_path, label=label, attributes=attributes))

    warning = "; ".join(warnings) if warnings else None
    return KeyringListResult(items=tuple(items), warning=warning)


def _purge_from_mock(mock_path: Path, targets: tuple[str, ...]) -> KeyringPurgeResult:
    entries, error = _read_mock_entries(mock_path)
    if error is not None or entries is None:
        return KeyringPurgeResult(
            purged=(),
            failed=tuple((path, error or "Mock keyring error") for path in targets),
            warning=error,
        )

    target_set = set(targets)
    remaining: list[Any] = []
    removed: set[str] = set()
    for entry in entries:
        entry_path = entry.get("path") if isinstance(entry, dict) else None
        if isinstance(entry_path, str) and entry_path in target_set:
            removed.add(entry_path)
        else:
            remaining.append(entry)

    if removed:
        write_error = _write_mock_entries_atomic(mock_path, remaining)
        if write_error is not None:
            return KeyringPurgeResult(
                purged=(),
                failed=tuple((path, write_error) for path in targets),
                warning=write_error,
            )

    purged = tuple(path for path in targets if path in removed)
    failed: list[tuple[str, str]] = []
    warnings: list[str] = []
    for path in targets:
        if path not in removed:
            reason = "Item not found in mock keyring"
            _logger.warning("Keyring item %s not deleted: %s", path, reason)
            failed.append((path, reason))
            warnings.append(f"{path}: {reason}")

    warning = "; ".join(warnings) if warnings else None
    return KeyringPurgeResult(purged=purged, failed=tuple(failed), warning=warning)


def list_keyring_items(
    *,
    mock_file: Path | None = None,
    disable_live_dbus: bool | None = None,
    dbus_module: Any = None,
) -> KeyringListResult:
    """List items from a mock keyring file or the freedesktop Secret Service."""
    resolved_mock = _resolve_mock_file(mock_file)
    if resolved_mock is not None:
        return _list_from_mock(resolved_mock)

    if _is_live_dbus_disabled(disable_live_dbus):
        _logger.warning("%s", _DISABLED_WARNING)
        return KeyringListResult(items=(), warning=_DISABLED_WARNING)

    dbus_mod, load_error = _load_dbus_module(dbus_module)
    if load_error is not None or dbus_mod is None:
        return KeyringListResult(items=(), warning=load_error)

    dbus_exc = getattr(dbus_mod, "DBusException", OSError)
    caught = (dbus_exc, OSError, KeyError, TypeError, ValueError)

    try:
        bus = dbus_mod.SessionBus()
        service_obj = bus.get_object(_SECRET_BUS_NAME, _SECRET_SERVICE_PATH)
        collection_paths = service_obj.Get(
            _SECRET_SERVICE_IFACE,
            "Collections",
            dbus_interface=_DBUS_PROPS_IFACE,
        )
    except caught as exc:
        msg = f"Failed to access Secret Service over D-Bus: {exc}"
        _logger.warning("%s", msg)
        return KeyringListResult(items=(), warning=msg)

    items: list[KeyringItem] = []
    warnings: list[str] = []

    for col_path in collection_paths:
        col_str = str(col_path)
        try:
            col_obj = bus.get_object(_SECRET_BUS_NAME, col_str)
            locked = bool(
                col_obj.Get(
                    _SECRET_COLLECTION_IFACE,
                    "Locked",
                    dbus_interface=_DBUS_PROPS_IFACE,
                )
            )
            if locked:
                msg = f"Secret Service collection is locked; skipped {col_str}."
                _logger.warning("%s", msg)
                warnings.append(msg)
                continue
            item_paths = col_obj.Get(
                _SECRET_COLLECTION_IFACE,
                "Items",
                dbus_interface=_DBUS_PROPS_IFACE,
            )
        except caught as exc:
            msg = f"Failed to read Secret Service collection {col_str}: {exc}"
            _logger.warning("%s", msg)
            warnings.append(msg)
            continue

        for item_path in item_paths:
            item_str = str(item_path)
            try:
                item_obj = bus.get_object(_SECRET_BUS_NAME, item_str)
                label = str(
                    item_obj.Get(
                        _SECRET_ITEM_IFACE,
                        "Label",
                        dbus_interface=_DBUS_PROPS_IFACE,
                    )
                )
                raw_attrs = item_obj.Get(
                    _SECRET_ITEM_IFACE,
                    "Attributes",
                    dbus_interface=_DBUS_PROPS_IFACE,
                )
                if not isinstance(raw_attrs, Mapping):
                    raise TypeError(f"Expected mapping for Attributes, got {type(raw_attrs).__name__}")
                attributes = {str(k): str(v) for k, v in raw_attrs.items()}
                items.append(KeyringItem(path=item_str, label=label, attributes=attributes))
            except caught as exc:
                msg = f"Failed to read Secret Service item {item_str}: {exc}"
                _logger.warning("%s", msg)
                warnings.append(msg)

    warning = "; ".join(warnings) if warnings else None
    return KeyringListResult(items=tuple(items), warning=warning)


def purge_keyring_items(
    item_paths: Iterable[str],
    *,
    mock_file: Path | None = None,
    disable_live_dbus: bool | None = None,
    dbus_module: Any = None,
) -> KeyringPurgeResult:
    """Delete specified items from a mock keyring file or the Secret Service."""
    targets = tuple(dict.fromkeys(item_paths))
    if not targets:
        return KeyringPurgeResult(purged=(), failed=(), warning=None)

    resolved_mock = _resolve_mock_file(mock_file)
    if resolved_mock is not None:
        return _purge_from_mock(resolved_mock, targets)

    if _is_live_dbus_disabled(disable_live_dbus):
        _logger.warning("%s", _DISABLED_WARNING)
        return KeyringPurgeResult(
            purged=(),
            failed=tuple((path, _DISABLED_WARNING) for path in targets),
            warning=_DISABLED_WARNING,
        )

    dbus_mod, load_error = _load_dbus_module(dbus_module)
    if load_error is not None or dbus_mod is None:
        return KeyringPurgeResult(
            purged=(),
            failed=tuple((path, load_error or "D-Bus unavailable") for path in targets),
            warning=load_error,
        )

    dbus_exc = getattr(dbus_mod, "DBusException", OSError)
    caught = (dbus_exc, OSError, TypeError, ValueError)

    try:
        bus = dbus_mod.SessionBus()
    except caught as exc:
        msg = f"Failed to access Secret Service over D-Bus: {exc}"
        _logger.warning("%s", msg)
        return KeyringPurgeResult(
            purged=(),
            failed=tuple((path, msg) for path in targets),
            warning=msg,
        )

    purged: list[str] = []
    failed: list[tuple[str, str]] = []
    warnings: list[str] = []

    for item_path in targets:
        try:
            item_obj = bus.get_object(_SECRET_BUS_NAME, item_path)
            prompt = item_obj.Delete(dbus_interface=_SECRET_ITEM_IFACE)
        except caught as exc:
            reason = f"Failed to delete Secret Service item {item_path}: {exc}"
            _logger.warning("%s", reason)
            failed.append((item_path, str(exc)))
            warnings.append(reason)
            continue

        prompt_str = str(prompt) if prompt is not None else ""
        if prompt_str and prompt_str != "/":
            reason = f"Secret Service requires interactive prompt ({prompt_str})"
            _logger.warning("Keyring item %s not deleted: %s", item_path, reason)
            failed.append((item_path, reason))
            warnings.append(f"{item_path}: {reason}")
            continue

        purged.append(item_path)

    warning = "; ".join(warnings) if warnings else None
    return KeyringPurgeResult(
        purged=tuple(purged),
        failed=tuple(failed),
        warning=warning,
    )
