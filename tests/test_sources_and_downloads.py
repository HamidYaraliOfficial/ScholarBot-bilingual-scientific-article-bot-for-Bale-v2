"""New open-access sources, download robustness (landing pages, retries, Internet Archive, DOI landing), server checks."""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlalchemy import select

from app.core.runtime_settings import runtime
from app.database.database import session_scope
from app.database.models import Article, ProviderConfig
from app.main import create_app
from app.providers.base import OALink, Ref
from app.providers.crossref import cc_name, open_links_from_licence
from app.providers.registry import ProviderManager
from app.services.parsing import doi_in_url, pii_in_url
from app.services.pdf_downloader import PDFDownloader, pdf_urls_from_html
from app.services.storage_manager import StorageManager
from tests.helpers import DOI, HostMock, jresp, make_pdf, standard_providers
from tests.test_pipeline import run


def mgr(mock, settings):
    return ProviderManager(settings, mock.transport())


# ------------------------------------------------------------------------------------------------ new sources
async def test_semantic_scholar_open_access_pdf_and_identifier_prefixes(settings):
    settings.semantic_scholar_api_key = "S2KEY"
    seen = []

    def handler(r):
        seen.append(r)
        if r.url.path.endswith("/paper/search"):
            return jresp({"data": [{"title": "Found By Title", "year": 2021, "externalIds": {"DOI": "10.5/xyz"}}]})
        return jresp({"title": "Deep Learning for Open Science", "year": 2024, "venue": "J. Open", "authors": [{"name": "Ada Lovelace"}],
                      "externalIds": {"DOI": "10.1234/ABC", "ArXiv": "2401.00001", "PubMed": "42", "PubMedCentral": "999"}, "isOpenAccess": True,
                      "openAccessPdf": {"url": "https://repo.example.org/s2.pdf", "status": "GREEN", "license": "CCBY-NC"},
                      "journal": {"name": "Journal of Open Research", "volume": "12", "pages": "1-9"}})
    pm = mgr(HostMock().on("api.semanticscholar.org", handler), settings)
    p = pm.providers["semantic_scholar"]
    meta = await p.lookup(Ref(doi=DOI))
    assert meta.doi == DOI and meta.pmcid == "PMC999" and meta.arxiv_id == "2401.00001" and meta.access_status == "open"
    assert meta.links[0].url == "https://repo.example.org/s2.pdf" and meta.links[0].license == "cc-by-nc" and meta.links[0].host_type == "repository"
    assert seen[0].headers["x-api-key"] == "S2KEY" and seen[0].url.path.endswith("/paper/DOI:10.1234/abc")
    for ref, ident in [(Ref(arxiv_id="2401.00001"), "ARXIV:2401.00001"), (Ref(pmid="42"), "PMID:42"), (Ref(pmcid="PMC999"), "PMCID:999")]:
        await p.lookup(ref)
        assert seen[-1].url.path.endswith(f"/paper/{ident}"), ident
    assert not p.supports(Ref()) and p.supports(Ref(pmid="1"))
    n = len(seen)
    assert await p.search("someone", "author", 5) == [] and len(seen) == n            # author search is left to the other sources
    assert (await p.search("a title", "title", 5))[0].title == "Found By Title"
    await pm.aclose()


async def test_semantic_scholar_empty_pdf_url_and_not_found(settings):
    m = HostMock().on("api.semanticscholar.org", lambda r: jresp({"title": "T", "externalIds": {"DOI": "10.1/x"}, "isOpenAccess": True,
                                                                    "openAccessPdf": {"url": "", "status": "GOLD"}}) if "10.1/x" in str(r.url) else None)
    pm = mgr(m, settings)
    assert (await pm.providers["semantic_scholar"].lookup(Ref(doi="10.1/x"))).links == []
    assert await pm.providers["semantic_scholar"].lookup(Ref(doi="10.9/none")) is None
    await pm.aclose()


