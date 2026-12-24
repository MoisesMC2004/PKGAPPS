"""Hardened tar and AppImage Type 2 extraction without executing untrusted payloads."""

from __future__ import annotations

import os
import posixpath
import stat
import struct
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

from pkgapps.errors import DependencyError, ExtractionError, ValidationError
from pkgapps.validation import ensure_within_root

ELF_MAGIC = b"\x7fELF"
SQUASHFS_MAGIC = b"hsqs"
_STRIPPED_SCAN_LIMIT = 2 * 1024 * 1024
_SQUASHFS_SUPERBLOCK_SIZE = 96
_IGNORED_ROOT_FILES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})
_SUID_SGID_MASK = stat.S_ISUID | stat.S_ISGID


def _is_valid_squashfs_superblock(buf: bytes, pos: int, total_file_size: int) -> bool:
    if pos < 0 or pos + _SQUASHFS_SUPERBLOCK_SIZE > len(buf):
        return False
    if buf[pos : pos + 4] != SQUASHFS_MAGIC:
        return False
    s_major, s_minor = struct.unpack_from("<HH", buf, pos + 28)
    if s_major != 4 or s_minor != 0:
        return False
    bytes_used = struct.unpack_from("<Q", buf, pos + 40)[0]
    if bytes_used <= 0 or bytes_used > total_file_size - pos:
        return False
    return True


def find_appimage_squashfs_offset(appimage_path: Path) -> int:
    """Compute SquashFS offset of an AppImage Type 2 from its ELF header without executing it."""
    path = Path(appimage_path)
    try:
        file_size = path.stat().st_size
        with path.open("rb") as fh:
            header = fh.read(64)
            if len(header) < 52 or header[:4] != ELF_MAGIC:
                raise ExtractionError("INVALID_APPIMAGE", f"Not an ELF AppImage binary: {path}")

            ei_class = header[4]
            ei_data = header[5]
            endian = "<" if ei_data == 1 else ">" if ei_data == 2 else ""
            if not endian:
                raise ExtractionError("INVALID_APPIMAGE", f"Invalid ELF endianness in {path}")

            if ei_class == 2:
                if len(header) < 64:
                    raise ExtractionError("INVALID_APPIMAGE", f"Truncated ELF64 header in {path}")
                e_shoff = struct.unpack_from(f"{endian}Q", header, 40)[0]
                e_shentsize, e_shnum = struct.unpack_from(f"{endian}HH", header, 58)
                elf_header_size = 64
            elif ei_class == 1:
                e_shoff = struct.unpack_from(f"{endian}I", header, 32)[0]
                e_shentsize, e_shnum = struct.unpack_from(f"{endian}HH", header, 46)
                elf_header_size = 52
            else:
                raise ExtractionError("INVALID_APPIMAGE", f"Unsupported ELF class {ei_class} in {path}")

            if e_shoff > 0:
                offset = e_shoff + (e_shnum * e_shentsize)
                if offset >= file_size:
                    raise ExtractionError(
                        "INVALID_APPIMAGE",
                        f"Computed ELF section end ({offset}) exceeds file size ({file_size}) in {path}",
                    )
                fh.seek(offset)
                sb = fh.read(_SQUASHFS_SUPERBLOCK_SIZE)
                if not _is_valid_squashfs_superblock(sb, 0, file_size - offset):
                    raise ExtractionError(
                        "INVALID_APPIMAGE",
                        f"No valid SquashFS 4.0 superblock at ELF offset {offset} in {path}",
                    )
                return offset

            # Bounded fallback scan ONLY for stripped ELF runtimes (e_shoff == 0).
            scan_len = min(file_size, _STRIPPED_SCAN_LIMIT)
            fh.seek(elf_header_size)
            buf = fh.read(max(0, scan_len - elf_header_size))
    except OSError as exc:
        raise ExtractionError("INVALID_APPIMAGE", f"Cannot read AppImage {path}: {exc}") from exc

    search_from = 0
    while True:
        idx = buf.find(SQUASHFS_MAGIC, search_from)
        if idx == -1:
            break
        abs_offset = elf_header_size + idx
        if _is_valid_squashfs_superblock(buf, idx, file_size - abs_offset):
            return abs_offset
        search_from = idx + 1

    raise ExtractionError(
        "INVALID_APPIMAGE",
        f"No valid SquashFS 4.0 payload found within first {_STRIPPED_SCAN_LIMIT} bytes of stripped ELF {path}",
    )


def _sanitize_extracted_tree(root_dir: Path) -> None:
    """Validate symlink containment, reject devices/FIFOs, and strip SUID/SGID bits."""
    resolved_root = Path(os.path.realpath(root_dir))
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = base / name
            st = entry.lstat()
            mode = st.st_mode
            if stat.S_ISLNK(mode):
                try:
                    ensure_within_root(entry, resolved_root, min_depth=0)
                except ValidationError as exc:
                    raise ExtractionError(
                        "UNSAFE_ARCHIVE",
                        f"Extracted symlink escapes extraction root: {entry}",
                    ) from exc
            elif stat.S_ISFIFO(mode) or stat.S_ISBLK(mode) or stat.S_ISCHR(mode) or stat.S_ISSOCK(mode):
                raise ExtractionError(
                    "UNSAFE_ARCHIVE",
                    f"Extracted archive contains disallowed special file: {entry}",
                )
            elif (stat.S_ISREG(mode) or stat.S_ISDIR(mode)) and (mode & _SUID_SGID_MASK):
                os.chmod(entry, stat.S_IMODE(mode) & ~_SUID_SGID_MASK)


