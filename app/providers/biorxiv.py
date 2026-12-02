"""bioRxiv / medRxiv — preprints (DOI prefix 10.1101). Official API: https://api.biorxiv.org"""
from __future__ import annotations

from .base import ArticleMeta, OALink, Provider, Ref, strip_tags

BASE = "https://api.biorxiv.org/details"
SERVERS = {"biorxiv": "https://www.biorxiv.org", "medrxiv": "https://www.medrxiv.org"}


def parse_collection(collection: list[dict], server: str) -> ArticleMeta | None:
    if not collection:
        return None
    latest = collection[-1]  # versions are listed oldest -> newest
    doi = (latest.get("doi") or "").lower()
    ver = str(latest.get("version") or "1")
    host = SERVERS.get((latest.get("server") or server).lower(), SERVERS[server])
    year = (latest.get("date") or "")[:4]
    lic = latest.get("license")
    return ArticleMeta(
        title=strip_tags(latest.get("title")) or "", authors=[a.strip() for a in (latest.get("authors") or "").split(";") if a.strip()],
        year=int(year) if year.isdigit() else None, journal=latest.get("server") or "bioRxiv", abstract=strip_tags(latest.get("abstract")),
        work_type="preprint", doi=doi, landing_url=f"{host}/content/{doi}v{ver}", access_status="open", license=lic, publisher="Cold Spring Harbor Laboratory",
        sources=["biorxiv"], links=[OALink(f"{host}/content/{doi}v{ver}.full.pdf", "biorxiv", "pdf", "submittedVersion", lic, "repository")])


class BioRxiv(Provider):
    name = "biorxiv"
    description = "bioRxiv / medRxiv — life-science preprints"

    def supports(self, ref: Ref) -> bool:
        return bool(ref.doi and ref.doi.startswith("10.1101/"))

    async def lookup(self, ref: Ref) -> ArticleMeta | None:
        if not self.supports(ref):
            return None
        for server in SERVERS:  # a DOI belongs to exactly one of the two servers
            data = await self.http.get_json(f"{BASE}/{server}/{ref.doi}", allow_404=True)
            meta = parse_collection((data or {}).get("collection") or [], server)
            if meta:
                return meta
        return None

    async def health_check(self) -> None:
        await self.http.get_json(f"{BASE}/biorxiv/10.1101/2020.03.22.002386", allow_404=True)