ZENODO = {"hits": {"hits": [
    {"id": 1, "doi": "10.5281/zenodo.1", "links": {"html": "https://zenodo.org/records/1"}, "files": [{"key": "paper.pdf", "links": {"self": "https://zenodo.org/api/records/1/files/paper.pdf/content"}}],
     "metadata": {"title": "Own DOI record", "access_right": "open", "creators": [{"name": "Lovelace, Ada"}], "publication_date": "2022-03-01", "license": {"id": "cc-by-4.0"}}},
    {"id": 2, "doi": "10.5281/zenodo.2", "files": [{"key": "cites.pdf", "links": {"self": "https://zenodo.org/api/records/2/files/cites.pdf/content"}}],
     "metadata": {"title": "Merely cites the paper", "access_right": "open", "related_identifiers": [{"identifier": "10.1234/abc", "relation": "cites", "scheme": "doi"}]}},
    {"id": 3, "doi": "10.5281/zenodo.3", "files": [{"key": "closed.pdf", "links": {"self": "https://zenodo.org/api/records/3/files/closed.pdf/content"}}],
     "metadata": {"title": "Closed copy", "access_right": "closed", "related_identifiers": [{"identifier": "10.1234/abc", "relation": "isIdenticalTo", "scheme": "doi"}]}},
    {"id": 4, "doi": "10.5281/zenodo.4", "links": {"html": "https://zenodo.org/records/4"}, "files": [{"key": "data.csv", "links": {"self": "https://zenodo.org/api/records/4/files/data.csv/content"}},
                                                                                                   {"key": "Preprint.PDF", "links": {"self": "https://zenodo.org/api/records/4/files/Preprint.PDF/content"}}],
     "metadata": {"title": "Author-deposited copy", "access_right": "open", "license": {"id": "cc-by-4.0"}, "creators": [{"name": "Ada Lovelace"}],
                  "related_identifiers": [{"identifier": "10.1234/ABC", "relation": "isIdenticalTo", "scheme": "doi"}]}}]}}


async def test_zenodo_only_trusts_open_records_of_the_same_work(settings):
    m = HostMock().on("zenodo.org", lambda r: jresp(ZENODO)); pm = mgr(m, settings)
    meta = await pm.providers["zenodo"].lookup(Ref(doi=DOI))
    assert meta.doi == DOI and meta.title == "Author-deposited copy"                       # not the citing, closed or unrelated records
    assert [l.url for l in meta.links] == ["https://zenodo.org/api/records/4/files/Preprint.PDF/content"] and meta.links[0].license == "cc-by-4.0"
    own = await pm.providers["zenodo"].lookup(Ref(doi="10.5281/zenodo.1"))
    assert own.doi == "10.5281/zenodo.1" and own.year == 2022 and own.links[0].url.endswith("paper.pdf/content")
    found = await pm.providers["zenodo"].search("Author-deposited", "title", 5)
    assert {x.title for x in found} == {"Own DOI record", "Merely cites the paper", "Author-deposited copy"}   # closed records are never offered
    await pm.providers["zenodo"].search("Ada", "author", 3)
    assert "creators.name" in str(m.calls[-1].url)
    await pm.aclose()


async def test_biorxiv_medrxiv_versions_and_scope(settings):
    calls = []

    def handler(r):
        calls.append(r.url.path)
        if "/details/medrxiv/" in r.url.path:
            return jresp({"collection": [{"doi": "10.1101/2020.05.05.20091546", "title": "A med preprint", "authors": "Doe, J.; Roe, R.", "date": "2020-05-08",
                                          "version": "1", "license": "cc_by", "server": "medRxiv", "abstract": "<p>x</p>"},
                                         {"doi": "10.1101/2020.05.05.20091546", "title": "A med preprint", "authors": "Doe, J.; Roe, R.", "date": "2020-06-01",
                                          "version": "2", "license": "cc_by", "server": "medRxiv"}]})
        return jresp({"collection": []})
    pm = mgr(HostMock().on("api.biorxiv.org", handler), settings)
    p = pm.providers["biorxiv"]
    meta = await p.lookup(Ref(doi="10.1101/2020.05.05.20091546"))
    assert calls == ["/details/biorxiv/10.1101/2020.05.05.20091546", "/details/medrxiv/10.1101/2020.05.05.20091546"]
    assert meta.links[0].url == "https://www.medrxiv.org/content/10.1101/2020.05.05.20091546v2.full.pdf" and meta.year == 2020
    assert meta.authors == ["Doe, J.", "Roe, R."] and meta.work_type == "preprint"
    assert not p.supports(Ref(doi="10.1038/x")) and await p.lookup(Ref(doi="10.1038/x")) is None and len(calls) == 2
    await pm.aclose()


