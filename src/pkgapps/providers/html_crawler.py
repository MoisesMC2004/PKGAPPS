"""Generic stdlib HTML/JS download crawler for PKGAPPS v2."""

from __future__ import annotations

import concurrent.futures
import ipaddress
import logging
import re
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

from pkgapps.errors import NetworkError, ValidationError
from pkgapps.models import ResolvedArtifact
from pkgapps.net import (
    HttpClient,
    HttpResponse,
    detect_arch,
    detect_package_format,
    host_arch,
    is_non_linux_artifact,
)
from pkgapps.providers._common import filename_from_url
from pkgapps.versioning import extract_version_from_text

LOGGER = logging.getLogger("pkgapps")

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PRIORITY_SCRIPT_PRIMARY_RE = re.compile(r"(download|release)", re.IGNORECASE)
_PRIORITY_SCRIPT_SECONDARY_RE = re.compile(r"(index|main|app|page|chunk)", re.IGNORECASE)
_SUBPAGE_PATH_RE = re.compile(
    r"/(?:downloads?|descargas?|linux|releases?|install|get|packages|bins)(?:/|$|[?#_-])",
    re.IGNORECASE,
)
_STANDARD_SUBPAGES: tuple[str, ...] = (
    "/Download",
    "/download",
    "/downloads",
    "/linux",
    "/install",
    "/releases",
)
_EXCLUDED_EXT_RE = re.compile(
    r"\.(?:zip|deb|rpm|exe|dmg|msi|pkg|flatpak|snap|html?|css|m?js|map|svg|png|jpe?g|webp|gif|ico|"
    r"woff2?|ttf|eot|json|xml|txt|md|pdf|sha256|sha512|sig|asc|zsync)$",
    re.IGNORECASE,
)
_EXCLUDED_QUERY_RE = re.compile(
    r"[?&](?:format|type|ext)=(?:deb|rpm|exe|dmg|msi|pkg|zip|flatpak|snap)(?:&|$)",
    re.IGNORECASE,
)
_REDIRECT_HINT_RE = re.compile(
    r"(?:"
    r"[?&](?:format|type|ext)=(?:tar(?:\.(?:gz|xz|zst|bz2))?|tgz|txz|tbz2|appimage)(?:&|$)"
    r"|[?&](?:os|platform|dv|target)=linux(?:[-_a-z0-9]*)?(?:&|$)"
    r"|/(?:download|dl|latest|releases?)/(?:[^?#]*[-_/])?"
    r"linux(?:-(?:x64|x86_64|amd64|arm64|aarch64|armv7|arm|appimage|tar))?(?:/|$|\?)"
    r"|/(?:download|dl|latest)/appimage(?:/|$|\?)"
    r")",
    re.IGNORECASE,
)
_ABS_URL_RE = re.compile(r"https?://[^\s\"'<>\\`)\]}]+", re.IGNORECASE)
_QUOTED_ARCHIVE_RE = re.compile(
    r"""(['"`])((?:https?://|//|/|\./|\.\./|[A-Za-z0-9._-]+/)[^'"`\r\n\t<>\\]{1,500}?"""
    r"""(?:\.tar\.(?:gz|xz|zst|bz2)|\.tgz|\.txz|\.tbz2|\.appimage)"""
    r"""(?:\?[^'"`\r\n\t<>\\]*)?)\1""",
    re.IGNORECASE,
)
_BARE_QUOTED_ARCHIVE_RE = re.compile(
    r"""(['"`])([A-Za-z0-9._+-]+(?:\.tar\.(?:gz|xz|zst|bz2)|\.tgz|\.txz|\.tbz2|\.appimage)"""
    r"""(?:\?[^'"`\s<>\\]*)?)\1""",
    re.IGNORECASE,
)
_QUOTED_PATH_RE = re.compile(
    r"""(['"`])((?:https?://|//|/|\./|\.\./)[^'"`\s<>\\]{1,500})\1""",
    re.IGNORECASE,
)

