"""Magic-byte-validated icon detection, web metadata fallback, and normalization."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from pkgapps.asar import list_asar_files, read_asar_file
from pkgapps.errors import DetectionError, ExtractionError, NetworkError, ValidationError
from pkgapps.models import AppState, IconCandidate
from pkgapps.net import HttpClient
from pkgapps.validation import ensure_within_root, slugify, validate_slug, validate_url

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_ICO_MAGIC = b"\x00\x00\x01\x00"
_HTML_LEAD_RE = re.compile(rb"<!doctype\s+html|<html[\s>/]|<head[\s>/]|<body[\s>/]")
_ICON_EXTENSIONS = (".png", ".svg", ".ico", ".webp")
_MAX_ICON_BYTES = 32 * 1024 * 1024
_MAX_WEB_ICON_BYTES = 10 * 1024 * 1024
_MAX_HTML_BYTES = 2 * 1024 * 1024
_MAX_MANIFEST_BYTES = 512 * 1024

_EXCLUDED_DIRS = frozenset(
    {
        "extensions",
        "plugins",
        "themes",
        "node_modules",
        "locales",
        "docs",
        "doc",
        "test",
        "tests",
        "examples",
        "samples",
        "vendor",
        "third_party",
        "__pycache__",
        "licenses",
        "swiftshader",
        "demo",
        "demos",
        "storybook",
    }
)

_HICOLOR_SIZES = ("scalable", "512x512", "256x256", "128x128", "64x64", "48x48", "32x32")
_ICON_REL_TOKENS = frozenset({"icon", "apple-touch-icon", "apple-touch-icon-precomposed", "mask-icon"})


def _is_html_lead(data: bytes) -> bool:
    sample = data
    if sample.startswith(b"\xef\xbb\xbf"):
        sample = sample[3:]
    lead = sample.lstrip()[:1024].lower()
    if lead.startswith(b"<!doctype") and not lead.startswith(b"<!doctype svg"):
        return True
    return bool(_HTML_LEAD_RE.search(lead))


def _parse_ico_entries(data: bytes) -> list[tuple[int, int, int, int]]:
    """Return ICO directory entries as (index, width, height, size_bytes)."""
    if len(data) < 6 or not data.startswith(_ICO_MAGIC):
        return []
    count = struct.unpack("<H", data[4:6])[0]
    if count == 0 or len(data) < 6 + count * 16:
        return []
    entries: list[tuple[int, int, int, int]] = []
    for idx in range(count):
        off = 6 + idx * 16
        w_byte, h_byte = data[off], data[off + 1]
        bytes_in_res = struct.unpack("<I", data[off + 8 : off + 12])[0]
        width = 256 if w_byte == 0 else w_byte
        height = 256 if h_byte == 0 else h_byte
        entries.append((idx, width, height, bytes_in_res))
    return entries


def validate_image_bytes(
    data: bytes,
    *,
    rsvg_bin: str = "rsvg-convert",
) -> tuple[str, int | None, int | None] | None:
    """Validate image magic bytes (and SVG rasterization via rsvg-convert).

    Returns (format, width, height) or None if empty, HTML, malformed, or unsupported.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    raw = bytes(data)

    if _is_html_lead(raw):
        return None

    # PNG: magic + IHDR chunk dimensions
    if raw.startswith(_PNG_MAGIC):
        if len(raw) < 24 or raw[12:16] != b"IHDR":
            return None
        ihdr_len = struct.unpack(">I", raw[8:12])[0]
        if ihdr_len < 13:
            return None
        width, height = struct.unpack(">II", raw[16:24])
        if width <= 0 or height <= 0:
            return None
        return ("png", width, height)

    # ICO: magic + directory entries (0 byte encodes 256)
    if raw.startswith(_ICO_MAGIC):
        entries = _parse_ico_entries(raw)
        if not entries:
            return None
        max_w = max(e[1] for e in entries)
        max_h = max(e[2] for e in entries)
        return ("ico", max_w, max_h)

    # WEBP: RIFF....WEBP
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ("webp", None, None)

    # SVG: contains <svg (not HTML) and renders to a valid PNG via rsvg-convert
    if b"<svg" in raw.lower() and b"\x00" not in raw[:4096]:
        try:
            proc = subprocess.run(
                [rsvg_bin, "-w", "64", "-h", "64"],
                input=raw,
                capture_output=True,
                shell=False,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode == 0 and proc.stdout.startswith(_PNG_MAGIC):
            return ("svg", None, None)

    return None


def validate_image_file(
    path: Path,
    *,
    rsvg_bin: str = "rsvg-convert",
) -> tuple[str, int | None, int | None] | None:
    """Validate an image file on disk via magic bytes (and rsvg-convert for SVG)."""
    target = Path(path)
    try:
        if not target.is_file():
            return None
        size = target.stat().st_size
        if size <= 0 or size > _MAX_ICON_BYTES:
            return None
        data = target.read_bytes()
    except OSError:
        return None
    return validate_image_bytes(data, rsvg_bin=rsvg_bin)


def normalize_icon(
    src_path: Path,
    dest_dir: Path,
    slug: str,
    *,
    magick_bin: str = "magick",
    rsvg_bin: str = "rsvg-convert",
) -> Path:
    """Normalize a validated icon into dest_dir/<slug>.svg or 256x256 PNG."""
    safe_slug = validate_slug(slug)
    src = Path(src_path)
    info = validate_image_file(src, rsvg_bin=rsvg_bin)
    if info is None:
        raise DetectionError("INVALID_ICON", f"Invalid or unsupported icon file: {src}")

    fmt, width, height = info
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)

    if fmt == "svg":
        out = dest / f"{safe_slug}.svg"
        if Path(os.path.realpath(src)) != Path(os.path.realpath(out)):
            tmp_out = dest / f".{safe_slug}.svg.tmp"
            tmp_out.write_bytes(src.read_bytes())
            os.chmod(tmp_out, 0o644)
            os.replace(tmp_out, out)
        else:
            os.chmod(out, 0o644)
        return out

    out = dest / f"{safe_slug}.png"
    if fmt == "png" and width is not None and height is not None and 64 <= width == height <= 1024:
        if Path(os.path.realpath(src)) != Path(os.path.realpath(out)):
            tmp_out = dest / f".{safe_slug}.png.tmp"
            shutil.copyfile(src, tmp_out)
            os.chmod(tmp_out, 0o644)
            os.replace(tmp_out, out)
        else:
            os.chmod(out, 0o644)
        return out

    source_spec = str(src)
    if fmt == "ico":
        entries = _parse_ico_entries(src.read_bytes())
        if not entries:
            raise DetectionError("INVALID_ICON", f"Corrupt ICO directory in {src}")
        best_entry = max(entries, key=lambda e: (e[1] * e[2], e[3], -e[0]))
        source_spec = f"{src}[{best_entry[0]}]"

    tmp_out = dest / f".{safe_slug}.png.tmp"
    cmd = [
        magick_bin,
        source_spec,
        "-background",
        "none",
        "-resize",
        "256x256",
        "-gravity",
        "center",
        "-extent",
        "256x256",
        f"PNG32:{tmp_out}",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _unlink_quietly(tmp_out)
        raise DetectionError("INVALID_ICON", f"Failed to run {magick_bin} on {src}: {exc}") from exc

    if proc.returncode != 0:
        _unlink_quietly(tmp_out)
        detail = (proc.stderr or proc.stdout).strip()
        raise DetectionError(
            "INVALID_ICON",
            f"Image conversion failed for {src} ({magick_bin} exit {proc.returncode}): {detail}",
        )

    out_info = validate_image_file(tmp_out, rsvg_bin=rsvg_bin)
    if out_info is None or out_info[0] != "png":
        _unlink_quietly(tmp_out)
        raise DetectionError("INVALID_ICON", f"Normalized icon output is invalid: {tmp_out}")

    os.chmod(tmp_out, 0o644)
    os.replace(tmp_out, out)
    return out


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _build_match_slugs(slug: str, orig_slug: str, pretty_name: str) -> set[str]:
    names: set[str] = set()
    for raw in (slug, orig_slug, pretty_name):
        if raw:
            low = raw.strip().lower()
            if low:
                names.add(low)
            normalized = slugify(raw)
            if normalized:
                names.add(normalized)
    return names


def _score_dimensions_and_format(fmt: str, width: int | None, height: int | None) -> int:
    score = 0
    if fmt == "svg":
        score += 35
    elif fmt == "png" and width is not None and height is not None:
        if width == height:
            if width >= 256:
                score += 40
            elif width >= 128:
                score += 30
            elif width >= 64:
                score += 20
    elif fmt == "ico" and width is not None and height is not None:
        if max(width, height) >= 128:
            score += 20

    if fmt in {"png", "ico"} and width is not None and height is not None:
        if max(width, height) < 32:
            score -= 40
        if min(width, height) > 0 and (max(width, height) / min(width, height)) > 1.8:
            score -= 50
    return score


def _score_candidate(
    *,
    source_kind: str,
    rel_path: str,
    fmt: str,
    width: int | None,
    height: int | None,
    match_slugs: set[str],
    is_asar_root: bool = False,
) -> int:
    low = rel_path.lower().replace("\\", "/")
    basename = os.path.basename(low)
    stem = os.path.splitext(basename)[0]
    norm_stem = slugify(stem)

    score = _score_dimensions_and_format(fmt, width, height)

    if source_kind == "diricon":
        score += 110
    elif source_kind == "desktop":
        score += 95

    if "resources/linux/" in low:
        score += 80
    if any(seg in low for seg in ("hicolor/scalable", "hicolor/256x256", "hicolor/512x512")):
        score += 75
    if "pixmaps/" in low:
        score += 65

    if is_asar_root:
        if basename in {"icon.png", "icon.svg"}:
            score += 90
        elif basename == "icon.ico":
            score += 75

    if stem in match_slugs or (norm_stem and norm_stem in match_slugs):
        score += 50
    elif any(token in stem for token in ("icon", "app", "logo")):
        score += 20

    return score


def _is_excluded_rel(rel_posix: str) -> bool:
    parts = [p.lower() for p in rel_posix.split("/")[:-1]]
    return any(part in _EXCLUDED_DIRS for part in parts)


def _is_relevant_package_path(rel_posix: str, match_slugs: set[str]) -> bool:
    low = rel_posix.lower().replace("\\", "/")
    parts = low.split("/")
    if any(seg in low for seg in ("resources/linux/", "/hicolor/", "/pixmaps/", "/icons/")):
        return True
    if low.startswith(("hicolor/", "pixmaps/", "icons/")):
        return True
    if len(parts) <= 3:
        return True
    stem = os.path.splitext(parts[-1])[0]
    norm_stem = slugify(stem)
    if stem in match_slugs or (norm_stem and norm_stem in match_slugs):
        return True
    return any(token in stem for token in ("icon", "app", "logo"))


def _is_relevant_asar_path(rel_posix: str, match_slugs: set[str]) -> bool:
    low = rel_posix.lower().replace("\\", "/")
    if "/" not in low:
        return True
    if any(seg in low for seg in ("resources/linux/", "hicolor/", "pixmaps/")):
        return True
    stem = os.path.splitext(os.path.basename(low))[0]
    norm_stem = slugify(stem)
    if stem in match_slugs or (norm_stem and norm_stem in match_slugs):
        return True
    return any(token in stem for token in ("icon", "app", "logo"))


def _parse_desktop_icon_entry(desktop_path: Path) -> str | None:
    """Parse Icon= inside [Desktop Entry] without configparser interpolation issues."""
    try:
        text = desktop_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_desktop_entry = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_desktop_entry = line == "[Desktop Entry]"
            continue
        if in_desktop_entry and line.startswith("Icon="):
            value = line.split("=", 1)[1].strip()
            return value or None
    return None


def _resolve_desktop_icon(app_dir: Path, icon_value: str) -> list[Path]:
    """Return candidate paths inside app_dir matching a .desktop Icon= value."""
    candidates: list[Path] = []
    if "/" in icon_value or icon_value.lower().endswith(_ICON_EXTENSIONS):
        raw_path = Path(icon_value)
        rel = raw_path.relative_to("/") if raw_path.is_absolute() else raw_path
        if raw_path.is_absolute():
            # Keep absolute path check against app_dir directly so escaping absolute paths fail.
            candidates.append(raw_path)
        else:
            candidates.append(app_dir / rel)
        return candidates

    for ext in _ICON_EXTENSIONS:
        candidates.append(app_dir / f"{icon_value}{ext}")
        for size in _HICOLOR_SIZES:
            candidates.append(app_dir / "usr" / "share" / "icons" / "hicolor" / size / "apps" / f"{icon_value}{ext}")
            candidates.append(app_dir / "share" / "icons" / "hicolor" / size / "apps" / f"{icon_value}{ext}")
        candidates.append(app_dir / "usr" / "share" / "pixmaps" / f"{icon_value}{ext}")
        candidates.append(app_dir / "share" / "pixmaps" / f"{icon_value}{ext}")
        candidates.append(app_dir / "icons" / f"{icon_value}{ext}")
        candidates.append(app_dir / "resources" / "linux" / f"{icon_value}{ext}")
        candidates.append(app_dir / "resources" / "app" / "resources" / "linux" / f"{icon_value}{ext}")
    return candidates


def _write_staged_bytes(staging_dir: Path, subdir: str, filename_hint: str, data: bytes) -> Path:
    target_dir = staging_dir / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()[:12]
    safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(filename_hint)).strip("._") or "icon"
    out = target_dir / f"{digest}_{safe_base}"
    out.write_bytes(data)
    os.chmod(out, 0o644)
    return out