def test_crossref_links_are_used_only_for_open_creative_commons_licences():
    link = [{"URL": "https://pub.example.com/a.pdf", "content-type": "application/pdf", "intended-application": "text-mining"},
            {"URL": "https://pub.example.com/a.html", "content-type": "text/html"}, {"URL": "https://pub.example.com/a.xml", "content-type": "text/xml"}]
    lic = lambda url, **kw: [{"URL": url, "content-version": "vor", **kw}]          # noqa: E731
    got = open_links_from_licence({"license": lic("https://creativecommons.org/licenses/by/4.0/"), "link": link})
    assert [(l.url, l.kind, l.license, l.version) for l in got] == [("https://pub.example.com/a.pdf", "pdf", "cc-by-4.0", "publishedVersion"),
                                                                    ("https://pub.example.com/a.html", "landing", "cc-by-4.0", "publishedVersion")]
    assert open_links_from_licence({"license": lic("https://www.elsevier.com/tdm/userlicense/1.0/"), "link": link}) == []        # publisher licence: nothing
    assert open_links_from_licence({"license": lic("https://creativecommons.org/licenses/by/4.0/", **{"delay-in-days": 365}), "link": link}) == []   # embargoed
    assert open_links_from_licence({"link": link}) == []
    assert cc_name("http://creativecommons.org/licenses/by-nc-nd/3.0/") == "cc-by-nc-nd-3.0" and cc_name("https://creativecommons.org/publicdomain/zero/1.0/") == "cc-zero"
    assert cc_name("https://example.org/license") is None


# ------------------------------------------------------------------------------------------------ downloader
def downloader(settings, mock):
    return PDFDownloader(StorageManager(settings), settings, mock.transport())


async def test_landing_page_without_meta_tag_uses_same_host_pdf_link_and_sends_referer(settings, public_dns):
    page = ('<html><body><a href="/about">About</a><a href="https://evil.example.net/x.pdf">other host</a>'
            '<a href="/bitstream/handle/1/paper.pdf">Download PDF</a></body></html>')
    seen = {}

    def serve(r):
        if r.url.path == "/handle/1":
            return httpx.Response(200, text=page, headers={"content-type": "text/html"})
        if r.url.path.startswith("/bitstream/"):
            seen["referer"] = r.headers.get("referer")
            return httpx.Response(200, content=make_pdf(2), headers={"content-type": "application/pdf"}) if seen["referer"] == "https://repo.example.org/handle/1" else httpx.Response(403)
        return None
    m = HostMock().on("repo.example.org", serve).on("evil.example.net", lambda r: httpx.Response(200, content=make_pdf(1)))
    out = await downloader(settings, m).download_first_valid([OALink("https://repo.example.org/handle/1", "core", "landing")], 20)
    assert out.result and out.result.pages == 2 and seen["referer"] == "https://repo.example.org/handle/1"
    assert m.count("evil.example.net") == 0                                                  # links to other hosts are not followed
    assert pdf_urls_from_html(page, "https://repo.example.org/handle/1") == ["https://repo.example.org/bitstream/handle/1/paper.pdf"]
    meta_page = '<meta name="citation_pdf_url" content="/files/x.pdf"><link rel="alternate" type="application/pdf" href="/alt.pdf">'
    assert pdf_urls_from_html(meta_page, "https://j.example.org/a/1") == ["https://j.example.org/files/x.pdf", "https://j.example.org/alt.pdf"]


async def test_transient_errors_are_retried_once(settings, public_dns, monkeypatch):
    async def no_sleep(*a, **k):
        return None
    monkeypatch.setattr("app.services.pdf_downloader.asyncio.sleep", no_sleep)
    n = {"c": 0}

    def flaky(r):
        n["c"] += 1
        if n["c"] == 1:
            return httpx.Response(503, headers={"retry-after": "1"})
        return httpx.Response(200, content=make_pdf(), headers={"content-type": "application/pdf"})
    out = await downloader(settings, HostMock().on("repo.example.org", flaky)).download_first_valid([OALink("https://repo.example.org/p.pdf", "unpaywall")], 20)
    assert out.result and n["c"] == 2
    n["c"] = 0

    def gone(r):
        n["c"] += 1
        return httpx.Response(404)
    runtime._v["wayback_fallback"] = False
    out = await downloader(settings, HostMock().on("repo.example.org", gone)).download_first_valid([OALink("https://repo.example.org/p.pdf", "unpaywall")], 20)
    assert out.result is None and n["c"] == 1 and out.reason == "http_error"            # a 404 is final: no pointless retry


