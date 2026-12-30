"""Secure HTTP client, redirect guard, metadata probing, and artifact classifiers."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from pkgapps.errors import NetworkError, ValidationError
from pkgapps.validation import validate_url

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

_CHUNK_SIZE = 65536
_CD_EXT_RE = re.compile(r"filename\*\s*=\s*(?:[A-Za-z0-9-]+''|)([^;]+)", re.IGNORECASE)
_CD_BASIC_RE = re.compile(r'filename\s*=\s*(?:"([^"]*)"|([^;\s]+))', re.IGNORECASE)

_FORMAT_SUFFIXES: tuple[tuple[str, str], ...] = (
    (".tar.gz", "tar.gz"),
    (".tgz", "tar.gz"),
    (".tar.xz", "tar.xz"),
    (".txz", "tar.xz"),
    (".tar.zst", "tar.zst"),
    (".tar.bz2", "tar.bz2"),
    (".tbz2", "tar.bz2"),
    (".appimage", "AppImage"),
)

_NON_LINUX_RE = re.compile(
    r"(?:darwin|macos|osx|win32|win64|windows|"
    r"\.(?:exe|msi|dmg|pkg|deb|rpm|flatpak|snap|sha256|sha512|sig|asc|zsync)(?:\?|$))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HttpResponse:
    url: str
    status: int
    headers: Mapping[str, str]
    body: bytes
    etag: str | None = None
    last_modified: str | None = None
    content_length: int | None = None
    content_type: str | None = None
    content_disposition_filename: str | None = None


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validates every redirect target against the HTTPS policy before following."""

    def __init__(self, *, allow_http: bool) -> None:
        super().__init__()
        self.allow_http = allow_http

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urljoin(req.full_url, newurl)
        validate_url(resolved, allow_http=self.allow_http)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def parse_content_disposition_filename(header_value: str) -> str | None:
    """Extract and sanitize the basename from a Content-Disposition header."""
    if not header_value:
        return None
    raw_name: str | None = None
    ext_match = _CD_EXT_RE.search(header_value)
    if ext_match:
        raw_name = unquote(ext_match.group(1).strip().strip('"'))
    else:
        basic_match = _CD_BASIC_RE.search(header_value)
        if basic_match:
            raw_name = (basic_match.group(1) or basic_match.group(2) or "").strip()
    if not raw_name:
        return None
    normalized = raw_name.replace("\\", "/")
    basename = PurePosixPath(normalized).name.strip()
    if not basename or basename in {".", ".."}:
        return None
    return basename


def detect_package_format(name_or_url: str) -> str | None:
    """Detect supported archive/AppImage format case-insensitively, or None if unknown."""
    if not name_or_url:
        return None
    path_lower = urlsplit(name_or_url).path.lower()
    if not path_lower:
        path_lower = name_or_url.split("?", 1)[0].split("#", 1)[0].lower()
    for suffix, fmt in _FORMAT_SUFFIXES:
        if path_lower.endswith(suffix):
            return fmt
    return None


def detect_arch(text: str) -> str:
    """Infer target architecture from filename/URL, returning 'unknown' if absent."""
    low = text.lower()
    if re.search(r"(x86_64|x86-64|amd64|(?<![a-z0-9])x64(?![a-z0-9])|linux64)", low):
        return "x86_64"
    if re.search(r"(armv7|armv6|armhf|arm32|linux-arm32)", low):
        return "armv7h"
    if re.search(r"(aarch64|arm64|linux-arm(?![0-9])|[-_/]arm[-_/.])", low):
        return "aarch64"
    if re.search(r"(i386|i686|ia32|linux32|[-_/]x86(?![-_]64)[-_/.])", low):
        return "i686"
    return "unknown"


def host_arch() -> str:
    """Return normalized host CPU architecture."""
    machine = platform.machine().lower()
    if machine in {"aarch64", "arm64"}:
        return "aarch64"
    if machine.startswith(("armv7", "armv6", "armhf")):
        return "armv7h"
    if machine in {"i386", "i686"}:
        return "i686"
    return "x86_64"


def is_non_linux_artifact(text: str) -> bool:
    """Return True if URL or filename clearly targets another OS, installer, or checksum."""
    return bool(_NON_LINUX_RE.search(text))


