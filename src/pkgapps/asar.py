"""Minimal, bounds-checked ASAR v1 archive reader."""

from __future__ import annotations

import json
import os
import struct
from pathlib import Path, PurePosixPath
from typing import Any

from pkgapps.errors import ExtractionError, ValidationError
from pkgapps.validation import ensure_within_root

_MAX_HEADER_PICKLE_SIZE = 32 * 1024 * 1024
_DEFAULT_MAX_FILE_BYTES = 16 * 1024 * 1024


def _normalize_internal_path(internal_path: str) -> tuple[str, ...]:
    if not isinstance(internal_path, str) or not internal_path or "\x00" in internal_path:
        raise ExtractionError("INVALID_ASAR_PATH", f"Invalid ASAR internal path: {internal_path!r}.")
    cleaned = internal_path.replace("\\", "/").lstrip("/")
    if not cleaned:
        raise ExtractionError("INVALID_ASAR_PATH", f"Empty ASAR internal path: {internal_path!r}.")
    parts = PurePosixPath(cleaned).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise ExtractionError("INVALID_ASAR_PATH", f"Path traversal in ASAR path: {internal_path!r}.")
    return parts


def read_asar_header(asar_path: Path) -> tuple[dict[str, Any], int]:
    """Parse Chromium Pickle header of an ASAR v1 archive and return (header_dict, payload_offset)."""
    path = Path(asar_path)
    try:
        file_size = path.stat().st_size
    except OSError as exc:
        raise ExtractionError("CORRUPT_ASAR", f"Cannot stat ASAR archive {path}: {exc}") from exc

    if file_size < 16:
        raise ExtractionError("CORRUPT_ASAR", f"ASAR archive too small ({file_size} bytes): {path}")

    try:
        with path.open("rb") as fh:
            prefix = fh.read(16)
            size_pickle_len, header_pickle_size, header_payload_size, header_json_len = struct.unpack(
                "<4I", prefix
            )
            if size_pickle_len != 4:
                raise ExtractionError(
                    "CORRUPT_ASAR",
                    f"Unexpected ASAR size pickle length {size_pickle_len} in {path}.",
                )
            if header_pickle_size < 8 or header_pickle_size > _MAX_HEADER_PICKLE_SIZE:
                raise ExtractionError(
                    "CORRUPT_ASAR",
                    f"ASAR header size out of bounds ({header_pickle_size}) in {path}.",
                )
            payload_base = 8 + header_pickle_size
            if payload_base > file_size:
                raise ExtractionError(
                    "CORRUPT_ASAR",
                    f"ASAR header exceeds file size ({payload_base} > {file_size}) in {path}.",
                )
            if header_payload_size > header_pickle_size - 4 or header_json_len > header_pickle_size - 8:
                raise ExtractionError(
                    "CORRUPT_ASAR",
                    f"ASAR header JSON length out of bounds in {path}.",
                )
            header_raw = fh.read(header_json_len)
    except OSError as exc:
        raise ExtractionError("CORRUPT_ASAR", f"Cannot read ASAR archive {path}: {exc}") from exc

    if len(header_raw) != header_json_len:
        raise ExtractionError("CORRUPT_ASAR", f"Truncated ASAR header in {path}.")

    try:
        header = json.loads(header_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExtractionError("CORRUPT_ASAR", f"Invalid JSON header in ASAR {path}: {exc}") from exc

    if not isinstance(header, dict) or not isinstance(header.get("files"), dict):
        raise ExtractionError("CORRUPT_ASAR", f"ASAR header missing 'files' object in {path}.")

    return header, payload_base


def _walk_asar_entries(node: dict[str, Any], prefix: str, out: list[str]) -> None:
    files = node.get("files")
    if not isinstance(files, dict):
        return
    for name, meta in files.items():
        if not isinstance(name, str) or not isinstance(meta, dict):
            continue
        rel = f"{prefix}/{name}" if prefix else name
        if isinstance(meta.get("files"), dict):
            _walk_asar_entries(meta, rel, out)
        else:
            out.append(rel)


def list_asar_files(asar_path: Path) -> list[str]:
    """Return sorted POSIX relative file paths inside an ASAR archive."""
    header, _ = read_asar_header(asar_path)
    entries: list[str] = []
    _walk_asar_entries(header, "", entries)
    entries.sort()
    return entries


def _lookup_entry(header: dict[str, Any], parts: tuple[str, ...]) -> dict[str, Any] | None:
    cursor: Any = header
    for idx, part in enumerate(parts):
        if not isinstance(cursor, dict):
            return None
        files = cursor.get("files")
        if not isinstance(files, dict) or part not in files:
            return None
        entry = files[part]
        if idx == len(parts) - 1:
            if not isinstance(entry, dict) or isinstance(entry.get("files"), dict):
                return None
            return entry
        cursor = entry
    return None


def read_asar_file(
    asar_path: Path,
    internal_path: str,
    *,
    max_bytes: int = _DEFAULT_MAX_FILE_BYTES,
) -> bytes | None:
    """Read a packed or unpacked file from an ASAR archive, or return None if absent."""
    parts = _normalize_internal_path(internal_path)
    path = Path(asar_path)
    header, payload_base = read_asar_header(path)
    entry = _lookup_entry(header, parts)
    if entry is None:
        return None

    if entry.get("unpacked") is True:
        unpacked_root = Path(f"{path}.unpacked")
        target = unpacked_root.joinpath(*parts)
        try:
            safe_target = ensure_within_root(target, unpacked_root, min_depth=1)
        except ValidationError as exc:
            raise ExtractionError(
                "ASAR_PATH_ESCAPE",
                f"Unpacked ASAR entry {internal_path!r} escapes {unpacked_root}.",
            ) from exc
        if not safe_target.is_file():
            return None
        size = safe_target.stat().st_size
        if size > max_bytes:
            raise ExtractionError(
                "ASAR_FILE_TOO_LARGE",
                f"Unpacked ASAR entry {internal_path!r} exceeds {max_bytes} bytes.",
            )
        return safe_target.read_bytes()

    raw_offset = entry.get("offset")
    raw_size = entry.get("size")
    try:
        offset = int(raw_offset)  # type: ignore[arg-type]
        size = int(raw_size)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ExtractionError(
            "CORRUPT_ASAR",
            f"Invalid offset/size metadata for ASAR entry {internal_path!r}.",
        ) from exc

    if offset < 0 or size < 0:
        raise ExtractionError(
            "CORRUPT_ASAR",
            f"Negative offset/size for ASAR entry {internal_path!r}.",
        )
    if size > max_bytes:
        raise ExtractionError(
            "ASAR_FILE_TOO_LARGE",
            f"ASAR entry {internal_path!r} exceeds {max_bytes} bytes.",
        )

    file_size = path.stat().st_size
    start = payload_base + offset
    if start + size > file_size:
        raise ExtractionError(
            "CORRUPT_ASAR",
            f"ASAR entry {internal_path!r} extends past EOF ({start + size} > {file_size}).",
        )

    with path.open("rb") as fh:
        fh.seek(start)
        data = fh.read(size)
    if len(data) != size:
        raise ExtractionError("CORRUPT_ASAR", f"Short read for ASAR entry {internal_path!r}.")
    return data


def read_asar_json(asar_path: Path, internal_path: str) -> dict[str, Any] | None:
    """Read and decode a JSON object entry inside an ASAR archive."""
    raw = read_asar_file(asar_path, internal_path)
    if raw is None:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExtractionError(
            "CORRUPT_ASAR",
            f"Invalid JSON in ASAR entry {internal_path!r}: {exc}",
        ) from exc
    if not isinstance(parsed, dict):
        raise ExtractionError(
            "CORRUPT_ASAR",
            f"ASAR JSON entry {internal_path!r} is not an object.",
        )
    return parsed


def extract_asar_file(asar_path: Path, internal_path: str, dest_path: Path) -> Path | None:
    """Extract a single ASAR entry to dest_path, or return None if absent."""
    data = read_asar_file(asar_path, internal_path)
    if data is None:
        return None
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    os.chmod(dest, 0o644)
    return dest