def wayback_mocks(snapshot_ok=True):
    pdf = make_pdf(3)
    m = HostMock()
    m.on("repo.example.org", lambda r: httpx.Response(404))
    m.on("archive.org", lambda r: jresp({"archived_snapshots": {"closest": {
        "available": True, "status": "200", "url": "http://web.archive.org/web/20230101000000/https://repo.example.org/paper.pdf"}}}))
    m.on("web.archive.org", lambda r: httpx.Response(200, content=pdf, headers={"content-type": "application/pdf"}) if snapshot_ok else httpx.Response(404))
    return m


async def test_dead_open_access_link_falls_back_to_internet_archive_copy(settings, public_dns):
    m = wayback_mocks()
    out = await downloader(settings, m).download_first_valid([OALink("https://repo.example.org/paper.pdf", "unpaywall", "pdf", None, "cc-by")], 20)
    assert out.result and out.result.link.source == "wayback" and out.result.pages == 3 and out.result.link.license == "cc-by"
    snapshot_calls = [str(r.url) for r in m.calls if (r.headers.get("host") or "") == "web.archive.org"]
    assert snapshot_calls and "/web/20230101000000id_/" in snapshot_calls[0] and snapshot_calls[0].startswith("https://")      # raw original bytes
    runtime._v["wayback_fallback"] = False
    m2 = wayback_mocks()
    out = await downloader(settings, m2).download_first_valid([OALink("https://repo.example.org/paper.pdf", "unpaywall")], 20)
    assert out.result is None and m2.count("archive.org") == 0                             # switched off: the archive is never contacted
    runtime._v["wayback_fallback"] = True
    out = await downloader(settings, wayback_mocks(snapshot_ok=False)).download_first_valid([OALink("https://repo.example.org/paper.pdf", "unpaywall")], 20)
    assert out.result is None and out.attempts == 2


async def test_login_wall_is_not_sent_to_the_archive(settings, public_dns):
    m = wayback_mocks()
    m.on("repo.example.org", lambda r: httpx.Response(200, text="<html>please log in</html>", headers={"content-type": "text/html"}))
    out = await downloader(settings, m).download_first_valid([OALink("https://repo.example.org/paper.pdf", "unpaywall")], 20)
    assert out.result is None and out.reason == "html_page" and m.count("archive.org") == 0


# ------------------------------------------------------------------------------------------------ pipeline
async def test_doi_landing_page_is_the_last_resort_for_open_access_articles(services):
    services.mocks["downloads"].handlers["repo.example.org"] = lambda r: (httpx.Response(404) if r.url.path == "/paper.pdf" else httpx.Response(
        200, content=make_pdf(2), headers={"content-type": "application/pdf"}) if r.url.path == "/real.pdf" else None)
    html = '<html><head><meta name="citation_pdf_url" content="https://repo.example.org/real.pdf"></head></html>'
    services.mocks["downloads"].handlers["doi.org"] = lambda r: httpx.Response(200, text=html, headers={"content-type": "text/html"})
    services.mocks["downloads"].handlers["archive.org"] = lambda r: jresp({"archived_snapshots": {}})
    job, rec = await run(services, DOI)
    assert job.status == "sent" and job.source == "doi"
    async with session_scope() as s:
        art = (await s.execute(select(Article))).scalars().one()
        assert art.file.source == "doi" and art.pdf_url == "https://repo.example.org/real.pdf"
    # closed article: nothing at all is requested from the publisher
    from tests.helpers import UNPAYWALL_CLOSED
    services.mocks["providers"].on("api.unpaywall.org", lambda r: jresp(UNPAYWALL_CLOSED))
    services.mocks["downloads"].calls.clear()
    async with session_scope() as s:
        await s.execute(Article.__table__.delete())
    job, _ = await run(services, DOI, user_bale=2)
    assert job.error_code == "no_legal_pdf" and services.mocks["downloads"].calls == []


async def test_failed_download_keeps_the_open_access_link_for_the_user(services):
    services.mocks["downloads"].handlers["repo.example.org"] = lambda r: httpx.Response(500)
    services.mocks["downloads"].handlers["archive.org"] = lambda r: jresp({"archived_snapshots": {}})
    services.mocks["downloads"].handlers["doi.org"] = lambda r: httpx.Response(403)
    job, rec = await run(services, DOI)
    assert job.status == "found" and job.error_code == "download_failed"
    async with session_scope() as s:
        art = (await s.execute(select(Article))).scalars().one()
        assert art.pdf_url == "https://repo.example.org/paper.pdf" and art.file is None and art.status == "failed"