def _header_get(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _parse_content_length(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def _build_http_error(url: str, exc: urllib.error.HTTPError) -> NetworkError:
    status = exc.code
    headers = dict(exc.headers.items()) if exc.headers else {}
    remaining = _header_get(headers, "X-RateLimit-Remaining")
    host = urlsplit(url).netloc.lower()
    if status == 429 or (status == 403 and (remaining == "0" or "github.com" in host)):
        return NetworkError(
            "HTTP_ERROR",
            f"HTTP {status} rate limit/forbidden for {url}. Set GITHUB_TOKEN to raise API limits.",
            details={"url": url, "status": status},
        )
    return NetworkError(
        "HTTP_ERROR",
        f"HTTP {status} ({exc.reason}) while requesting {url}.",
        details={"url": url, "status": status},
    )


class HttpClient:
    """Hardened stdlib HTTP client with redirect validation and bounded retries."""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        max_retries: int = 2,
        allow_http: bool = False,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.timeout = timeout
        self.max_retries = max_retries
        self.allow_http = allow_http
        self.user_agent = user_agent
        self._opener = urllib.request.build_opener(
            _ValidatingRedirectHandler(allow_http=allow_http)
        )

    def _make_request(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Mapping[str, str] | None = None,
    ) -> urllib.request.Request:
        validate_url(url, allow_http=self.allow_http)
        req_headers = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update(headers)
        return urllib.request.Request(url, headers=req_headers, method=method)

    def _open_with_retries(
        self,
        req: urllib.request.Request,
        *,
        read_limit: int | None,
    ) -> HttpResponse:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    headers = dict(resp.headers.items())
                    body = b""
                    if req.get_method() != "HEAD":
                        body = resp.read() if read_limit is None else resp.read(read_limit)
                    disp = _header_get(headers, "Content-Disposition") or ""
                    return HttpResponse(
                        url=resp.geturl(),
                        status=getattr(resp, "status", 200),
                        headers=headers,
                        body=body,
                        etag=_header_get(headers, "ETag"),
                        last_modified=_header_get(headers, "Last-Modified"),
                        content_length=_parse_content_length(_header_get(headers, "Content-Length")),
                        content_type=_header_get(headers, "Content-Type"),
                        content_disposition_filename=parse_content_disposition_filename(disp),
                    )
            except urllib.error.HTTPError as exc:
                err = _build_http_error(req.full_url, exc)
                status = exc.code
                exc.close()
                if status >= 500 and attempt < self.max_retries:
                    last_exc = exc
                    time.sleep(0.25 * (attempt + 1))
                    continue
                raise err from exc
            except ValidationError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                raise NetworkError(
                    "NETWORK_ERROR",
                    f"Network error requesting {req.full_url}: {exc}",
                    details={"url": req.full_url},
                ) from exc
        raise NetworkError("NETWORK_ERROR", f"Request failed for {req.full_url}: {last_exc}")

    def fetch_text(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        max_bytes: int = 5_000_000,
    ) -> HttpResponse:
        """GET a text resource capped at max_bytes."""
        req = self._make_request(url, method="GET", headers=headers)
        return self._open_with_retries(req, read_limit=max_bytes)

    def fetch_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        max_bytes: int = 5_000_000,
    ) -> tuple[Any, HttpResponse]:
        """GET and decode a JSON response."""
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        resp = self.fetch_text(url, headers=req_headers, max_bytes=max_bytes)
        try:
            data = json.loads(resp.body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise NetworkError(
                "INVALID_JSON",
                f"Invalid JSON received from {resp.url}: {exc}",
                details={"url": resp.url},
            ) from exc
        return data, resp

    def probe(self, url: str) -> HttpResponse:
        """Probe remote metadata via HEAD, falling back to 1-byte Range GET."""
        head_req = self._make_request(url, method="HEAD")
        try:
            return self._open_with_retries(head_req, read_limit=0)
        except NetworkError as exc:
            status = (exc.details or {}).get("status")
            if status not in {403, 405, 501}:
                raise
        get_req = self._make_request(url, method="GET", headers={"Range": "bytes=0-0"})
        return self._open_with_retries(get_req, read_limit=1)

    def download_file(
        self,
        url: str,
        dest: Path,
        *,
        progress_cb: Callable[[int, int | None], None] | None = None,
    ) -> tuple[Path, str, HttpResponse]:
        """Stream url into dest atomically via .part file and return (path, sha256, response)."""
        req = self._make_request(url, method="GET")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest.with_name(f".{dest.name}.part")
        hasher = hashlib.sha256()
        downloaded = 0
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                headers = dict(resp.headers.items())
                total = _parse_content_length(_header_get(headers, "Content-Length"))
                with part_path.open("wb") as out:
                    while True:
                        chunk = resp.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        out.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        if progress_cb is not None:
                            progress_cb(downloaded, total)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(part_path, dest)
                disp = _header_get(headers, "Content-Disposition") or ""
                meta = HttpResponse(
                    url=resp.geturl(),
                    status=getattr(resp, "status", 200),
                    headers=headers,
                    body=b"",
                    etag=_header_get(headers, "ETag"),
                    last_modified=_header_get(headers, "Last-Modified"),
                    content_length=total,
                    content_type=_header_get(headers, "Content-Type"),
                    content_disposition_filename=parse_content_disposition_filename(disp),
                )
                return dest, hasher.hexdigest(), meta
        except urllib.error.HTTPError as exc:
            _unlink_quietly(part_path)
            err = _build_http_error(url, exc)
            exc.close()
            raise err from exc
        except ValidationError:
            _unlink_quietly(part_path)
            raise
        except BaseException as exc:
            _unlink_quietly(part_path)
            if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
                raise NetworkError(
                    "NETWORK_ERROR",
                    f"Download failed for {url}: {exc}",
                    details={"url": url},
                ) from exc
            raise


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
