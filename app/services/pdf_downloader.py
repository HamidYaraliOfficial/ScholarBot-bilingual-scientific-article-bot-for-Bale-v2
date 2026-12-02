"""Downloads PDFs from *legal open-access* links only, with validation and no access-control bypass.

For every candidate the downloader (1) fetches PDF links directly, (2) opens declared open-access landing pages and looks for the
publisher's `citation_pdf_url` / PDF links, (3) retries transient errors once and (4) as a last resort asks the Internet Archive
for a copy of an open-access URL that has gone offline. A page that asks for a login or CAPTCHA is never worked around.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

import httpx

from app.core.compat import run_blocking
from app.core.config import Settings, get_settings
from app.core.runtime_settings import runtime
from app.core.safe_http import UnsafeURLError, fetch_limited, safe_stream
from app.providers.base import OALink
from app.services.pdf_validator import validate_pdf
from app.services.storage_manager import StorageManager

log = logging.getLogger(__name__)
MAX_LANDING_BYTES = 2_000_000
MAX_LANDING_PAGES = 5
MAX_ATTEMPTS = 14
MAX_PDF_URLS_PER_PAGE = 4
TRANSIENT_STATUS = {429, 500, 502, 503, 504}
WAYBACK_API = "https://archive.org/wayback/available"
_PDF_PATH_RE = re.compile(r"/(bitstream|bitstreams|download|pdf|fulltext|viewcontent\.cgi)\b", re.I)


@dataclass
class DownloadResult:
    part_path: object
    sha256: str
    size: int
    pages: int | None
    link: OALink
    final_url: str


@dataclass
class DownloadOutcome:
    result: DownloadResult | None = None
    failures: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)
    attempts: int = 0

    @property
    def reason(self) -> str:
        reasons = [r for _, r in self.failures]
        for r in ("too_large", "corrupt", "truncated", "not_pdf", "html_page", "http_error", "unsafe_url", "timeout"):
            if r in reasons:
                return r
        return reasons[0] if reasons else "no_links"

    def summary(self) -> str:
        """Host + reason per failed URL (paths/queries may contain signed tokens, so they are not logged)."""
        return ", ".join(f"{urlsplit(u).hostname}:{r}" for u, r in self.failures[-8:])


class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, list[str]] = {}
        self.alt_pdf: str | None = None
        self.anchors: list[tuple[str, str]] = []
        self._open_href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta" and a.get("name") and a.get("content"):
            self.meta.setdefault(a["name"].lower(), []).append(a["content"].strip())
        elif tag == "link" and a.get("type") == "application/pdf" and a.get("href") and not self.alt_pdf:
            self.alt_pdf = a["href"]
        elif tag == "a" and a.get("href"):
            self._open_href, self._text = a["href"], []

    def handle_data(self, data):  # noqa: ANN001
        if self._open_href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):  # noqa: ANN001
        if tag == "a" and self._open_href is not None:
            self.anchors.append((self._open_href, " ".join("".join(self._text).split())))
            self._open_href = None


def parse_landing_html(html: str) -> _MetaParser:
    p = _MetaParser()
    try:
        p.feed(html)
    except Exception:  # noqa: BLE001 - tolerate broken markup
        pass
    return p


def pdf_urls_from_html(html: str, base_url: str) -> list[str]:
    """Most reliable first: Highwire `citation_pdf_url` (DSpace, EPrints, OJS, publishers), `<link type=application/pdf>`, then
    same-host links that look like a PDF download."""
    p = parse_landing_html(html)
    found = [urljoin(base_url, u) for u in p.meta.get("citation_pdf_url", [])]
    if p.alt_pdf:
        found.append(urljoin(base_url, p.alt_pdf))
    host = urlsplit(base_url).hostname
    for href, text in p.anchors:
        url = urljoin(base_url, href)
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname == host and (
                parts.path.lower().endswith(".pdf") or _PDF_PATH_RE.search(parts.path) or "pdf" in text.lower()):
            found.append(url)
    return list(dict.fromkeys(found))[:MAX_PDF_URLS_PER_PAGE]


def pdf_url_from_html(html: str, base_url: str) -> str | None:
    urls = pdf_urls_from_html(html, base_url)
    return urls[0] if urls else None


class PDFDownloader:
    def __init__(self, storage: StorageManager, settings: Settings | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.storage, self.s, self.transport = storage, settings or get_settings(), transport

    async def download_first_valid(self, links: list[OALink], max_mb: int) -> DownloadOutcome:
        out = DownloadOutcome()
        max_bytes = max_mb * 1024 * 1024
        landing_tried = 0
        for link in links:
            if out.attempts >= MAX_ATTEMPTS:
                break
            if link.kind == "landing":
                if landing_tried >= MAX_LANDING_PAGES:
                    continue
                landing_tried += 1
                for pdf_url in await self._pdfs_from_landing(link.url, out):
                    if out.attempts >= MAX_ATTEMPTS:
                        break
                    if await self._attempt(link, pdf_url, link.url, max_bytes, out):
                        return out
            elif await self._attempt(link, link.url, None, max_bytes, out):
                return out
        return out

    async def _pdfs_from_landing(self, url: str, out: DownloadOutcome) -> list[str]:
        try:
            body, ctype, final = await fetch_limited(url, MAX_LANDING_BYTES, timeout=20, allow_private=self.s.allow_private_urls,
                                                     transport=self.transport, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        except (UnsafeURLError, httpx.HTTPError) as exc:
            out.failures.append((url, "unsafe_url" if isinstance(exc, UnsafeURLError) else "http_error"))
            return []
        if "pdf" in ctype.lower() and body.startswith(b"%PDF"):
            return [final]
        urls = pdf_urls_from_html(body.decode("utf-8", "ignore"), final)
        if not urls:
            out.failures.append((url, "html_page"))
        return urls

    async def _attempt(self, link: OALink, url: str, referer: str | None, max_bytes: int, out: DownloadOutcome) -> bool:
        """Direct download, then (for dead links) an Internet Archive copy. Returns True when a valid PDF was stored."""
        out.attempts += 1
        res = await self._try(link, url, max_bytes, out, referer)
        last = out.failures[-1] if out.failures else None
        if res is None and runtime.get("wayback_fallback") and last and last[0] == url and last[1] in ("http_error", "timeout"):
            snap = await self._wayback_snapshot(url)
            if snap:
                out.attempts += 1
                res = await self._try(OALink(snap, "wayback", "pdf", link.version, link.license, "repository"), snap, max_bytes, out, None)
        if res:
            out.result = res
            return True
        return False

    async def _wayback_snapshot(self, url: str) -> str | None:
        try:
            body, _, _ = await fetch_limited(f"{WAYBACK_API}?url={quote(url, safe='')}", 64_000, timeout=15,
                                             allow_private=self.s.allow_private_urls, transport=self.transport,
                                             headers={"Accept": "application/json"})
            closest = ((json.loads(body).get("archived_snapshots") or {}).get("closest")) or {}
        except (UnsafeURLError, httpx.HTTPError, ValueError):
            return None
        snap = closest.get("url") if closest.get("available") and str(closest.get("status", "200")) == "200" else None
        if not snap or "web.archive.org/web/" not in snap:
            return None
        # `id_` asks the archive for the original bytes (no toolbar/banner injected), `https` avoids a redirect
        return re.sub(r"(/web/\d{8,14})(/)", r"\1id_\2", snap.replace("http://", "https://", 1), count=1)

    async def _try(self, link: OALink, url: str, max_bytes: int, out: DownloadOutcome, referer: str | None = None) -> DownloadResult | None:
        for attempt in (1, 2):  # one retry for transient server/network errors
            reason, retry_after, res = await self._fetch_once(link, url, max_bytes, referer)
            if res is not None:
                return res
            if reason in ("http_error_transient", "timeout") and attempt == 1:
                await asyncio.sleep(min(retry_after or 1.0, 4.0))
                continue
            out.failures.append((url, "http_error" if reason == "http_error_transient" else reason))
            return None
        return None

    async def _fetch_once(self, link: OALink, url: str, max_bytes: int, referer: str | None):
        part = self.storage.part_path()
        headers = {"Accept": "application/pdf,*/*;q=0.8"}
        if referer:
            headers["Referer"] = referer  # what a browser sends when following the page's own PDF link
        try:
            async with safe_stream(url, timeout=45, allow_private=self.s.allow_private_urls, transport=self.transport, headers=headers) as (resp, final_url):
                if resp.status_code >= 400:
                    transient = resp.status_code in TRANSIENT_STATUS
                    try:
                        retry_after = float(resp.headers.get("retry-after", 0) or 0)
                    except ValueError:
                        retry_after = 0.0
                    return ("http_error_transient" if transient else "http_error"), retry_after, None
                declared = int(resp.headers.get("content-length") or 0)
                if declared > max_bytes:
                    return "too_large", 0.0, None
                h, size, first = hashlib.sha256(), 0, True
                with part.open("wb") as f:
                    async for chunk in resp.aiter_bytes(64 * 1024):
                        if first:
                            first = False
                            if b"%PDF-" not in chunk[:1024]:
                                part.unlink(missing_ok=True)
                                return ("html_page" if chunk.lstrip()[:1] == b"<" else "not_pdf"), 0.0, None
                        size += len(chunk)
                        if size > max_bytes:
                            part.unlink(missing_ok=True)
                            return "too_large", 0.0, None
                        h.update(chunk)
                        f.write(chunk)
            check = await run_blocking(validate_pdf, part, max_bytes)
            if not check.ok:
                part.unlink(missing_ok=True)
                return (check.reason or "corrupt"), 0.0, None
            return "ok", 0.0, DownloadResult(part, h.hexdigest(), size, check.pages, link, final_url)
        except UnsafeURLError as exc:
            log.warning("blocked unsafe URL (%s)", exc)
            part.unlink(missing_ok=True)
            return "unsafe_url", 0.0, None
        except httpx.TimeoutException:
            part.unlink(missing_ok=True)
            return "timeout", 0.0, None
        except httpx.HTTPError as exc:  # connection reset, TLS hiccup, ... usually transient
            log.info("download failed: %s", type(exc).__name__)
            part.unlink(missing_ok=True)
            return "http_error_transient", 0.0, None
