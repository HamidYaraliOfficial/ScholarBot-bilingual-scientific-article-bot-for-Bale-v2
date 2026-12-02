"""Semantic Scholar Academic Graph API — `openAccessPdf` links aggregated from publishers and repositories.
Keyless access works (shared, dynamically throttled pool); a free key raises the limit."""
from __future__ import annotations

from .base import ArticleMeta, OALink, Provider, Ref, normalize_doi, strip_tags

BASE = "https://api.semanticscholar.org/graph/v1"
FIELDS = "title,year,venue,authors,abstract,externalIds,isOpenAccess,openAccessPdf,publicationTypes,journal"


def _license(raw: str | None) -> str | None:
    """'CCBY' -> 'cc-by', 'CCBY-NC' -> 'cc-by-nc' (S2 uses a compact form)."""
    if not raw:
        return None
    raw = raw.strip().lower()
    return "cc-" + raw[2:] if raw.startswith("cc") and not raw.startswith("cc-") else raw


def parse_paper(p: dict) -> ArticleMeta:
    ids = p.get("externalIds") or {}
    oa = p.get("openAccessPdf") or {}
    links: list[OALink] = []
    if oa.get("url"):
        host = "repository" if (oa.get("status") or "").upper() == "GREEN" else "publisher"
        links.append(OALink(oa["url"], "semantic_scholar", "pdf", None, _license(oa.get("license")), host))
    journal = p.get("journal") or {}
    pmc = ids.get("PubMedCentral")
    return ArticleMeta(
        title=strip_tags(p.get("title")) or "", authors=[a["name"] for a in p.get("authors") or [] if a.get("name")],
        year=p.get("year"), journal=journal.get("name") or p.get("venue") or None, volume=journal.get("volume"),
        pages=journal.get("pages"), abstract=strip_tags(p.get("abstract")), work_type=(p.get("publicationTypes") or [None])[0],
        doi=normalize_doi(ids.get("DOI")), arxiv_id=ids.get("ArXiv"), pmid=ids.get("PubMed"),
        pmcid=f"PMC{pmc}" if pmc and not str(pmc).startswith("PMC") else pmc,
        access_status="open" if p.get("isOpenAccess") else "unknown", license=_license(oa.get("license")),
        sources=["semantic_scholar"], links=links)


class SemanticScholar(Provider):
    name = "semantic_scholar"
    supports_search = True
    key_env = "SEMANTIC_SCHOLAR_API_KEY"
    description = "Semantic Scholar — open-access PDF links across publishers and repositories"

    def _headers(self) -> dict:
        return {"x-api-key": self.settings.semantic_scholar_api_key} if self.settings.semantic_scholar_api_key else {}

    def supports(self, ref: Ref) -> bool:
        return bool(ref.doi or ref.arxiv_id or ref.pmid or ref.pmcid)

    async def lookup(self, ref: Ref) -> ArticleMeta | None:
        if ref.doi:
            ident = f"DOI:{ref.doi}"
        elif ref.arxiv_id:
            ident = f"ARXIV:{ref.arxiv_id}"
        elif ref.pmid:
            ident = f"PMID:{ref.pmid}"
        elif ref.pmcid:
            digits = ref.pmcid[3:] if ref.pmcid.upper().startswith("PMC") else ref.pmcid
            ident = f"PMCID:{digits}"
        else:
            return None
        data = await self.http.get_json(f"{BASE}/paper/{ident}", {"fields": FIELDS}, headers=self._headers(), allow_404=True)
        return parse_paper(data) if data and data.get("title") else None

    async def search(self, query: str, kind: str, limit: int) -> list[ArticleMeta]:
        if kind == "author":  # S2 searches authors in a separate two-step API; the other sources cover author queries
            return []
        data = await self.http.get_json(f"{BASE}/paper/search", {"query": query, "limit": limit, "fields": FIELDS}, headers=self._headers())
        return [parse_paper(p) for p in (data or {}).get("data") or [] if p.get("title")]

    async def health_check(self) -> None:
        # a 404 still proves the server is up (it merely does not know this DOI), so it counts as reachable
        await self.http.get_json(f"{BASE}/paper/DOI:10.1038/nature12373", {"fields": "title"}, headers=self._headers(), allow_404=True)
