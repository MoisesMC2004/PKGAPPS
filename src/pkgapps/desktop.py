"""FreeDesktop .desktop harvesting, normalization, rendering, and validation."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pkgapps.asar import read_asar_json
from pkgapps.errors import DependencyError, ExtractionError, PackagingError, ValidationError
from pkgapps.models import DesktopMetadata
from pkgapps.validation import validate_slug

# Official FreeDesktop Desktop Menu Specification registered main categories.
MAIN_CATEGORIES: frozenset[str] = frozenset(
    {
        "AudioVideo",
        "Audio",
        "Video",
        "Development",
        "Education",
        "Game",
        "Graphics",
        "Network",
        "Office",
        "Science",
        "Settings",
        "System",
        "Utility",
    }
)

# Official FreeDesktop registered additional categories (subset used for desktop apps).
ADDITIONAL_CATEGORIES: frozenset[str] = frozenset(
    {
        "Building",
        "Debugger",
        "IDE",
        "GUIDesigner",
        "Profiling",
        "RevisionControl",
        "Translation",
        "Calendar",
        "ContactManagement",
        "Database",
        "Dictionary",
        "Chart",
        "Email",
        "Finance",
        "FlowChart",
        "PDA",
        "ProjectManagement",
        "Presentation",
        "Spreadsheet",
        "WordProcessor",
        "2DGraphics",
        "VectorGraphics",
        "RasterGraphics",
        "3DGraphics",
        "Scanning",
        "OCR",
        "Photography",
        "Publishing",
        "Viewer",
        "TextTools",
        "DesktopSettings",
        "HardwareSettings",
        "Printing",
        "PackageManager",
        "Dialup",
        "InstantMessaging",
        "Chat",
        "IRCClient",
        "Feed",
        "FileTransfer",
        "HamRadio",
        "News",
        "P2P",
        "RemoteAccess",
        "Telephony",
        "TelephonyTools",
        "VideoConference",
        "WebBrowser",
        "WebDevelopment",
        "Midi",
        "Mixer",
        "Sequencer",
        "Tuner",
        "TV",
        "AudioVideoEditing",
        "Player",
        "Recorder",
        "DiscBurning",
        "ActionGame",
        "AdventureGame",
        "ArcadeGame",
        "BoardGame",
        "BlocksGame",
        "CardGame",
        "KidsGame",
        "LogicGame",
        "RolePlaying",
        "Shooter",
        "Simulation",
        "SportsGame",
        "StrategyGame",
        "Art",
        "Construction",
        "Music",
        "Languages",
        "ArtificialIntelligence",
        "Astronomy",
        "Biology",
        "Chemistry",
        "ComputerScience",
        "DataVisualization",
        "Economy",
        "Electricity",
        "Geography",
        "Geology",
        "Geoscience",
        "History",
        "Humanities",
        "ImageProcessing",
        "Literature",
        "Maps",
        "Math",
        "NumericalAnalysis",
        "MedicalSoftware",
        "Physics",
        "Robotics",
        "Spirituality",
        "Sports",
        "ParallelComputing",
        "Amusement",
        "Archiving",
        "Compression",
        "Electronics",
        "Emulator",
        "Engineering",
        "FileTools",
        "FileManager",
        "TerminalEmulator",
        "Filesystem",
        "Monitor",
        "Security",
        "Accessibility",
        "Calculator",
        "Clock",
        "TextEditor",
        "Documentation",
        "Adult",
        "Core",
        "KDE",
        "GNOME",
        "XFCE",
        "GTK",
        "Qt",
        "Motif",
        "Java",
        "ConsoleOnly",
    }
)

_SPECIFIC_MAIN_PRIORITY: tuple[str, ...] = (
    "Development",
    "Graphics",
    "AudioVideo",
    "Audio",
    "Video",
    "Game",
    "Science",
    "Education",
    "Office",
    "Network",
    "System",
    "Settings",
    "Utility",
)

_EXCLUDED_WALK_DIRS = frozenset(
    {"node_modules", "extensions", "plugins", "themes", "locales", "docs", "test", "tests"}
)


def normalize_categories(raw: Iterable[str]) -> tuple[str, ...]:
    """Normalize raw categories to exactly ONE main category plus valid additional categories."""
    tokens: list[str] = []
    for item in raw:
        for piece in item.split(";"):
            cleaned = piece.strip()
            if cleaned and cleaned not in tokens:
                tokens.append(cleaned)

    mains = [tok for tok in tokens if tok in MAIN_CATEGORIES]
    additionals = [tok for tok in tokens if tok in ADDITIONAL_CATEGORIES]

    chosen_main = "Utility"
    if mains:
        chosen_main = next(
            (cat for cat in _SPECIFIC_MAIN_PRIORITY if cat in mains),
            mains[0],
        )

    return (chosen_main, *additionals)


def _normalize_mime_types(raw: str) -> tuple[str, ...]:
    items: list[str] = []
    for piece in raw.split(";"):
        cleaned = piece.strip()
        if cleaned:
            normalized = f"{cleaned};"
            if normalized not in items:
                items.append(normalized)
    return tuple(items)


def _sanitize_desktop_value(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").replace("\x00", "").strip()


def parse_desktop_file(path: Path) -> DesktopMetadata:
    """Parse ONLY the [Desktop Entry] section of a .desktop file."""
    target = Path(path)
    text = target.read_text(encoding="utf-8", errors="replace")

    fields: dict[str, str] = {}
    section = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line
            continue
        if section != "[Desktop Entry]":
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in fields:
            fields[key] = val.strip()

    raw_categories = fields.get("Categories", "")
    categories = normalize_categories(raw_categories.split(";")) if raw_categories else ("Utility",)
    mime_types = _normalize_mime_types(fields.get("MimeType", ""))
    terminal = fields.get("Terminal", "").lower() == "true"

    return DesktopMetadata(
        name=_sanitize_desktop_value(fields.get("Name", "")),
        comment=_sanitize_desktop_value(fields.get("Comment", "")),
        categories=categories,
        startup_wm_class=_sanitize_desktop_value(fields.get("StartupWMClass", "")),
        mime_types=mime_types,
        terminal=terminal,
        exec_hint=_sanitize_desktop_value(fields["Exec"]) if "Exec" in fields else None,
        icon_hint=_sanitize_desktop_value(fields["Icon"]) if "Icon" in fields else None,
    )


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_asar_json_safe(asar_path: Path, internal_path: str) -> dict[str, Any] | None:
    if not asar_path.is_file():
        return None
    try:
        return read_asar_json(asar_path, internal_path)
    except (ExtractionError, OSError, ValueError):
        return None


def _harvest_wm_class_from_json(app_dir: Path) -> str:
    sources: list[dict[str, Any] | None] = [
        _read_json_safe(app_dir / "package.json"),
        _read_json_safe(app_dir / "resources" / "app" / "package.json"),
        _read_json_safe(app_dir / "product.json"),
        _read_json_safe(app_dir / "resources" / "app" / "product.json"),
    ]
    asar_path = app_dir / "resources" / "app.asar"
    sources.append(_read_asar_json_safe(asar_path, "package.json"))
    sources.append(_read_asar_json_safe(asar_path, "product.json"))

    for key in ("productName", "applicationName", "name"):
        for data in sources:
            if not isinstance(data, dict):
                continue
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                cleaned = val.strip()
                if key == "name" and cleaned.startswith("@") and "/" in cleaned:
                    cleaned = cleaned.split("/", 1)[1].strip()
                if cleaned:
                    return _sanitize_desktop_value(cleaned)
    return ""


def _find_bundled_desktop_files(app_dir: Path) -> list[Path]:
    found: list[Path] = []
    if not app_dir.is_dir():
        return found
    for cur_str, dirnames, filenames in os.walk(app_dir, followlinks=False):
        cur_path = Path(cur_str)
        rel = cur_path.relative_to(app_dir)
        depth = 0 if rel == Path(".") else len(rel.parts)
        if depth >= 3:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(d for d in dirnames if d.lower() not in _EXCLUDED_WALK_DIRS)
        for fname in sorted(filenames):
            if fname.lower().endswith(".desktop"):
                found.append(cur_path / fname)
    return found


def harvest_desktop_metadata(
    app_dir: Path,
    *,
    slug: str,
    pretty_name: str,
) -> DesktopMetadata:
    """Build DesktopMetadata from bundled .desktop files with JSON/ASAR WMClass fallback."""
    safe_slug = validate_slug(slug)
    root = Path(app_dir)
    desktop_files = _find_bundled_desktop_files(root)

    parsed: DesktopMetadata | None = None
    for df in desktop_files:
        if df.stem.lower() == safe_slug:
            parsed = parse_desktop_file(df)
            break
    if parsed is None and desktop_files:
        parsed = parse_desktop_file(desktop_files[0])

    fallback_wm = _harvest_wm_class_from_json(root) or pretty_name or safe_slug
    if parsed is None:
        return DesktopMetadata(
            name=_sanitize_desktop_value(pretty_name or safe_slug),
            comment=f"{_sanitize_desktop_value(pretty_name or safe_slug)} desktop application",
            categories=("Utility",),
            startup_wm_class=_sanitize_desktop_value(fallback_wm),
            mime_types=(),
            terminal=False,
        )

    return DesktopMetadata(
        name=_sanitize_desktop_value(parsed.name or pretty_name or safe_slug),
        comment=_sanitize_desktop_value(
            parsed.comment or f"{pretty_name or safe_slug} desktop application"
        ),
        categories=normalize_categories(parsed.categories),
        startup_wm_class=_sanitize_desktop_value(parsed.startup_wm_class or fallback_wm),
        mime_types=parsed.mime_types,
        terminal=parsed.terminal,
        exec_hint=parsed.exec_hint,
        icon_hint=parsed.icon_hint,
    )


def escape_desktop_exec_arg(arg: str) -> str:
    """Quote an Exec= argument per FreeDesktop Desktop Entry Spec."""
    if "\x00" in arg or "\n" in arg or "\r" in arg:
        raise ValidationError("INVALID_CHAR", f"Control character in desktop Exec argument: {arg!r}")
    reserved = set(' \t\n"\'\\><~|&;$*?#()`')
    if not any(ch in reserved for ch in arg):
        return arg
    escaped = (
        arg.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def render_desktop_entry(
    slug: str,
    metadata: DesktopMetadata,
    *,
    exec_path: str | None = None,
    has_icon: bool = True,
) -> str:
    """Render a FreeDesktop-compliant .desktop file."""
    safe_slug = validate_slug(slug)
    binary_path = exec_path or f"/usr/bin/{safe_slug}"
    escaped_exec = escape_desktop_exec_arg(binary_path)
    exec_line = escaped_exec if metadata.terminal else f"{escaped_exec} %U"
    icon_value = safe_slug if has_icon else "application-x-executable"
    categories = normalize_categories(metadata.categories)
    categories_str = ";".join(categories) + ";"

    lines = [
        "[Desktop Entry]",
        "Version=1.0",
        "Type=Application",
        f"Name={_sanitize_desktop_value(metadata.name or safe_slug)}",
    ]
    if metadata.comment:
        lines.append(f"Comment={_sanitize_desktop_value(metadata.comment)}")
    lines.extend(
        [
            f"Exec={exec_line}",
            f"TryExec={_sanitize_desktop_value(binary_path)}",
            f"Icon={icon_value}",
            f"Terminal={'true' if metadata.terminal else 'false'}",
            f"Categories={categories_str}",
        ]
    )
    if metadata.startup_wm_class:
        lines.append(f"StartupWMClass={_sanitize_desktop_value(metadata.startup_wm_class)}")
    if metadata.mime_types:
        lines.append(f"MimeType={''.join(metadata.mime_types)}")
    return "\n".join(lines) + "\n"


def validate_desktop_file(
    desktop_path: Path,
    *,
    validator_bin: str = "desktop-file-validate",
) -> None:
    """Validate a .desktop file with desktop-file-validate, rejecting errors AND hints."""
    target = Path(desktop_path)
    try:
        proc = subprocess.run(
            [validator_bin, str(target)],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DependencyError(
            "MISSING_DEPENDENCY",
            f"Required validator {validator_bin!r} not found.",
        ) from exc
    except OSError as exc:
        raise PackagingError("DESKTOP_INVALID", f"Failed executing {validator_bin}: {exc}") from exc

    combined = "\n".join(part.strip() for part in (proc.stdout, proc.stderr) if part.strip())
    if proc.returncode != 0 or combined:
        raise PackagingError(
            "DESKTOP_INVALID",
            f"desktop-file-validate failed for {target}: {combined or f'exit {proc.returncode}'}",
            details={"returncode": proc.returncode, "output": combined},
        )