def _validate_rel_member_name(name: str, *, label: str) -> str:
    if "\x00" in name:
        raise ExtractionError("UNSAFE_ARCHIVE", f"NUL byte in {label}: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        raise ExtractionError("UNSAFE_ARCHIVE", f"Absolute path in {label}: {name!r}")
    parts = PurePosixPath(normalized).parts
    if ".." in parts:
        raise ExtractionError("UNSAFE_ARCHIVE", f"Path traversal in {label}: {name!r}")
    return normalized


def _validate_link_target(member_name: str, linkname: str, *, is_hardlink: bool) -> None:
    if "\x00" in linkname:
        raise ExtractionError("UNSAFE_ARCHIVE", f"NUL byte in link target for {member_name!r}")
    link_norm = linkname.replace("\\", "/")
    if link_norm.startswith("/"):
        raise ExtractionError("UNSAFE_ARCHIVE", f"Absolute link target in {member_name!r}: {linkname!r}")
    if is_hardlink:
        resolved = posixpath.normpath(link_norm)
    else:
        parent = posixpath.dirname(member_name)
        resolved = posixpath.normpath(posixpath.join(parent, link_norm))
    if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
        raise ExtractionError(
            "UNSAFE_ARCHIVE",
            f"Link {member_name!r} -> {linkname!r} escapes extraction root.",
        )


def _smart_unwrap_root(dest_dir: Path) -> Path:
    entries = list(dest_dir.iterdir())
    significant: list[Path] = []
    for entry in entries:
        low = entry.name.lower()
        if entry.is_file() and (low in _IGNORED_ROOT_FILES or entry.name.startswith("._")):
            continue
        significant.append(entry)
    if len(significant) == 1 and significant[0].is_dir() and not significant[0].is_symlink():
        return significant[0]
    return dest_dir


def extract_tar_archive(archive_path: Path, dest_dir: Path) -> Path:
    """Safely extract a .tar.* archive (anti tar-slip, no devices/SUID) with smart root unwrap."""
    archive = Path(archive_path)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    resolved_dest = Path(os.path.realpath(dest))

    try:
        with tarfile.open(archive, mode="r:*") as tf:
            safe_members: list[tarfile.TarInfo] = []
            for member in tf.getmembers():
                clean_name = _validate_rel_member_name(member.name, label="tar member")
                if member.isdev() or member.isfifo() or member.ischr() or member.isblk():
                    raise ExtractionError(
                        "UNSAFE_ARCHIVE",
                        f"Disallowed device/FIFO tar member: {member.name!r}",
                    )
                if member.issym():
                    _validate_link_target(clean_name, member.linkname, is_hardlink=False)
                elif member.islnk():
                    _validate_link_target(clean_name, member.linkname, is_hardlink=True)
                elif not (member.isfile() or member.isdir()):
                    raise ExtractionError(
                        "UNSAFE_ARCHIVE",
                        f"Unsupported tar member type for {member.name!r}",
                    )

                member.name = clean_name
                member.mode = member.mode & ~_SUID_SGID_MASK
                safe_members.append(member)

            tf.extractall(path=resolved_dest, members=safe_members, filter="data")
    except ExtractionError:
        raise
    except (tarfile.TarError, OSError, ValueError) as exc:
        raise ExtractionError("EXTRACTION_FAILED", f"Failed to extract {archive}: {exc}") from exc

    _sanitize_extracted_tree(resolved_dest)
    return _smart_unwrap_root(resolved_dest)


def extract_appimage(
    appimage_path: Path,
    dest_dir: Path,
    *,
    unsquashfs_bin: str = "unsquashfs",
) -> Path:
    """Extract an AppImage Type 2 via unsquashfs -offset without executing it."""
    path = Path(appimage_path)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    offset = find_appimage_squashfs_offset(path)
    squashfs_root = dest / "squashfs-root"

    try:
        proc = subprocess.run(
            [
                unsquashfs_bin,
                "-offset",
                str(offset),
                "-dest",
                str(squashfs_root),
                "-force",
                "-no-xattrs",
                "-no-progress",
                str(path),
            ],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DependencyError(
            "MISSING_DEPENDENCY",
            f"Required tool {unsquashfs_bin!r} not found for AppImage extraction.",
        ) from exc
    except OSError as exc:
        raise ExtractionError("EXTRACTION_FAILED", f"Failed running {unsquashfs_bin}: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ExtractionError(
            "EXTRACTION_FAILED",
            f"unsquashfs failed (exit {proc.returncode}) on {path}: {detail}",
        )

    _sanitize_extracted_tree(squashfs_root)
    return squashfs_root


def extract_archive(
    archive_path: Path,
    pkg_format: str,
    dest_dir: Path,
    *,
    unsquashfs_bin: str = "unsquashfs",
) -> Path:
    """Dispatch extraction by package format ('AppImage' vs tar.*)."""
    if pkg_format.lower() == "appimage":
        return extract_appimage(archive_path, dest_dir, unsquashfs_bin=unsquashfs_bin)
    return extract_tar_archive(archive_path, dest_dir)