class _HeadIconParser(HTMLParser):
    """Collect only <link rel='*icon*'> and <link rel='manifest'> inside <head>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._head_depth = 0
        self._body_depth = 0
        self.icon_links: list[tuple[str, str]] = []
        self.manifest_links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_low = tag.lower()
        if tag_low == "head":
            self._head_depth += 1
            return
        if tag_low == "body":
            self._body_depth += 1
            return
        if tag_low != "link" or self._head_depth <= 0 or self._body_depth > 0:
            return
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
        href = attr_map.get("href", "")
        if not href:
            return
        rel_raw = attr_map.get("rel", "").lower()
        rel_tokens = set(rel_raw.split())
        if rel_tokens & _ICON_REL_TOKENS:
            self.icon_links.append((href, rel_raw))
        if "manifest" in rel_tokens:
            self.manifest_links.append(href)

    def handle_endtag(self, tag: str) -> None:
        tag_low = tag.lower()
        if tag_low == "head" and self._head_depth > 0:
            self._head_depth -= 1
        elif tag_low == "body" and self._body_depth > 0:
            self._body_depth -= 1


def _detect_web_icon_candidates(
    source_url: str,
    http_client: HttpClient,
    *,
    staging_dir: Path | None,
    rsvg_bin: str,
) -> list[IconCandidate]:
    try:
        validate_url(source_url, allow_http=http_client.allow_http)
        page_resp = http_client.fetch_text(source_url, max_bytes=_MAX_HTML_BYTES)
    except (NetworkError, ValidationError):
        return []

    base_url = page_resp.url or source_url
    html_text = page_resp.body.decode("utf-8", errors="replace")
    parser = _HeadIconParser()
    parser.feed(html_text)
    parser.close()

    ordered_urls: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    def _add_url(raw_href: str, rel_kind: str, origin_base: str) -> None:
        resolved = urljoin(origin_base, raw_href)
        if resolved in seen_urls:
            return
        try:
            validate_url(resolved, allow_http=http_client.allow_http)
        except ValidationError:
            return
        seen_urls.add(resolved)
        ordered_urls.append((resolved, rel_kind))

    for href, rel_raw in parser.icon_links:
        _add_url(href, rel_raw, base_url)

    for manifest_href in parser.manifest_links:
        manifest_url = urljoin(base_url, manifest_href)
        try:
            validate_url(manifest_url, allow_http=http_client.allow_http)
            manifest_data, manifest_resp = http_client.fetch_json(manifest_url, max_bytes=_MAX_MANIFEST_BYTES)
        except (NetworkError, ValidationError):
            continue
        if isinstance(manifest_data, dict) and isinstance(manifest_data.get("icons"), list):
            for entry in manifest_data["icons"]:
                if isinstance(entry, dict) and isinstance(entry.get("src"), str) and entry["src"].strip():
                    _add_url(entry["src"].strip(), "manifest", manifest_resp.url or manifest_url)

    if not ordered_urls:
        parts = urlsplit(base_url)
        if parts.scheme and parts.netloc:
            origin = f"{parts.scheme}://{parts.netloc}"
            for fallback in ("/favicon.svg", "/favicon.png", "/favicon.ico"):
                _add_url(fallback, "favicon-probe", origin)

    results: list[IconCandidate] = []
    for icon_url, rel_kind in ordered_urls:
        try:
            icon_resp = http_client.fetch_text(icon_url, max_bytes=_MAX_WEB_ICON_BYTES)
        except (NetworkError, ValidationError):
            continue
        info = validate_image_bytes(icon_resp.body, rsvg_bin=rsvg_bin)
        if info is None:
            continue
        fmt, width, height = info
        score = 50 + _score_dimensions_and_format(fmt, width, height)
        if "apple-touch-icon" in rel_kind:
            score += 10
        local_path: Path | None = None
        if staging_dir is not None:
            hint_name = os.path.basename(urlsplit(icon_url).path) or f"icon.{fmt}"
            if not hint_name.lower().endswith(f".{fmt}"):
                hint_name = f"{os.path.splitext(hint_name)[0]}.{fmt}"
            local_path = _write_staged_bytes(staging_dir, "web", hint_name, icon_resp.body)
        results.append(
            IconCandidate(
                source_kind="web_meta",
                source_ref=icon_url,
                local_temp_path=local_path,
                ext=fmt,
                score=score,
                width=width,
                height=height,
            )
        )

    results.sort(key=lambda c: (-c.score, c.source_ref))
    return results


def detect_icon_candidates(
    app_dir: Path,
    *,
    slug: str,
    pretty_name: str = "",
    orig_slug: str = "",
    existing_state: AppState | None = None,
    refresh_icon: bool = False,
    source_url: str | None = None,
    http_client: HttpClient | None = None,
    staging_dir: Path | None = None,
    rsvg_bin: str = "rsvg-convert",
) -> list[IconCandidate]:
    """Detect and rank validated icon candidates from pinned state, package, ASAR, or web head metadata."""
    # Priority 1: pinned icon persistence
    if (
        existing_state is not None
        and existing_state.icon_pinned
        and existing_state.icon_path
        and not refresh_icon
    ):
        pinned_path = Path(existing_state.icon_path)
        info = validate_image_file(pinned_path, rsvg_bin=rsvg_bin)
        if info is not None:
            fmt, width, height = info
            return [
                IconCandidate(
                    source_kind="pinned",
                    source_ref=existing_state.icon_path,
                    local_temp_path=pinned_path,
                    ext=fmt,
                    score=1000,
                    width=width,
                    height=height,
                )
            ]

    root = Path(app_dir)
    match_slugs = _build_match_slugs(slug, orig_slug, pretty_name)
    candidates_by_ref: dict[str, IconCandidate] = {}

    def _record(cand: IconCandidate) -> None:
        prev = candidates_by_ref.get(cand.source_ref)
        if prev is None or cand.score > prev.score:
            candidates_by_ref[cand.source_ref] = cand

    if root.is_dir():
        resolved_root = Path(os.path.realpath(root))
        seen_realpaths: dict[Path, IconCandidate] = {}

        def _record_local(
            source_kind: str,
            source_ref: str,
            safe_path: Path,
            fmt: str,
            width: int | None,
            height: int | None,
        ) -> None:
            score = _score_candidate(
                source_kind=source_kind,
                rel_path=source_ref,
                fmt=fmt,
                width=width,
                height=height,
                match_slugs=match_slugs,
            )
            cand = IconCandidate(
                source_kind=source_kind,
                source_ref=source_ref,
                local_temp_path=safe_path,
                ext=fmt,
                score=score,
                width=width,
                height=height,
            )
            prev_real = seen_realpaths.get(safe_path)
            if prev_real is not None:
                if cand.score <= prev_real.score:
                    return
                candidates_by_ref.pop(prev_real.source_ref, None)
            seen_realpaths[safe_path] = cand
            _record(cand)

        # Priority 2a: .DirIcon at package root
        dir_icon = root / ".DirIcon"
        if dir_icon.is_symlink() or dir_icon.exists():
            try:
                safe_dir_icon = ensure_within_root(dir_icon, root, min_depth=1)
            except ValidationError:
                safe_dir_icon = None
            if safe_dir_icon is not None and safe_dir_icon.is_file():
                info = validate_image_file(safe_dir_icon, rsvg_bin=rsvg_bin)
                if info is not None:
                    fmt, width, height = info
                    _record_local("diricon", ".DirIcon", safe_dir_icon, fmt, width, height)

        # Priority 2b & 3: walk package tree once (skipping excluded directories and symlinks)
        asar_files: list[Path] = []
        desktop_files: list[Path] = []

        for current_dir, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d.lower() not in _EXCLUDED_DIRS)
            curr_path = Path(current_dir)
            for fname in sorted(filenames):
                full_path = curr_path / fname
                try:
                    safe_path = ensure_within_root(full_path, root, min_depth=1)
                except ValidationError:
                    continue
                if not safe_path.is_file():
                    continue
                rel_posix = full_path.relative_to(root).as_posix()
                low_name = fname.lower()

                if low_name.endswith(".desktop"):
                    desktop_files.append(safe_path)
                    continue
                if low_name == "app.asar":
                    asar_files.append(safe_path)
                    continue
                if not low_name.endswith(_ICON_EXTENSIONS):
                    continue
                if not _is_relevant_package_path(rel_posix, match_slugs):
                    continue
                info = validate_image_file(safe_path, rsvg_bin=rsvg_bin)
                if info is None:
                    continue
                fmt, width, height = info
                source_kind = "unpacked_asar" if "app.asar.unpacked" in rel_posix.lower() else "package"
                _record_local(source_kind, rel_posix, safe_path, fmt, width, height)

        # Resolve bundled .desktop Icon= entries inside app_dir
        for desktop_path in desktop_files:
            icon_val = _parse_desktop_icon_entry(desktop_path)
            if not icon_val:
                continue
            for cand_path in _resolve_desktop_icon(root, icon_val):
                if not (cand_path.is_symlink() or cand_path.exists()):
                    continue
                try:
                    safe_path = ensure_within_root(cand_path, root, min_depth=1)
                except ValidationError:
                    continue
                if not safe_path.is_file():
                    continue
                info = validate_image_file(safe_path, rsvg_bin=rsvg_bin)
                if info is None:
                    continue
                fmt, width, height = info
                rel_posix = safe_path.relative_to(resolved_root).as_posix()
                _record_local("desktop", rel_posix, safe_path, fmt, width, height)

        # Scan ASAR archives (including resources/app.asar)
        for asar_path in asar_files:
            try:
                entries = list_asar_files(asar_path)
            except ExtractionError:
                continue
            for rel_entry in entries:
                if _is_excluded_rel(rel_entry):
                    continue
                if not rel_entry.lower().endswith(_ICON_EXTENSIONS):
                    continue
                if not _is_relevant_asar_path(rel_entry, match_slugs):
                    continue
                try:
                    data = read_asar_file(asar_path, rel_entry)
                except ExtractionError:
                    continue
                if data is None:
                    continue
                info = validate_image_bytes(data, rsvg_bin=rsvg_bin)
                if info is None:
                    continue
                fmt, width, height = info
                is_root_entry = "/" not in rel_entry
                score = _score_candidate(
                    source_kind="asar",
                    rel_path=rel_entry,
                    fmt=fmt,
                    width=width,
                    height=height,
                    match_slugs=match_slugs,
                    is_asar_root=is_root_entry,
                )
                staged_path: Path | None = None
                if staging_dir is not None:
                    staged_path = _write_staged_bytes(staging_dir, "asar", os.path.basename(rel_entry), data)
                _record(
                    IconCandidate(
                        source_kind="asar",
                        source_ref=f"asar:{rel_entry}",
                        local_temp_path=staged_path,
                        ext=fmt,
                        score=score,
                        width=width,
                        height=height,
                    )
                )

    candidates = list(candidates_by_ref.values())
    if candidates:
        candidates.sort(key=lambda c: (-c.score, c.source_ref))
        return candidates

    # Priority 4: web <head> metadata fallback ONLY when no local candidates exist
    if source_url and http_client is not None:
        return _detect_web_icon_candidates(
            source_url,
            http_client,
            staging_dir=staging_dir,
            rsvg_bin=rsvg_bin,
        )

    return []


def select_best_icon(
    app_dir: Path,
    *,
    slug: str,
    pretty_name: str = "",
    orig_slug: str = "",
    existing_state: AppState | None = None,
    refresh_icon: bool = False,
    source_url: str | None = None,
    http_client: HttpClient | None = None,
    staging_dir: Path | None = None,
    rsvg_bin: str = "rsvg-convert",
) -> IconCandidate | None:
    """Return the top-ranked validated IconCandidate, or None if none found."""
    candidates = detect_icon_candidates(
        app_dir,
        slug=slug,
        pretty_name=pretty_name,
        orig_slug=orig_slug,
        existing_state=existing_state,
        refresh_icon=refresh_icon,
        source_url=source_url,
        http_client=http_client,
        staging_dir=staging_dir,
        rsvg_bin=rsvg_bin,
    )
    return candidates[0] if candidates else None