_UNESCAPE_PAIRS: tuple[tuple[str, str], ...] = (
    (r"\/", "/"),
    (r"\u002f", "/"),
    (r"\u002F", "/"),
    (r"\u003d", "="),
    (r"\u003D", "="),
    (r"\u0026", "&"),
    ("&amp;", "&"),
)

_TWO_LEVEL_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "gov.uk",
        "ac.uk",
        "com.au",
        "net.au",
        "org.au",
        "co.jp",
        "ne.jp",
        "or.jp",
        "com.br",
        "net.br",
        "co.in",
        "co.nz",
        "co.za",
    }
)

_IGNORED_SCHEMES: tuple[str, ...] = ("javascript:", "mailto:", "data:", "blob:", "tel:", "about:")
_DATA_URL_ATTRS: frozenset[str] = frozenset({"data-url", "data-href", "data-download"})
_HTML_MEDIA_TYPES: frozenset[str] = frozenset({"text/html", "application/xhtml+xml"})


def normalize_host(host: str) -> str:
    """Lowercase a hostname, strip trailing dots, and remove a single leading 'www.'."""
    cleaned = host.strip().lower().rstrip(".")
    return cleaned.removeprefix("www.")


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _registrable_domain(host: str) -> str:
    norm = normalize_host(host)
    if not norm or _is_ip_literal(norm) or "." not in norm:
        return norm
    labels = norm.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in _TWO_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _same_normalized_host(url_a: str, url_b: str) -> bool:
    parts_a = urlsplit(url_a)
    parts_b = urlsplit(url_b)
    host_a = normalize_host(parts_a.hostname or "")
    host_b = normalize_host(parts_b.hostname or "")
    if not host_a or host_a != host_b:
        return False
    port_a = parts_a.port or (443 if parts_a.scheme.lower() == "https" else 80)
    port_b = parts_b.port or (443 if parts_b.scheme.lower() == "https" else 80)
    return port_a == port_b


def _is_same_site_script(script_url: str, page_url: str) -> bool:
    if _same_normalized_host(script_url, page_url):
        return True
    parts_script = urlsplit(script_url)
    parts_page = urlsplit(page_url)
    script_host = normalize_host(parts_script.hostname or "")
    page_host = normalize_host(parts_page.hostname or "")
    if not script_host or not page_host:
        return False
    if _is_ip_literal(script_host) or _is_ip_literal(page_host):
        return False
    return _registrable_domain(script_host) == _registrable_domain(page_host)


def _unescape_text(text: str) -> str:
    result = text
    for old, new in _UNESCAPE_PAIRS:
        if old in result:
            result = result.replace(old, new)
    return result


