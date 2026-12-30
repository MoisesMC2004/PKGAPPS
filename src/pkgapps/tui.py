"""Omarchy-styled TrueColor TUI primitives and TTY-safe InteractiveTuiPrompter."""

from __future__ import annotations

import os
import re
import select
import shutil
import subprocess
import sys
import termios
import tty
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

from pkgapps.models import BinaryCandidate, IconCandidate
from pkgapps.validation import validate_slug
from pkgapps.workflows import InstallReviewDecision

# Omarchy TrueColor palette (Catppuccin Mocha + Cyan->Purple header gradient)
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_DIM = "\033[38;2;108;112;134m"
C_TEXT = "\033[38;2;205;214;244m"
C_SUBTEXT = "\033[38;2;166;173;200m"
C_BORDER = "\033[38;2;116;199;236m"
C_CYAN = "\033[38;2;0;240;255m"
C_PURPLE = "\033[38;2;168;85;247m"
C_GREEN = "\033[38;2;166;227;161m"
C_YELLOW = "\033[38;2;249;226;175m"
C_RED = "\033[38;2;243;139;168m"
C_BLUE = "\033[38;2;137;180;250m"

BTN_ACTIVE = "\033[48;2;166;227;161m\033[38;2;17;17;27m\033[1m"
BTN_WARN_ACTIVE = "\033[48;2;243;139;168m\033[38;2;17;17;27m\033[1m"
BTN_INACTIVE = "\033[38;2;205;214;244m"
ROW_ACTIVE_BG = "\033[48;2;30;30;46m"

_GRADIENT = (
    "\033[38;2;0;242;254m",
    "\033[38;2;45;205;253m",
    "\033[38;2;90;165;251m",
    "\033[38;2;130;125;249m",
    "\033[38;2;168;85;247m",
    "\033[38;2;192;58;242m",
)

