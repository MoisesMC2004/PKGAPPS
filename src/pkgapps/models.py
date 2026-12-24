"""Shared immutable data contracts for PKGAPPS v2."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from pkgapps.errors import ValidationError


class Confidence(Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass(frozen=True)
class AppConfig:
    repo_name: str
    repo_dir: Path
    bin_path: Path
    app_base_dir: Path
    pacman_conf: Path
    pacman_hooks_dir: Path
    config_dir: Path
    state_file: Path
    icons_dir: Path
    log_file: Path
    sys_root: Path


_REQUIRED_APP_STATE_FIELDS = (
    "slug",
    "orig_slug",
    "pretty_name",
    "source_url",
    "resolved_url",
    "pkg_format",
    "arch",
    "pkgver",
    "pkgrel",
    "rel_bin",
)


@dataclass(frozen=True)
class AppState:
    slug: str
    orig_slug: str
    pretty_name: str
    source_url: str
    resolved_url: str
    pkg_format: str
    arch: str
    pkgver: str
    pkgrel: str
    rel_bin: str
    icon_path: str | None = None
    icon_source: str | None = None
    icon_pinned: bool = False
    http_etag: str | None = None
    http_last_modified: str | None = None
    http_content_length: int | None = None
    archive_sha256: str | None = None
    allow_http: bool = False
    suid_sandbox: bool = False
    installed_at: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AppState:
        if not isinstance(raw, dict):
            raise ValidationError("INVALID_STATE", "AppState entry must be a JSON object.")
        missing = [field for field in _REQUIRED_APP_STATE_FIELDS if not isinstance(raw.get(field), str) or not raw[field]]
        if missing:
            raise ValidationError(
                "INVALID_STATE",
                f"AppState entry missing required string fields: {', '.join(missing)}",
                details={"missing": missing},
            )
        content_len = raw.get("http_content_length")
        if content_len is not None and (not isinstance(content_len, int) or isinstance(content_len, bool) or content_len < 0):
            raise ValidationError("INVALID_STATE", "http_content_length must be a non-negative integer or null.")
        return cls(
            slug=raw["slug"],
            orig_slug=raw["orig_slug"],
            pretty_name=raw["pretty_name"],
            source_url=raw["source_url"],
            resolved_url=raw["resolved_url"],
            pkg_format=raw["pkg_format"],
            arch=raw["arch"],
            pkgver=raw["pkgver"],
            pkgrel=raw["pkgrel"],
            rel_bin=raw["rel_bin"],
            icon_path=raw.get("icon_path"),
            icon_source=raw.get("icon_source"),
            icon_pinned=bool(raw.get("icon_pinned", False)),
            http_etag=raw.get("http_etag"),
            http_last_modified=raw.get("http_last_modified"),
            http_content_length=content_len,
            archive_sha256=raw.get("archive_sha256"),
            allow_http=bool(raw.get("allow_http", False)),
            suid_sandbox=bool(raw.get("suid_sandbox", False)),
            installed_at=raw.get("installed_at"),
            updated_at=raw.get("updated_at"),
        )


@dataclass(frozen=True)
class ResolvedArtifact:
    download_url: str
    source_url: str
    filename: str
    pkg_format: str
    arch: str
    version_hint: str | None
    provider: str
    etag: str | None = None
    last_modified: str | None = None
    content_length: int | None = None
    checksum_url: str | None = None
    is_prerelease: bool = False


@dataclass(frozen=True)
class BinaryCandidate:
    rel_path: str
    score: int
    confidence: Confidence
    reasons: tuple[str, ...]
    is_elf_exec: bool
    is_script: bool


@dataclass(frozen=True)
class IconCandidate:
    source_kind: str
    source_ref: str
    local_temp_path: Path | None
    ext: str
    score: int
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class DesktopMetadata:
    name: str
    comment: str
    categories: tuple[str, ...]
    startup_wm_class: str
    mime_types: tuple[str, ...]
    terminal: bool
    exec_hint: str | None = None
    icon_hint: str | None = None


@dataclass(frozen=True)
class UpdateCheckResult:
    slug: str
    current_version: str | None
    remote_version: str | None
    artifact: ResolvedArtifact | None
    has_update: bool
    reason: str
    error: str | None = None


@dataclass(frozen=True)
class FootprintItem:
    kind: str
    target: str
    label: str
    size_bytes: int | None
    shared_with: tuple[str, ...]


@dataclass(frozen=True)
class TransactionResult:
    slug: str
    action: str
    ok: bool
    old_version: str | None = None
    new_version: str | None = None
    pkg_file: Path | None = None
    error_code: str | None = None
    error_message: str | None = None
    rolled_back: bool = False
