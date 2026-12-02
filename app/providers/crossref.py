"""Crossref REST API — authoritative bibliographic metadata (no PDFs)."""
from __future__ import annotations

import re
from urllib.parse import quote

from .base import ArticleMeta, OALink, Provider, Ref, strip_tags

BASE = "https://api.crossref.org"


def _year(item: dict) -> int | None:
    for key in ("issued", "published-print", "published-online", "published", "created"):
        parts = (item.get(key) or {}).get("date-parts") or [[None]]
        if parts and parts[0] and parts[0][0]:
            return int(parts[0][0])
    return None


_CC_RE = re.compile(r"creativecommons\.org/(licenses|publicdomain)/([a-z\-]+)(?:/([\d.]+))?", re.I)


def cc_name(url: str) -> str | None:
    """'https://creativecommons.org/licenses/by-nc/4.0/' -> 'cc-by-nc-4.0' (None if not a Creative Commons URL)."""
    m = _CC_RE.search(url or "")
    if not m:
        return None
    kind, name, version = m.groups()
    return ("cc-" + name.lower() + (f"-{version}" if version else "")) if kind.lower() == "licenses" else f"cc-{name.lower()}"


def open_links_from_licence(item: dict) -> list[OALink]:
    """Crossref lists publisher full-text URLs for text mining. They are legal to fetch for everyone only when the work
    carries an *open* Creative Commons licence that already applies (no embargo), so nothing else is returned."""
    licences = [l for l in item.get("license") or [] if cc_name(l.get("URL", "")) and not int(l.get("delay-in-days") or 0)]
    if not licences:
        return []
    lic = licences[0]
    name = cc_name(lic["URL"])
    version = {"vor": "publishedVersion", "am": "acceptedVersion", "tdm": None}.get(lic.get("content-version"))
    links: list[OALink] = []
    for l in item.get("link") or []:
        url, ctype = l.get("URL"), (l.get("content-type") or "").lower()
        if not url:
            continue
        if "pdf" in ctype or ctype == "unspecified" and url.lower().split("?")[0].endswith(".pdf"):
            links.append(OALink(url, "crossref", "pdf", version, name, "publisher"))
        elif "html" in ctype:
            links.append(OALink(url, "crossref", "landing", version, name, "publisher"))
    return links


def parse_item(item: dict) -> ArticleMeta:
    authors = []
    for a in item.get("author") or []:
        name = " ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name")
        if name:
            authors.append(name)
    lic = next((l.get("URL") for l in item.get("license") or [] if l.get("content-version") == "vor"), None)
    first = lambda k: (item.get(k) or [None])[0]  # noqa: E731
    return ArticleMeta(
        title=strip_tags(first("title")) or "", original_title=strip_tags(first("original-title")), authors=authors,
        year=_year(item), journal=strip_tags(first("container-title")), volume=item.get("volume"),
        issue=item.get("issue"), pages=item.get("page"), issn=first("ISSN"), publisher=item.get("publisher"),
        abstract=strip_tags(item.get("abstract")), keywords=item.get("subject") or [], work_type=item.get("type"),
        doi=(item.get("DOI") or "").lower() or None, landing_url=(item.get("resource") or {}).get("primary", {}).get("URL")
        or item.get("URL"), license=lic, sources=["crossref"], links=open_links_from_licence(item))


class Crossref(Provider):
    name = "crossref"
    supports_search = True
    description = "Crossref REST API — bibliographic metadata"

    def _params(self, **kw) -> dict:
        if self.settings.contact_email:
            kw["mailto"] = self.settings.contact_email
        return kw

    async def lookup(self, ref: Ref) -> ArticleMeta | None:
        if not ref.doi:
            return None
        data = await self.http.get_json(f"{BASE}/works/{quote(ref.doi, safe='/()')}", self._params(), allow_404=True)
        return parse_item(data["message"]) if data and data.get("message") else None

    async def search(self, query: str, kind: str, limit: int) -> list[ArticleMeta]:
        field = "query.author" if kind == "author" else "query.bibliographic"
        data = await self.http.get_json(f"{BASE}/works", self._params(**{field: query, "rows": limit}))
        return [parse_item(i) for i in (data or {}).get("message", {}).get("items", []) if i.get("DOI")]

    async def doi_for_alt_id(self, alt_id: str) -> str | None:
        """Publisher-internal id (e.g. an Elsevier PII from a ScienceDirect URL) -> DOI."""
        data = await self.http.get_json(f"{BASE}/works", self._params(filter=f"alternative-id:{alt_id}", rows=1, select="DOI"))
        items = ((data or {}).get("message") or {}).get("items") or []
        return (items[0].get("DOI") or "").lower() or None if items else None

    async def health_check(self) -> None:
        await self.http.get_json(f"{BASE}/works", self._params(rows=1, select="DOI"))