_BANNER_LINES = (
    "██████╗ ██╗  ██╗ ██████╗  █████╗ ██████╗ ██████╗ ███████╗",
    "██╔══██╗██║ ██╔╝██╔════╝ ██╔══██╗██╔══██╗██╔══██╗██╔════╝",
    "██████╔╝█████╔╝ ██║  ███╗███████║██████╔╝██████╔╝███████╗",
    "██╔═══╝ ██╔═██╗ ██║   ██║██╔══██║██╔═══╝ ██╔═══╝ ╚════██║",
    "██║     ██║  ██╗╚██████╔╝██║  ██║██║     ██║     ███████║",
    "╚═╝     ╚═╝  ╚═╝ ╚═════╝ ╚═╝  ╚═╝╚═╝     ╚═╝     ╚══════╝",
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_TOKEN_RE = re.compile(r"(\x1b\[[0-9;?]*[ -/]*[@-~])")


def is_tty(stream: TextIO | None = None) -> bool:
    """Return True iff stream is an interactive TTY and PKGAPPS_NO_TTY is not set."""
    if os.environ.get("PKGAPPS_NO_TTY") == "1":
        return False
    target = sys.stdout if stream is None else stream
    check = getattr(target, "isatty", None)
    return bool(check and check())


@contextmanager
def hidden_cursor(*, stream: TextIO | None = None) -> Iterator[None]:
    """Hide/restore terminal cursor ONLY when writing to a real TTY."""
    target = sys.stdout if stream is None else stream
    tty_active = is_tty(target)
    if tty_active:
        target.write("\033[?25l")
        target.flush()
    try:
        yield
    finally:
        if tty_active:
            target.write("\033[?25h")
            target.flush()


def strip_ansi(text: str) -> str:
    """Strip ANSI CSI escape sequences cleanly without interpreting backslashes."""
    return _ANSI_RE.sub("", text)


def _char_width(ch: str) -> int:
    if not ch or ch in {"\ufe0f", "\ufe0e", "\u200d"}:
        return 0
    if unicodedata.combining(ch):
        return 0
    code = ord(ch)
    if code < 32 or (0x7F <= code < 0xA0):
        return 0
    if code >= 0x1F000 or unicodedata.east_asian_width(ch) in {"W", "F"}:
        return 2
    return 1


def visual_width(text: str) -> int:
    """Compute visible terminal column width after removing ANSI escapes."""
    clean = strip_ansi(text)
    return sum(_char_width(ch) for ch in clean)


def truncate_visual(text: str, max_cols: int, *, ellipsis: str = "…") -> str:
    """Truncate text (preserving ANSI sequences) so visible width <= max_cols."""
    if max_cols <= 0:
        return ""
    if visual_width(text) <= max_cols:
        return text

    ell_w = visual_width(ellipsis)
    limit = max(0, max_cols - (ell_w if max_cols > ell_w else 0))
    out: list[str] = []
    used = 0
    saw_ansi = False

    for token in _TOKEN_RE.split(text):
        if not token:
            continue
        if _ANSI_RE.fullmatch(token):
            saw_ansi = True
            out.append(token)
            continue
        done = False
        for ch in token:
            cw = _char_width(ch)
            if used + cw > limit:
                done = True
                break
            out.append(ch)
            used += cw
        if done:
            break

    if max_cols > ell_w:
        out.append(ellipsis)
    if saw_ansi:
        out.append(C_RESET)
    return "".join(out)


def _pad_cell(text: str, width: int) -> str:
    trimmed = truncate_visual(text, width)
    gap = max(0, width - visual_width(trimmed))
    return f"{trimmed}{' ' * gap}"


def render_banner(
    subtitle: str = "Universal precompiled archive (.tar.*) & AppImage manager for Pacman",
    *,
    max_width: int | None = None,
    use_color: bool = True,
) -> str:
    """Render the Omarchy gradient ASCII banner, degrading cleanly when narrow or colorless."""
    cols = max_width if max_width is not None else shutil.get_terminal_size((80, 24)).columns
    lines: list[str] = []
    if cols >= 60:
        for color, line in zip(_GRADIENT, _BANNER_LINES):
            body = truncate_visual(line, max(1, cols - 2))
            lines.append(f"  {color}{body}{C_RESET}" if use_color else f"  {body}")
    else:
        title = truncate_visual("PKGAPPS", cols)
        lines.append(f"{C_BOLD}{C_CYAN}{title}{C_RESET}" if use_color else title)

    tag = truncate_visual(":: PRECOMPILED ARCHIVE (.TAR.*) & APPIMAGE SYSTEM MANAGER ::", max(1, cols - 2))
    sub = truncate_visual(subtitle, max(1, cols - 2))
    if use_color:
        lines.append(f"  {C_CYAN}{tag}{C_RESET}")
        lines.append(f"  {C_TEXT}{sub}{C_RESET}")
    else:
        lines.append(f"  {tag}")
        lines.append(f"  {sub}")
    return "\n".join(lines)


def render_table(
    title: str,
    rows: Sequence[tuple[str, str]],
    *,
    max_width: int | None = None,
    use_color: bool = True,
) -> str:
    """Render an ASCII key/value table strictly bounded to max_width visible columns."""
    cols = max_width if max_width is not None else shutil.get_terminal_size((80, 24)).columns
    cols = max(20, cols)
    # Border overhead: "+ " + field + " | " + value + " +" = 7 chars.
    inner_budget = max(8, cols - 7)
    natural_f = max([visual_width("Field"), *(visual_width(k.replace("\n", " ")) for k, _ in rows)], default=5)
    natural_v = max([visual_width("Value"), *(visual_width(v.replace("\n", " ")) for _, v in rows)], default=5)

    if natural_f + natural_v > inner_budget:
        field_w = min(max(6, inner_budget // 3), natural_f)
        val_w = max(4, inner_budget - field_w)
    else:
        field_w = natural_f
        val_w = natural_v

    sep_plain = f"+{'-' * (field_w + 2)}+{'-' * (val_w + 2)}+"
    sep = f"{C_BORDER}{sep_plain}{C_RESET}" if use_color else sep_plain

    out: list[str] = []
    if title:
        clean_title = truncate_visual(title.replace("\r", "").replace("\n", " "), cols)
        out.append(f"{C_BOLD}{C_CYAN}{clean_title}{C_RESET}" if use_color else clean_title)

    out.append(sep)
    header_f = _pad_cell("Field", field_w)
    header_v = _pad_cell("Value", val_w)
    if use_color:
        out.append(
            f"{C_BORDER}|{C_RESET} {C_SUBTEXT}{header_f}{C_RESET} {C_BORDER}|{C_RESET} "
            f"{C_SUBTEXT}{header_v}{C_RESET} {C_BORDER}|{C_RESET}"
        )
    else:
        out.append(f"| {header_f} | {header_v} |")
    out.append(sep)

    for key, val in rows:
        k_clean = key.replace("\r", "").replace("\n", " ")
        v_clean = val.replace("\r", "").replace("\n", " ")
        k_cell = _pad_cell(k_clean, field_w)
        v_cell = _pad_cell(v_clean, val_w)
        if use_color:
            out.append(
                f"{C_BORDER}|{C_RESET} {C_TEXT}{k_cell}{C_RESET} {C_BORDER}|{C_RESET} "
                f"{C_TEXT}{v_cell}{C_RESET} {C_BORDER}|{C_RESET}"
            )
        else:
            out.append(f"| {k_cell} | {v_cell} |")
    out.append(sep)
    return "\n".join(out)


def detect_graphics_protocol(env: Mapping[str, str] | None = None) -> str:
    """Detect terminal graphics protocol for Chafa ('sixels', 'kitty', or 'symbols')."""
    source = os.environ if env is None else env
    term = (source.get("TERM") or "").lower()
    if term == "foot" or source.get("FOOT_TERMINAL"):
        return "sixels"
    if (
        source.get("KITTY_WINDOW_ID")
        or term == "xterm-kitty"
        or source.get("GHOSTTY_RESOURCES_DIR")
        or term == "xterm-ghostty"
        or "wezterm" in term
    ):
        return "kitty"
    return "symbols"


def render_icon_preview(icon_path: Path, *, size: int = 16, stream: TextIO | None = None) -> str:
    """Render icon preview via Chafa when installed and output is a TTY."""
    if not is_tty(stream) or not icon_path.is_file():
        return ""
    chafa = shutil.which("chafa")
    if chafa is None:
        return ""
    proto = detect_graphics_protocol()
    proc = subprocess.run(
        [chafa, f"--format={proto}", f"--size={size}x{size}", str(icon_path)],
        shell=False,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return proc.stdout if proc.returncode == 0 else ""


def _read_key(stdin: TextIO) -> str:
    fd = stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = os.read(fd, 1).decode("utf-8", errors="replace")
        if ch == "\x1b":
            if select.select([fd], [], [], 0.05)[0]:
                seq = os.read(fd, 2).decode("utf-8", errors="replace")
                return {
                    "[A": "UP",
                    "[B": "DOWN",
                    "[C": "RIGHT",
                    "[D": "LEFT",
                }.get(seq, "ESC")
            return "ESC"
        if ch in {"\r", "\n"}:
            return "ENTER"
        if ch == "\x03":
            return "ESC"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


class InteractiveTuiPrompter:
    """Omarchy-inspired TTY Prompter (degrades to line prompts when non-TTY)."""

    def __init__(self, *, stdin: TextIO | None = None, stdout: TextIO | None = None, stderr: TextIO | None = None) -> None:
        self._stdin = sys.stdin if stdin is None else stdin
        self._stdout = sys.stdout if stdout is None else stdout
        self._stderr = sys.stderr if stderr is None else stderr

    def _color(self) -> bool:
        return is_tty(self._stdout)

    def _clear(self) -> None:
        if is_tty(self._stdout):
            self._stdout.write("\033[2J\033[H")
            self._stdout.flush()

    def info(self, msg: str) -> None:
        prefix = f"{C_CYAN}::{C_RESET} " if self._color() else ":: "
        self._stdout.write(f"{prefix}{msg}\n")
        self._stdout.flush()

    def warn(self, msg: str) -> None:
        prefix = f"{C_YELLOW}!{C_RESET} " if self._color() else "warning: "
        self._stderr.write(f"{prefix}{msg}\n")
        self._stderr.flush()

    def error(self, msg: str) -> None:
        prefix = f"{C_RED}✗{C_RESET} " if self._color() else "error: "
        self._stderr.write(f"{prefix}{msg}\n")
        self._stderr.flush()

    def show_table(self, title: str, rows: Sequence[tuple[str, str]]) -> None:
        self._stdout.write(render_table(title, rows, use_color=self._color()) + "\n")
        self._stdout.flush()

    def prompt_text(self, label: str, default: str = "") -> str | None:
        suffix = f" [{default}]" if default else ""
        self._stdout.write(f"{label}{suffix}: ")
        self._stdout.flush()
        raw = self._stdin.readline()
        if raw == "":
            return None
        val = raw.strip()
        return val or default or None

    def confirm(self, question: str, *, default: bool = False) -> bool:
        hint = "[Y/n]" if default else "[y/N]"
        self._stdout.write(f"{question} {hint}: ")
        self._stdout.flush()
        raw = self._stdin.readline().strip().lower()
        if not raw:
            return default
        return raw in {"y", "yes"}

    def prompt_buttons(
        self,
        title: str,
        buttons: Sequence[str],
        *,
        hint: str = "",
        shortcuts: Mapping[str, str] | None = None,
    ) -> tuple[int, str | None]:
        """Horizontal button selector returning (selected_index, shortcut_key_or_None)."""
        if not buttons:
            return -1, None
        if not (is_tty(self._stdin) and is_tty(self._stdout)):
            for idx, label in enumerate(buttons):
                self._stdout.write(f"  {idx + 1}. {label}\n")
            self._stdout.flush()
            raw = self._stdin.readline().strip().lower()
            if shortcuts and raw in shortcuts:
                return -1, raw
            if raw in {"", "q"}:
                return -1, "q"
            if raw.isdigit() and 1 <= int(raw) <= len(buttons):
                return int(raw) - 1, None
            return -1, None

        idx = 0
        with hidden_cursor(stream=self._stdout):
            while True:
                rendered_btns = []
                for bi, label in enumerate(buttons):
                    if bi == idx:
                        style = BTN_WARN_ACTIVE if label.lower() in {"delete", "quit"} else BTN_ACTIVE
                        rendered_btns.append(f"{style}  {label}  {C_RESET}")
                    else:
                        rendered_btns.append(f"{BTN_INACTIVE}[ {label} ]{C_RESET}")
                self._stdout.write(f"\r\033[2K  {C_TEXT}{title}{C_RESET}  " + "  ".join(rendered_btns))
                if hint:
                    cols = shutil.get_terminal_size((80, 24)).columns
                    self._stdout.write(f"\n\r\033[2K  {C_DIM}{truncate_visual(hint, max(1, cols - 4))}{C_RESET}\033[1A")
                self._stdout.flush()

                key = _read_key(self._stdin)
                if key in {"LEFT", "h"}:
                    idx = (idx - 1) % len(buttons)
                elif key in {"RIGHT", "l"}:
                    idx = (idx + 1) % len(buttons)
                elif key == "ENTER":
                    self._stdout.write("\n\n")
                    self._stdout.flush()
                    return idx, None
                elif key in {"ESC", "q"}:
                    self._stdout.write("\n\n")
                    self._stdout.flush()
                    return -1, "q"
                elif shortcuts and key.lower() in shortcuts:
                    self._stdout.write("\n\n")
                    self._stdout.flush()
                    return -1, key.lower()

    def select_one(self, title: str, options: Sequence[str], *, default: int = 0) -> int | None:
        if not options:
            return None
        if not (is_tty(self._stdin) and is_tty(self._stdout)):
            self._stdout.write(f"{title}\n")
            for i, opt in enumerate(options):
                self._stdout.write(f"  {i + 1}) {opt}\n")
            self._stdout.flush()
            raw = self._stdin.readline().strip()
            if not raw:
                return default
            if raw.lower() == "q":
                return None
            if raw.isdigit() and 1 <= int(raw) <= len(options):
                return int(raw) - 1
            return default

        cursor = default if 0 <= default < len(options) else 0
        cols = shutil.get_terminal_size((80, 24)).columns
        with hidden_cursor(stream=self._stdout):
            while True:
                self._clear()
                self._stdout.write(f"  {C_BOLD}{C_CYAN}{truncate_visual(title, cols - 2)}{C_RESET}\n\n")
                for i, opt in enumerate(options):
                    marker = f"{C_CYAN}❯{C_RESET}" if i == cursor else " "
                    line = truncate_visual(opt, max(1, cols - 6))
                    if i == cursor:
                        self._stdout.write(f"  {ROW_ACTIVE_BG}{marker} {C_TEXT}{line}{C_RESET}\n")
                    else:
                        self._stdout.write(f"  {marker} {C_SUBTEXT}{line}{C_RESET}\n")
                self._stdout.write(f"\n  {C_DIM}↑/↓ or j/k Move • Enter Confirm • q/Esc Cancel{C_RESET}\n")
                self._stdout.flush()

                key = _read_key(self._stdin)
                if key in {"UP", "k"}:
                    cursor = (cursor - 1) % len(options)
                elif key in {"DOWN", "j"}:
                    cursor = (cursor + 1) % len(options)
                elif key == "ENTER":
                    return cursor
                elif key in {"ESC", "q"}:
                    return None

    def select_many(
        self,
        title: str,
        options: Sequence[str],
        *,
        preselected: set[int] | None = None,
    ) -> list[int] | None:
        if not options:
            return []
        chosen = set(preselected) if preselected is not None else set()
        if not (is_tty(self._stdin) and is_tty(self._stdout)):
            self._stdout.write(f"{title}\n")
            for i, opt in enumerate(options):
                mark = "x" if i in chosen else " "
                self._stdout.write(f"  [{mark}] {i + 1}) {opt}\n")
            self._stdout.write("Enter comma-separated indices (blank keeps defaults, 'q' cancels): ")
            self._stdout.flush()
            raw = self._stdin.readline().strip().lower()
            if raw == "q":
                return None
            if not raw:
                return sorted(chosen)
            result: list[int] = []
            for part in raw.split(","):
                tok = part.strip()
                if tok.isdigit() and 1 <= int(tok) <= len(options):
                    idx = int(tok) - 1
                    if idx not in result:
                        result.append(idx)
            return sorted(result)

        cursor = 0
        cols = shutil.get_terminal_size((80, 24)).columns
        with hidden_cursor(stream=self._stdout):
            while True:
                self._clear()
                self._stdout.write(f"  {C_BOLD}{C_CYAN}{truncate_visual(title, cols - 2)}{C_RESET}\n\n")
                for i, opt in enumerate(options):
                    mark = f"{C_GREEN}[✓]{C_RESET}" if i in chosen else "[ ]"
                    line = truncate_visual(opt, max(1, cols - 10))
                    if i == cursor:
                        self._stdout.write(f"  {ROW_ACTIVE_BG}{C_CYAN}❯{C_RESET}{ROW_ACTIVE_BG} {mark} {C_TEXT}{line}{C_RESET}\n")
                    else:
                        self._stdout.write(f"    {mark} {C_SUBTEXT}{line}{C_RESET}\n")
                self._stdout.write(
                    f"\n  {C_DIM}↑/↓ Move • Space Toggle • a All/None • Enter Confirm • q/Esc Cancel{C_RESET}\n"
                )
                self._stdout.flush()

                key = _read_key(self._stdin)
                if key in {"UP", "k"}:
                    cursor = (cursor - 1) % len(options)
                elif key in {"DOWN", "j"}:
                    cursor = (cursor + 1) % len(options)
                elif key == " ":
                    if cursor in chosen:
                        chosen.remove(cursor)
                    else:
                        chosen.add(cursor)
                elif key.lower() == "a":
                    if len(chosen) == len(options):
                        chosen.clear()
                    else:
                        chosen = set(range(len(options)))
                elif key == "ENTER":
                    return sorted(chosen)
                elif key in {"ESC", "q"}:
                    return None

    def review_install(
        self,
        *,
        slug: str,
        pretty_name: str,
        version: str,
        binary: BinaryCandidate,
        icon: IconCandidate | None,
        pkg_format: str,
    ) -> InstallReviewDecision | None:
        cur_slug = slug
        cur_pretty = pretty_name
        cur_icon_override: str | None = None
        cur_refresh = False

        while True:
            self._clear()
            icon_desc = (
                f"custom:{cur_icon_override}"
                if cur_icon_override
                else (f"{icon.source_kind}:{icon.source_ref}" if icon is not None else "none")
            )
            self.show_table(
                "Install Review",
                [
                    ("Package", f"{cur_slug}-bin"),
                    ("Display Name", cur_pretty),
                    ("Version", version),
                    ("Format", pkg_format),
                    ("Binary", f"{binary.rel_path} ({binary.confidence.value})"),
                    ("Icon", icon_desc),
                ],
            )
            if icon is not None and icon.local_temp_path is not None and not cur_icon_override:
                preview = render_icon_preview(icon.local_temp_path, stream=self._stdout)
                if preview:
                    self._stdout.write(preview + "\n")
                    self._stdout.flush()

            choice, _shortcut = self.prompt_buttons(
                "Action:",
                ("Install", "Edit Name", "Change Icon", "Refresh Icon", "Cancel"),
            )
            if choice == 0:
                return InstallReviewDecision(
                    slug=cur_slug,
                    pretty_name=cur_pretty,
                    icon_override=cur_icon_override,
                    refresh_icon=cur_refresh,
                )
            if choice == 1:
                new_pretty = self.prompt_text("Display name", default=cur_pretty)
                if new_pretty:
                    cur_pretty = new_pretty
                new_slug = self.prompt_text("Package slug", default=cur_slug)
                if new_slug:
                    try:
                        cur_slug = validate_slug(new_slug)
                    except ValueError as exc:
                        self.error(str(exc))
            elif choice == 2:
                picked = self.prompt_text("Local icon file path", default=cur_icon_override or "")
                if picked:
                    cur_icon_override = picked
                    cur_refresh = False
            elif choice == 3:
                cur_icon_override = None
                cur_refresh = True
                self.info("Icon will be re-detected from package/metadata on install.")
            else:
                return None

    def wait_for_key(self, message: str = "Press Enter to return to menu...") -> None:
        if is_tty(self._stdin) and is_tty(self._stdout):
            self._stdout.write(f"\n  {C_DIM}{message}{C_RESET}")
            self._stdout.flush()
            self._stdin.readline()
