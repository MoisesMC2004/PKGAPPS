"""Pure-Python ELF/shebang inspection and deterministic primary binary detection."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import stat
import struct
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from pkgapps.asar import read_asar_json
from pkgapps.errors import DetectionError, ExtractionError
from pkgapps.models import BinaryCandidate, Confidence
from pkgapps.validation import slugify

_ELF_MAGIC = b"\x7fELF"
_ELFCLASS32 = 1
_ELFCLASS64 = 2
_ELFDATA2LSB = 1
_ELFDATA2MSB = 2
_ET_EXEC = 2
_ET_DYN = 3
_PT_INTERP = 3
_MAX_PH_SCAN = 4096

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_DESKTOP_FIELD_RE = re.compile(r"%[a-zA-Z%]")

_EXCLUDED_DIR_SEGMENTS = frozenset(
    {
        "node_modules",
        "jre",
        "jdk",
        "libexec",
        "locales",
        "extensions",
        "plugins",
        "themes",
        "tests",
        "test",
        "docs",
        "doc",
        "man",
        "__pycache__",
        "swiftshader",
        "vk_swiftshader",
    }
)

_EXCLUDED_PATH_PREFIXES = (
    "resources/bin/",
    "resources/app.asar.unpacked/",
)

_EXCLUDED_BASENAME_PATTERNS = (
    "*.so",
    "*.so.*",
    "*.node",
    "*.a",
    "*.o",
    "*.dll",
    "*.exe",
    "*.dylib",
    "*.jar",
    "*.pyc",
    "chrome-sandbox",
    "*crashpad*",
    "*helper*",
    "xdg-*",
    "language_server",
    "askpass",
    "rg",
    "ripgrep",
    "uninstall*",
    "updater",
    "update-notifier",
    "squirrel",
    "minidump_stackwalk",
)


@dataclass(frozen=True)
class BinaryChangeDecision:
    """Decision record describing whether a detected binary changed across updates."""

    changed: bool
    old_rel_bin: str | None
    new_candidate: BinaryCandidate
    needs_confirmation: bool
    abort_unattended: bool
    reason: str


@dataclass
class _HarvestedHints:
    desktop_names: set[str]
    desktop_rel_paths: set[str]
    meta_names: set[str]
    meta_rel_paths: set[str]


def is_elf_executable(path: Path) -> bool:
    """Return True if path is an ELF32/ELF64 executable (ET_EXEC, or ET_DYN with PT_INTERP)."""
    target = Path(path)
    try:
        st = target.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size < 52:
            return False
        with target.open("rb") as fh:
            header = fh.read(64)
            if len(header) < 52 or header[:4] != _ELF_MAGIC:
                return False

            ei_class = header[4]
            ei_data = header[5]
            if ei_data == _ELFDATA2LSB:
                endian = "<"
            elif ei_data == _ELFDATA2MSB:
                endian = ">"
            else:
                return False

            if ei_class == _ELFCLASS32:
                if len(header) < 52:
                    return False
            elif ei_class == _ELFCLASS64:
                if len(header) < 64:
                    return False
            else:
                return False

            e_type = struct.unpack_from(f"{endian}H", header, 16)[0]
            if e_type == _ET_EXEC:
                return True
            if e_type != _ET_DYN:
                return False

            if ei_class == _ELFCLASS32:
                e_phoff = struct.unpack_from(f"{endian}I", header, 28)[0]
                e_phentsize = struct.unpack_from(f"{endian}H", header, 42)[0]
                e_phnum = struct.unpack_from(f"{endian}H", header, 44)[0]
            else:
                e_phoff = struct.unpack_from(f"{endian}Q", header, 32)[0]
                e_phentsize = struct.unpack_from(f"{endian}H", header, 54)[0]
                e_phnum = struct.unpack_from(f"{endian}H", header, 56)[0]

            if e_phoff == 0 or e_phnum == 0 or e_phentsize < 4:
                return False
            if e_phoff + e_phnum * e_phentsize > st.st_size:
                return False

            scan_count = min(e_phnum, _MAX_PH_SCAN)
            for idx in range(scan_count):
                fh.seek(e_phoff + idx * e_phentsize)
                raw_p_type = fh.read(4)
                if len(raw_p_type) != 4:
                    return False
                p_type = struct.unpack(f"{endian}I", raw_p_type)[0]
                if p_type == _PT_INTERP:
                    return True
            return False
    except (OSError, struct.error):
        return False


def is_shebang_script(path: Path) -> bool:
    """Return True if path is a regular file beginning with a valid printable `#!` header."""
    target = Path(path)
    try:
        st = target.stat()
        if not stat.S_ISREG(st.st_mode):
            return False
        with target.open("rb") as fh:
            first_line = fh.readline(256)
    except OSError:
        return False

    if not first_line.startswith(b"#!") or b"\x00" in first_line:
        return False
    raw_body = first_line[2:].rstrip(b"\r\n")
    try:
        body = raw_body.decode("ascii").strip()
    except UnicodeDecodeError:
        return False
    if not body:
        return False

    interp = body.split()[0]
    if not interp.startswith("/"):
        return False
    return all(33 <= ord(ch) <= 126 for ch in interp)


def _is_excluded_dir(rel_dir_posix: str) -> bool:
    if not rel_dir_posix or rel_dir_posix == ".":
        return False
    lowered = rel_dir_posix.lower().rstrip("/")
    parts = lowered.split("/")
    if any(part in _EXCLUDED_DIR_SEGMENTS for part in parts):
        return True
    dir_with_slash = f"{lowered}/"
    return any(dir_with_slash.startswith(prefix) for prefix in _EXCLUDED_PATH_PREFIXES)


def _is_excluded_rel_path(rel_posix: str) -> bool:
    lowered = rel_posix.lower()
    if any(lowered.startswith(prefix) for prefix in _EXCLUDED_PATH_PREFIXES):
        return True
    parts = lowered.split("/")
    if any(part in _EXCLUDED_DIR_SEGMENTS for part in parts[:-1]):
        return True
    basename = parts[-1]
    return any(fnmatch.fnmatchcase(basename, pattern) for pattern in _EXCLUDED_BASENAME_PATTERNS)


def _normalize_rel_hint(raw: str) -> tuple[str | None, str | None]:
    cleaned = raw.strip().replace("\\", "/")
    cleaned = _DESKTOP_FIELD_RE.sub("", cleaned).strip()
    if not cleaned:
        return None, None
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    rel_lower = cleaned.lstrip("/").lower() if not cleaned.startswith("/") else None
    basename = PurePosixPath(cleaned).name.lower()
    if not basename or basename in {".", ".."}:
        return None, None
    return basename, rel_lower


def _parse_desktop_exec_token(raw_exec: str) -> str | None:
    try:
        tokens = shlex.split(raw_exec.strip())
    except ValueError:
        return None
    if not tokens:
        return None

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        tok_base = PurePosixPath(tok).name.lower()
        if idx == 0 and tok_base == "env":
            idx += 1
            continue
        if _ENV_VAR_RE.match(tok):
            idx += 1
            continue
        if tok.startswith("%") and len(tok) <= 3:
            idx += 1
            continue
        return tok
    return None


def _read_desktop_exec_hints(desktop_path: Path, names: set[str], rel_paths: set[str]) -> None:
    try:
        text = desktop_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return

    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
            continue
        if section != "[Desktop Entry]":
            continue
        if stripped.startswith("Exec="):
            raw_exec = stripped[5:]
            token = _parse_desktop_exec_token(raw_exec)
            if token is None:
                continue
            base, rel = _normalize_rel_hint(token)
            if base:
                names.add(base)
            if rel and "/" in rel:
                rel_paths.add(rel)


def _record_meta_hint(raw: Any, names: set[str], rel_paths: set[str], *, strip_npm_scope: bool = False) -> None:
    if not isinstance(raw, str):
        return
    value = raw.strip()
    if not value:
        return
    if strip_npm_scope and value.startswith("@") and "/" in value:
        value = value.split("/", 1)[1].strip()
    base, rel = _normalize_rel_hint(value)
    if base:
        names.add(base)
        slugged = slugify(base)
        if slugged:
            names.add(slugged)
    if rel and "/" in rel:
        rel_paths.add(rel)


def _harvest_package_json(data: dict[str, Any], names: set[str], rel_paths: set[str]) -> None:
    _record_meta_hint(data.get("name"), names, rel_paths, strip_npm_scope=True)
    bin_field = data.get("bin")
    if isinstance(bin_field, str):
        _record_meta_hint(bin_field, names, rel_paths)
    elif isinstance(bin_field, dict):
        for key, val in bin_field.items():
            _record_meta_hint(key, names, rel_paths)
            _record_meta_hint(val, names, rel_paths)


def _harvest_product_json(data: dict[str, Any], names: set[str], rel_paths: set[str]) -> None:
    _record_meta_hint(data.get("applicationName"), names, rel_paths)
    _record_meta_hint(data.get("executableName"), names, rel_paths)


def _harvest_product_info_json(data: dict[str, Any], names: set[str], rel_paths: set[str]) -> None:
    launch = data.get("launch")
    if not isinstance(launch, list):
        return
    for entry in launch:
        if isinstance(entry, dict):
            _record_meta_hint(entry.get("launcherPath"), names, rel_paths)


def _read_json_object_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_asar_json_safe(asar_path: Path, internal_path: str) -> dict[str, Any] | None:
    if not asar_path.is_file():
        return None
    try:
        return read_asar_json(asar_path, internal_path)
    except (ExtractionError, OSError, ValueError):
        return None


def _harvest_metadata(app_dir: Path) -> _HarvestedHints:
    desktop_names: set[str] = set()
    desktop_rel_paths: set[str] = set()
    meta_names: set[str] = set()
    meta_rel_paths: set[str] = set()

    for root_str, dirnames, filenames in os.walk(app_dir, followlinks=False):
        root_path = Path(root_str)
        rel_root = root_path.relative_to(app_dir)
        depth = 0 if rel_root == Path(".") else len(rel_root.parts)

        if depth >= 2:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not _is_excluded_dir((rel_root / d).as_posix() if depth > 0 else d)
            )

        for fname in sorted(filenames):
            if fname.lower().endswith(".desktop"):
                _read_desktop_exec_hints(root_path / fname, desktop_names, desktop_rel_paths)

    for rel_pkg in ("package.json", "resources/app/package.json"):
        data = _read_json_object_safe(app_dir / rel_pkg)
        if data is not None:
            _harvest_package_json(data, meta_names, meta_rel_paths)

    for rel_prod in ("product.json", "resources/app/product.json"):
        data = _read_json_object_safe(app_dir / rel_prod)
        if data is not None:
            _harvest_product_json(data, meta_names, meta_rel_paths)

    product_info = _read_json_object_safe(app_dir / "product-info.json")
    if product_info is not None:
        _harvest_product_info_json(product_info, meta_names, meta_rel_paths)

    asar_path = app_dir / "resources" / "app.asar"
    asar_pkg = _read_asar_json_safe(asar_path, "package.json")
    if asar_pkg is not None:
        _harvest_package_json(asar_pkg, meta_names, meta_rel_paths)
    asar_prod = _read_asar_json_safe(asar_path, "product.json")
    if asar_prod is not None:
        _harvest_product_json(asar_prod, meta_names, meta_rel_paths)

    return _HarvestedHints(
        desktop_names=desktop_names,
        desktop_rel_paths=desktop_rel_paths,
        meta_names=meta_names,
        meta_rel_paths=meta_rel_paths,
    )


def _build_name_keys(slug: str, orig_slug: str, pretty_name: str) -> tuple[str, ...]:
    keys: set[str] = set()
    for raw in (slug, orig_slug, slugify(pretty_name)):
        cleaned = raw.strip().lower()
        if cleaned:
            keys.add(cleaned)
        slugged = slugify(cleaned)
        if slugged:
            keys.add(slugged)
    return tuple(sorted(keys))


def _score_to_confidence(score: int) -> Confidence:
    if score >= 80:
        return Confidence.HIGH
    if score >= 50:
        return Confidence.MEDIUM
    return Confidence.LOW


def _score_candidate(
    rel_posix: str,
    *,
    is_elf_exec: bool,
    is_script: bool,
    is_executable_mode: bool,
    name_keys: tuple[str, ...],
    hints: _HarvestedHints,
) -> BinaryCandidate:
    score = 0
    reasons: list[str] = []

    rel_lower = rel_posix.lower()
    posix_path = PurePosixPath(rel_posix)
    parts = posix_path.parts
    depth = len(parts) - 1
    parent_parts_lower = tuple(p.lower() for p in parts[:-1])
    base_lower = posix_path.name.lower()
    stem_lower = base_lower[:-3] if base_lower.endswith(".sh") else base_lower
    stem_slug = slugify(stem_lower)

    if rel_posix == "AppRun":
        score += 95
        reasons.append("apprun")

    if rel_lower in hints.desktop_rel_paths or base_lower in hints.desktop_names:
        score += 55
        reasons.append("desktop_exec")

    if (
        rel_lower in hints.meta_rel_paths
        or base_lower in hints.meta_names
        or stem_lower in hints.meta_names
        or (stem_slug and stem_slug in hints.meta_names)
    ):
        score += 40
        reasons.append("metadata_hint")

    if stem_lower in name_keys or (stem_slug and stem_slug in name_keys):
        score += 55
        reasons.append("exact_name_match")
    else:
        variant_matched = False
        for key in name_keys:
            if len(key) < 3:
                continue
            if (
                stem_lower.startswith(f"{key}-")
                or stem_lower.startswith(f"{key}_")
                or stem_lower.endswith(f"-{key}")
                or (stem_slug and (stem_slug.startswith(f"{key}-") or stem_slug.endswith(f"-{key}")))
            ):
                variant_matched = True
                break
        if variant_matched:
            score += 45
            reasons.append("variant_name_match")
        else:
            tokens = {tok for tok in _TOKEN_SPLIT_RE.split(stem_lower) if tok}
            if any(len(key) >= 3 and key in tokens for key in name_keys):
                score += 25
                reasons.append("token_name_match")

    if depth == 0:
        score += 25
        reasons.append("root_location")
    elif parent_parts_lower in {("bin",), ("usr", "bin")}:
        score += 20
        reasons.append("bin_location")
    elif depth == 1:
        score += 5
        reasons.append("depth_1")
    else:
        score -= 15
        reasons.append("deep_location")

    if is_elf_exec:
        score += 15
        reasons.append("elf_exec")
    elif is_script:
        score += 10
        reasons.append("shebang_script")

    if is_executable_mode:
        score += 5
        reasons.append("executable_bit")

    return BinaryCandidate(
        rel_path=rel_posix,
        score=score,
        confidence=_score_to_confidence(score),
        reasons=tuple(reasons),
        is_elf_exec=is_elf_exec,
        is_script=is_script,
    )


def detect_binary_candidates(
    app_dir: Path,
    *,
    slug: str,
    pretty_name: str = "",
    orig_slug: str = "",
    is_appimage: bool = False,
) -> list[BinaryCandidate]:
    """Scan app_dir and return deterministically ranked executable binary candidates."""
    del is_appimage  # AppRun receives the top-level bonus whenever present.
    root = Path(app_dir)
    if not root.is_dir():
        return []

    resolved_root = Path(os.path.realpath(root))
    hints = _harvest_metadata(root)
    name_keys = _build_name_keys(slug, orig_slug, pretty_name)
    candidates: list[BinaryCandidate] = []

    for cur_str, dirnames, filenames in os.walk(root, followlinks=False):
        cur_path = Path(cur_str)
        rel_cur = cur_path.relative_to(root)
        is_root = rel_cur == Path(".")

        dirnames[:] = sorted(
            d
            for d in dirnames
            if not _is_excluded_dir(d if is_root else (rel_cur / d).as_posix())
        )

        for fname in sorted(filenames):
            rel_posix = fname if is_root else (rel_cur / fname).as_posix()
            if _is_excluded_rel_path(rel_posix):
                continue

            full_path = cur_path / fname
            if full_path.is_symlink():
                try:
                    resolved_target = Path(os.path.realpath(full_path))
                    resolved_target.relative_to(resolved_root)
                except (OSError, ValueError):
                    continue

            try:
                st = full_path.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue

            elf_exec = is_elf_executable(full_path)
            script = False if elf_exec else is_shebang_script(full_path)
            if not elf_exec and not script:
                continue

            candidates.append(
                _score_candidate(
                    rel_posix,
                    is_elf_exec=elf_exec,
                    is_script=script,
                    is_executable_mode=bool(st.st_mode & 0o111),
                    name_keys=name_keys,
                    hints=hints,
                )
            )

    candidates.sort(key=lambda cand: (-cand.score, cand.rel_path.count("/"), cand.rel_path))
    return candidates


def select_primary_binary(
    app_dir: Path,
    *,
    slug: str,
    pretty_name: str = "",
    orig_slug: str = "",
    is_appimage: bool = False,
) -> BinaryCandidate:
    """Return the highest-ranked binary candidate or raise DetectionError if none exist."""
    candidates = detect_binary_candidates(
        app_dir,
        slug=slug,
        pretty_name=pretty_name,
        orig_slug=orig_slug,
        is_appimage=is_appimage,
    )
    if not candidates:
        raise DetectionError(
            "NO_BINARY_FOUND",
            f"No executable binary candidates found in {app_dir} for {slug!r}.",
            details={"app_dir": str(app_dir), "slug": slug},
        )
    return candidates[0]


def evaluate_binary_change(
    old_rel_bin: str | None,
    new_candidate: BinaryCandidate,
) -> BinaryChangeDecision:
    """Evaluate confirmation and unattended-abort policy for a detected binary path."""
    if old_rel_bin == new_candidate.rel_path:
        return BinaryChangeDecision(
            changed=False,
            old_rel_bin=old_rel_bin,
            new_candidate=new_candidate,
            needs_confirmation=False,
            abort_unattended=False,
            reason=f"Binary path unchanged ({new_candidate.rel_path}).",
        )

    if old_rel_bin is None:
        needs_conf = new_candidate.confidence != Confidence.HIGH
        reason = (
            f"Fresh install selected {new_candidate.rel_path} with {new_candidate.confidence.value} confidence."
        )
        return BinaryChangeDecision(
            changed=False,
            old_rel_bin=None,
            new_candidate=new_candidate,
            needs_confirmation=needs_conf,
            abort_unattended=False,
            reason=reason,
        )

    needs_conf = new_candidate.confidence != Confidence.HIGH
    return BinaryChangeDecision(
        changed=True,
        old_rel_bin=old_rel_bin,
        new_candidate=new_candidate,
        needs_confirmation=needs_conf,
        abort_unattended=True,
        reason=(
            f"Primary binary changed from {old_rel_bin} to {new_candidate.rel_path} "
            f"({new_candidate.confidence.value} confidence)."
        ),
    )
