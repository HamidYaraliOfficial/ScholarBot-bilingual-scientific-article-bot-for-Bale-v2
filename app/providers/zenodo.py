"""Zenodo — open repository (CERN/OpenAIRE). Only records with open access and a PDF file are used; for a journal DOI the
record must declare itself identical to / a version of that DOI, so unrelated records that merely cite it are ignored."""
from __future__ import annotations

from .base import ArticleMeta, OALink, Provider, Ref, normalize_doi, strip_tags

BASE = "https://zenodo.org/api/records"
SAME_WORK_RELATIONS = {"isidenticalto", "isversionof", "isvariantformof"}


def parse_hit(hit: dict, wanted_doi: str | None = None) -> ArticleMeta | None:
    m = hit.get("metadata") or {}
    if m.get("access_right") != "open":
        return None
    own = normalize_doi(hit.get("doi") or m.get("doi"))
    related = {normalize_doi(r.get("identifier")): (r.get("relation") or "").lower() for r in m.get("related_identifiers") or []}
    if wanted_doi and wanted_doi != own and related.get(wanted_doi) not in SAME_WORK_RELATIONS:
        return None
    links = []
    for f in hit.get("files") or []:
        url = (f.get("links") or {}).get("self")
        if url and (f.get("key") or "").lower().endswith(".pdf"):
            links.append(OALink(url, "zenodo", "pdf", None, (m.get("license") or {}).get("id"), "repository"))
    authors = [c.get("name") for c in m.get("creators") or [] if c.get("name")]
    year = (m.get("publication_date") or "")[:4]
    journal = m.get("journal") or {}
    return ArticleMeta(
        title=strip_tags(m.get("title")) or "", authors=authors, year=int(year) if year.isdigit() else None,
        journal=journal.get("title"), volume=journal.get("volume"), issue=journal.get("issue"), pages=journal.get("pages"),
        abstract=strip_tags(m.get("description")), keywords=m.get("keywords") or [],
        work_type=(m.get("resource_type") or {}).get("subtype") or (m.get("resource_type") or {}).get("type"),
        doi=wanted_doi or own, landing_url=(hit.get("links") or {}).get("html"), access_status="open",
        license=(m.get("license") or {}).get("id"), sources=["zenodo"], links=links)


class Zenodo(Provider):
    name = "zenodo"
    supports_search = True
    description = "Zenodo — open research repository"

    async def lookup(self, ref: Ref) -> ArticleMeta | None:
        if not ref.doi:
            return None
        q = f'doi:"{ref.doi}" OR related.identifier:"{ref.doi}"'
        data = await self.http.get_json(BASE, {"q": q, "size": 5, "type": "publication"})
        metas = [x for h in ((data or {}).get("hits") or {}).get("hits") or [] if (x := parse_hit(h, ref.doi))]
        with_files = [x for x in metas if x.links]
        return (with_files or metas or [None])[0]

    async def search(self, query: str, kind: str, limit: int) -> list[ArticleMeta]:
        clean = query.replace('"', " ")
        q = f'creators.name:"{clean}"' if kind == "author" else f'metadata.title:"{clean}"'
        data = await self.http.get_json(BASE, {"q": q, "size": min(limit, 25), "type": "publication"})
        return [x for h in ((data or {}).get("hits") or {}).get("hits") or [] if (x := parse_hit(h))]

    async def health_check(self) -> None:
        await self.http.get_json(BASE, {"q": "open science", "size": 1, "type": "publication"})