async def test_all_new_sources_contribute_links_to_one_article(services):
    pm = services.mocks["providers"]
    pm.on("api.semanticscholar.org", lambda r: jresp({"title": "Deep Learning for Open Science", "externalIds": {"DOI": DOI}, "isOpenAccess": True,
                                                       "openAccessPdf": {"url": "https://repo.example.org/s2.pdf", "status": "GREEN"}}))
    pm.on("zenodo.org", lambda r: jresp(ZENODO))
    pm.on("api.unpaywall.org", lambda r: None)                                # Unpaywall knows nothing
    services.mocks["downloads"].handlers["repo.example.org"] = lambda r: (httpx.Response(200, content=make_pdf(), headers={"content-type": "application/pdf"})
                                                                          if r.url.path == "/s2.pdf" else httpx.Response(404))
    job, _ = await run(services, DOI)
    assert job.status == "sent" and job.source == "semantic_scholar"            # found through the new source only


async def test_publisher_url_patterns_nature_and_sciencedirect(services):
    assert doi_in_url("https://www.nature.com/articles/s41586-019-1666-5") == "10.1038/s41586-019-1666-5"
    assert doi_in_url("https://www.nature.com/articles/d41586-020-00502-w?utm=1") == "10.1038/d41586-020-00502-w"
    assert doi_in_url("https://www.nature.com/articles/nature12373") == "10.1038/nature12373"
    assert doi_in_url("https://www.nature.com/articles/s41467-020-14578-5") == "10.1038/s41467-020-14578-5"
    assert doi_in_url("https://example.org/articles/plain") is None and doi_in_url("https://www.nature.com/articles/anything-else") is None
    assert pii_in_url("https://www.sciencedirect.com/science/article/pii/S0092867420300672") == "S0092867420300672"
    assert pii_in_url("https://www.sciencedirect.com/science/article/abs/pii/S0092867420300672?via=ihub") == "S0092867420300672"
    # ScienceDirect pages are bot-protected: the PII is resolved through Crossref and the page itself is never requested
    job, _ = await run(services, "https://www.sciencedirect.com/science/article/pii/S0092867420300672", kind="url")
    assert job.status == "sent"
    assert any("alternative-id" in str(r.url) for r in services.mocks["providers"].calls)
    assert services.mocks["downloads"].count("www.sciencedirect.com") == 0


# ------------------------------------------------------------------------------------------------ server checks
async def test_check_all_reports_every_source(db, settings):
    m = standard_providers()
    m.on("api.crossref.org", lambda r: jresp({"message": {"items": []}}))
    m.on("doaj.org", lambda r: httpx.Response(500))
    pm = mgr(m, settings); await pm.load()
    runtime._v["provider_retries"] = 0
    res = await pm.check_all()
    assert set(res) == set(pm.providers) and len(res) == 10
    assert res["crossref"][0] and res["unpaywall"][0] and not res["doaj"][0] and "unavailable" in res["doaj"][2]
    assert res["core"] == (False, 0, "Set CORE_API_KEY in .env (free key from core.ac.uk/services/api)")     # not configured: explained, not a failure
    async with session_scope() as s:
        assert (await s.get(ProviderConfig, "crossref")).last_status == "ok" and (await s.get(ProviderConfig, "doaj")).last_status == "error"
    await pm.aclose()


async def test_dashboard_test_all_sources_button(client, services):
    from tests.conftest import login
    csrf = await login(client)
    runtime._v["provider_retries"] = 0
    r = await client.post("/sources/test-all", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 303
    page = (await client.get("/sources")).text
    assert "منبع در دسترس است" in page and "test-all" in page
    async with session_scope() as s:
        assert (await s.get(ProviderConfig, "crossref")).last_status == "ok"


async def test_sources_are_checked_at_startup_and_periodically(settings, services, admin_user):
    app = create_app(settings, services, start_background=True)
    async with app.router.lifespan_context(app):
        for _ in range(100):
            async with session_scope() as s:
                if (await s.get(ProviderConfig, "crossref")).last_status == "ok":
                    break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("no start-up source check")
    calls = []

    async def fake_check_all():
        calls.append(1)
        return {}
    services.providers.check_all = fake_check_all
    mt = services.maintenance
    runtime._v["source_check_interval_minutes"] = 30
    mt.last_source_check -= 31 * 60
    await mt.tick()
    assert calls == [1]
    await mt.tick()
    assert calls == [1]                                  # not due again yet
    runtime._v["source_check_interval_minutes"] = 0
    mt.last_source_check -= 99999
    await mt.tick()
    assert calls == [1]                                  # 0 switches the periodic check off