def _media_type(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _resolve_url(page_url: str, raw_url: str) -> str | None:
    if not raw_url:
        return None
    cleaned = _unescape_text(raw_url.strip())
    if not cleaned or cleaned.startswith("#"):
        return None
    low = cleaned.lower()
    if low in {"true", "false"} or low.startswith(_IGNORED_SCHEMES):
        return None
    cleaned = cleaned.replace(" ", "%20")
    if _CONTROL_CHARS_RE.search(cleaned) or any(ch.isspace() for ch in cleaned):
        return None
    resolved, _frag = urldefrag(urljoin(page_url, cleaned))
    parts = urlsplit(resolved)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    return resolved


class _LinkParser(HTMLParser):
    """Collects link attributes, script sources, and inline script contents."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.raw_urls: list[str] = []
        self.subpage_raw_urls: list[str] = []
        self.script_raw_urls: list[str] = []
        self.inline_scripts: list[str] = []
        self._in_script = False
        self._script_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_low = tag.lower()
        attr_map: dict[str, str] = {}
        for key, value in attrs:
            if value is not None:
                attr_map[key.lower()] = value

        if tag_low in {"a", "link"}:
            href = attr_map.get("href")
            if href:
                self.raw_urls.append(href)
                if tag_low == "a":
                    self.subpage_raw_urls.append(href)

        for data_attr in _DATA_URL_ATTRS:
            val = attr_map.get(data_attr)
            if val:
                self.raw_urls.append(val)
                if data_attr in {"data-url", "data-href"}:
                    self.subpage_raw_urls.append(val)

        if tag_low == "script":
            src = attr_map.get("src")
            if src:
                self.script_raw_urls.append(src)
                self._in_script = False
            else:
                self._in_script = True
                self._script_chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            self.inline_scripts.append("".join(self._script_chunks))
            self._script_chunks = []
            self._in_script = False

    def close(self) -> None:
        super().close()
        if self._in_script and self._script_chunks:
            self.inline_scripts.append("".join(self._script_chunks))
            self._script_chunks = []
            self._in_script = False


def _extract_raw_text_urls(text: str) -> list[str]:
    unescaped = _unescape_text(text)
    found: list[str] = []
    for match in _QUOTED_ARCHIVE_RE.finditer(unescaped):
        found.append(match.group(2))
    for match in _BARE_QUOTED_ARCHIVE_RE.finditer(unescaped):
        found.append(match.group(2))
    for match in _QUOTED_PATH_RE.finditer(unescaped):
        found.append(match.group(2))
    for match in _ABS_URL_RE.finditer(unescaped):
        found.append(match.group(0).rstrip(".,;:!?)]}"))
    return found


def _classify_candidates(candidates: list[str]) -> tuple[list[str], list[str]]:
    direct: list[str] = []
    redirects: list[str] = []
    for cand in _dedupe(candidates):
        if is_non_linux_artifact(cand):
            continue
        if detect_package_format(cand) is not None:
            direct.append(cand)
            continue
        path = urlsplit(cand).path
        if _EXCLUDED_EXT_RE.search(path) or _EXCLUDED_QUERY_RE.search(cand):
            continue
        if _REDIRECT_HINT_RE.search(cand):
            redirects.append(cand)
    return direct, redirects


def _is_subpage_candidate(cand: str, page_url: str) -> bool:
    if not _same_normalized_host(cand, page_url):
        return False
    if detect_package_format(cand) is not None or is_non_linux_artifact(cand):
        return False
    path = urlsplit(cand).path
    if not path or _EXCLUDED_EXT_RE.search(path):
        return False
    return bool(_SUBPAGE_PATH_RE.search(path))


def _script_sort_key(script_url: str) -> tuple[int, str]:
    path = urlsplit(script_url).path
    if _PRIORITY_SCRIPT_PRIMARY_RE.search(path):
        rank = 0
    elif _PRIORITY_SCRIPT_SECONDARY_RE.search(path):
        rank = 1
    else:
        rank = 2
    return (rank, path.lower())


def _prioritize_scripts(script_urls: list[str], page_url: str) -> list[str]:
    same_site = [u for u in _dedupe(script_urls) if _is_same_site_script(u, page_url)]
    return sorted(same_site, key=_script_sort_key)


def _artifact_from_response(resp: HttpResponse, *, source_url: str) -> ResolvedArtifact | None:
    if resp.status >= 400:
        return None
    if _media_type(resp.content_type) in _HTML_MEDIA_TYPES:
        return None

    cd_name = resp.content_disposition_filename or ""
    if cd_name and is_non_linux_artifact(cd_name):
        return None
    if is_non_linux_artifact(resp.url):
        return None

    pkg_format = detect_package_format(cd_name) or detect_package_format(resp.url)
    if pkg_format is None:
        return None

    filename = cd_name or filename_from_url(resp.url)
    if not filename or is_non_linux_artifact(filename):
        return None

    arch = detect_arch(filename)
    if arch == "unknown":
        arch = detect_arch(resp.url)

    version_hint = extract_version_from_text(filename) or extract_version_from_text(resp.url)
    return ResolvedArtifact(
        download_url=resp.url,
        source_url=source_url,
        filename=filename,
        pkg_format=pkg_format,
        arch=arch,
        version_hint=version_hint,
        provider="html",
        etag=resp.etag,
        last_modified=resp.last_modified,
        content_length=resp.content_length,
    )


def _probe_candidates(
    candidates: list[str],
    *,
    source_url: str,
    client: HttpClient,
    max_workers: int,
) -> dict[str, ResolvedArtifact]:
    if not candidates:
        return {}
    workers = max(1, min(max_workers, len(candidates)))
    found: dict[str, ResolvedArtifact] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_to_url = {pool.submit(client.probe, cand): cand for cand in candidates}
        for future in concurrent.futures.as_completed(future_to_url):
            cand = future_to_url[future]
            try:
                resp = future.result()
            except (NetworkError, ValidationError) as exc:
                LOGGER.debug("Candidate probe failed for %s: %s", cand, exc)
                continue
            artifact = _artifact_from_response(resp, source_url=source_url)
            if artifact is not None and artifact.download_url not in found:
                found[artifact.download_url] = artifact
    return found


def _fetch_scripts_text(
    script_urls: list[str],
    client: HttpClient,
    *,
    max_workers: int,
) -> list[tuple[str, str]]:
    if not script_urls:
        return []
    workers = max(1, min(max_workers, len(script_urls)))
    results: list[tuple[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_to_url = {pool.submit(client.fetch_text, surl): surl for surl in script_urls}
        for future in concurrent.futures.as_completed(future_to_url):
            surl = future_to_url[future]
            try:
                resp = future.result()
            except (NetworkError, ValidationError) as exc:
                LOGGER.debug("Script fetch failed for %s: %s", surl, exc)
                continue
            results.append((resp.url, resp.body.decode("utf-8", errors="replace")))
    return results


def _parse_page(page_url: str, html_text: str) -> tuple[list[str], list[str], list[str], list[str]]:
    parser = _LinkParser()
    parser.feed(html_text)
    parser.close()

    raw_candidates = list(parser.raw_urls)
    for inline in parser.inline_scripts:
        raw_candidates.extend(_extract_raw_text_urls(inline))
    raw_candidates.extend(_extract_raw_text_urls(html_text))

    resolved_candidates = [u for raw in raw_candidates if (u := _resolve_url(page_url, raw)) is not None]
    direct, redirects = _classify_candidates(resolved_candidates)

    resolved_scripts = [
        u for raw in parser.script_raw_urls if (u := _resolve_url(page_url, raw)) is not None
    ]
    prioritized_scripts = _prioritize_scripts(resolved_scripts, page_url)

    subpages: list[str] = []
    for raw in parser.subpage_raw_urls:
        resolved = _resolve_url(page_url, raw)
        if resolved is not None and _is_subpage_candidate(resolved, page_url):
            subpages.append(resolved)

    return direct, redirects, prioritized_scripts, _dedupe(subpages)


def _scan_page(
    page_url: str,
    html_text: str,
    *,
    source_url: str,
    client: HttpClient,
    max_scripts: int,
    max_workers: int,
    probed_candidates: set[str],
    visited_scripts: set[str],
) -> tuple[dict[str, ResolvedArtifact], list[str]]:
    direct, redirects, scripts, subpages = _parse_page(page_url, html_text)
    to_probe = [cand for cand in _dedupe([*direct, *redirects]) if cand not in probed_candidates]
    probed_candidates.update(to_probe)

    found = _probe_candidates(to_probe, source_url=source_url, client=client, max_workers=max_workers)
    if found or max_scripts <= 0:
        return found, subpages

    pending_scripts = [surl for surl in scripts if surl not in visited_scripts][:max_scripts]
    visited_scripts.update(pending_scripts)
    script_bodies = _fetch_scripts_text(pending_scripts, client, max_workers=max_workers)

    js_raw_candidates: list[str] = []
    for script_url, body_text in script_bodies:
        for raw in _extract_raw_text_urls(body_text):
            resolved = _resolve_url(script_url, raw)
            if resolved is not None:
                js_raw_candidates.append(resolved)
                resolved_from_page = _resolve_url(page_url, raw)
                if resolved_from_page is not None and resolved_from_page != resolved:
                    js_raw_candidates.append(resolved_from_page)

    js_direct, js_redirects = _classify_candidates(js_raw_candidates)
    js_to_probe = [
        cand for cand in _dedupe([*js_direct, *js_redirects]) if cand not in probed_candidates
    ]
    probed_candidates.update(js_to_probe)
    found.update(_probe_candidates(js_to_probe, source_url=source_url, client=client, max_workers=max_workers))
    return found, subpages


def resolve_html_artifacts(
    url: str,
    client: HttpClient,
    *,
    max_scripts: int = 20,
    max_subpages: int = 10,
    max_workers: int = 8,
) -> list[ResolvedArtifact]:
    """Crawl an HTML download page, optional same-site JS bundles, and download subpages."""
    try:
        initial_probe = client.probe(url)
    except NetworkError as exc:
        LOGGER.debug("Initial probe failed for %s: %s", url, exc)
    else:
        direct_artifact = _artifact_from_response(initial_probe, source_url=url)
        if direct_artifact is not None:
            return [direct_artifact]

    root_resp = client.fetch_text(url)
    root_artifact = _artifact_from_response(root_resp, source_url=url)
    if root_artifact is not None:
        return [root_artifact]

    page_url = root_resp.url
    root_html = root_resp.body.decode("utf-8", errors="replace")

    probed_candidates: set[str] = set()
    visited_scripts: set[str] = set()
    visited_pages: set[str] = {urldefrag(url)[0], urldefrag(page_url)[0]}

    found_by_url, discovered_subpages = _scan_page(
        page_url,
        root_html,
        source_url=url,
        client=client,
        max_scripts=max_scripts,
        max_workers=max_workers,
        probed_candidates=probed_candidates,
        visited_scripts=visited_scripts,
    )

    target_arch = host_arch()
    has_compatible = any(art.arch in {target_arch, "unknown"} for art in found_by_url.values())
    if (not found_by_url or not has_compatible) and max_subpages > 0:
        standard_urls = [
            resolved
            for path in _STANDARD_SUBPAGES
            if (resolved := _resolve_url(page_url, path)) is not None
        ]
        candidate_subpages = [
            sub
            for sub in _dedupe([*discovered_subpages, *standard_urls])
            if sub not in visited_pages and _same_normalized_host(sub, page_url)
        ][:max_subpages]

        for sub_url in candidate_subpages:
            visited_pages.add(sub_url)
            try:
                sub_resp = client.fetch_text(sub_url)
            except (NetworkError, ValidationError) as exc:
                LOGGER.debug("Subpage fetch failed for %s: %s", sub_url, exc)
                continue
            sub_artifact = _artifact_from_response(sub_resp, source_url=url)
            if sub_artifact is not None:
                found_by_url.setdefault(sub_artifact.download_url, sub_artifact)
                continue
            media = _media_type(sub_resp.content_type)
            if media and media not in _HTML_MEDIA_TYPES and media != "text/plain":
                continue
            sub_html = sub_resp.body.decode("utf-8", errors="replace")
            sub_found, _ = _scan_page(
                sub_resp.url,
                sub_html,
                source_url=url,
                client=client,
                max_scripts=max_scripts,
                max_workers=max_workers,
                probed_candidates=probed_candidates,
                visited_scripts=visited_scripts,
            )
            for dl_url, art in sub_found.items():
                found_by_url.setdefault(dl_url, art)

    return [found_by_url[key] for key in sorted(found_by_url)]
