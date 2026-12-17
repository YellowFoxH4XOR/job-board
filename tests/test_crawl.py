from __future__ import annotations

import json
from collections import Counter

import httpx
import pytest
import yaml

from job_board import discovery
from job_board.crawl import (
    TARGETS,
    CrawlResult,
    crawl_discover,
    extract_candidate,
    latest_index,
    prettify,
)

INDEX = "CC-MAIN-2026-40"
BASE = f"https://index.commoncrawl.org/{INDEX}-index"


def response(status: int, text: str = "", url: str = "https://example.test/") -> httpx.Response:
    return httpx.Response(status, text=text, request=httpx.Request("GET", url))


class FakeFetch:
    """Fetcher stand-in: routes are exact URLs -> text, status int, or a list consumed per call."""

    def __init__(self, routes: dict | None = None):
        self.routes = routes or {}
        self.calls: list[str] = []

    def route(self, url: str, value) -> None:
        self.routes[url] = value

    async def request(self, url: str, *, method: str = "GET", data=None, html: bool = False, cache: bool = True):
        self.calls.append(url)
        value = self.routes.get(url, 404)
        if isinstance(value, list):
            value = value.pop(0)
        if isinstance(value, BaseException):
            raise value
        status, text = (value, "") if isinstance(value, int) else (200, value)
        reply = response(status, text, url)
        reply.raise_for_status()
        return reply

    async def json(self, url: str, **kwargs):
        return (await self.request(url, **kwargs)).json()


def error(status: int) -> httpx.HTTPStatusError:
    reply = response(status)
    return httpx.HTTPStatusError(f"HTTP {status}", request=reply.request, response=reply)


def pages_url(pattern: str) -> str:
    return f"{BASE}?url={pattern}&output=json&showNumPages=true&pageSize=1"


def page_url(pattern: str, page: int) -> str:
    return f"{BASE}?url={pattern}&output=json&pageSize=1&page={page}&fl=url,timestamp"


def lines(*urls: str) -> str:
    return "\n".join(json.dumps({"url": u, "timestamp": "20260101000000"}) for u in urls)


def board(fetch: FakeFetch, pattern: str, *page_bodies) -> None:
    fetch.route(pages_url(pattern), json.dumps({"pages": len(page_bodies), "pageSize": 1, "blocks": len(page_bodies)}))
    for number, body in enumerate(page_bodies):
        fetch.route(page_url(pattern, number), body)


def with_collinfo(fetch: FakeFetch) -> FakeFetch:
    fetch.route("https://index.commoncrawl.org/collinfo.json", json.dumps(
        [{"id": "CC-MAIN-2026-33"}, {"id": INDEX}, {"id": "CC-MAIN-2025-51"}]))
    return fetch


async def no_sleep(_seconds: float) -> None:
    return None


async def test_latest_index_is_newest_collection():
    assert await latest_index(with_collinfo(FakeFetch())) == INDEX


@pytest.mark.parametrize(("url", "expected"), [
    ("https://boards.greenhouse.io/acme/jobs/123", ("greenhouse", "acme", "https://job-boards.greenhouse.io/acme")),
    ("https://job-boards.greenhouse.io/Acme-Corp", ("greenhouse", "Acme-Corp", "https://job-boards.greenhouse.io/Acme-Corp")),
    ("https://jobs.ashbyhq.com/acme/uuid/application", ("ashby", "acme", "https://jobs.ashbyhq.com/acme")),
    ("https://jobs.lever.co/acme/abc", ("lever", "acme", "https://jobs.lever.co/acme")),
    ("https://jobs.eu.lever.co/acme", ("lever", "acme", "https://jobs.eu.lever.co/acme")),
    ("https://apply.workable.com/acme/j/ABC/", ("workable", "acme", "https://apply.workable.com/acme")),
    ("https://careers.smartrecruiters.com/Acme1/x", ("smartrecruiters", "Acme1", "https://jobs.smartrecruiters.com/Acme1")),
    ("https://acme.teamtailor.com/jobs/1-x", ("teamtailor", "acme", "https://acme.teamtailor.com")),
    ("https://acme.jobs.personio.de/job/9", ("personio", "acme", "https://acme.jobs.personio.de")),
    ("https://acme.jobs.personio.com/", ("personio", "acme", "https://acme.jobs.personio.com")),
    ("https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers/job/x", ("workday", "acme", "https://acme.wd5.myworkdayjobs.com/AcmeCareers")),
    ("https://acme.wd1.myworkdayjobs.com/Careers", ("workday", "acme", "https://acme.wd1.myworkdayjobs.com/Careers")),
])
def test_tenant_extraction_and_canonical_urls(url, expected):
    candidate = extract_candidate(url)
    assert candidate is not None
    assert (candidate.kind, candidate.tenant, candidate.url) == expected


@pytest.mark.parametrize("url", [
    "https://job-boards.greenhouse.io/embed/job_board?for=acme",
    "https://boards.greenhouse.io/j/123",
    "https://job-boards.greenhouse.io/",
    "https://apply.workable.com/j/ABC123/",
    "https://jobs.ashbyhq.com/robots.txt",
    "https://www.teamtailor.com/en/",
    "https://www.jobs.personio.de/",
    "https://acme.wd5.myworkdayjobs.com/",
    "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/x/jobs",
    "https://acme.wd5.myworkdayjobs.com/en-US",
    "https://example.com/acme",
    "not a url at all [",
])
def test_reserved_and_tenantless_urls_are_skipped(url):
    assert extract_candidate(url) is None


def test_names_are_prettified():
    assert prettify("acme-corp_labs") == "Acme Corp Labs"


async def test_crawl_validates_tenants_retries_gateway_errors_and_skips_curated():
    fetch = with_collinfo(FakeFetch())
    ashby = "jobs.ashbyhq.com/*"
    board(fetch, ashby,
          lines("https://jobs.ashbyhq.com/live/abc", "https://jobs.ashbyhq.com/empty", "https://jobs.ashbyhq.com/supabase")
          + "\n{truncated json\n\nnot json at all",
          lines("https://jobs.ashbyhq.com/gone", "https://jobs.ashbyhq.com/flaky", "https://jobs.ashbyhq.com/Live/other"))
    # Page 1 first answers 504 and must be retried.
    fetch.route(page_url(ashby, 1), [error(504), lines("https://jobs.ashbyhq.com/gone", "https://jobs.ashbyhq.com/flaky")])
    api = "https://api.ashbyhq.com/posting-api/job-board/"
    fetch.route(api + "live", json.dumps({"jobs": [{"id": 1}, {"id": 2}]}))
    fetch.route(api + "empty", json.dumps({"jobs": []}))
    fetch.route(api + "gone", 404)
    fetch.route(api + "flaky", 500)
    fetch.route(api + "supabase", json.dumps({"jobs": [{"id": 1}]}))
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    result = await crawl_discover(fetch, limit=10, exclude={("ashby", "supabase", "")}, sleep=record_sleep, seed="t")

    assert result.index == INDEX
    assert sleeps == [3]
    assert [r["slug"] for r in result.records] == ["ashby-live"]
    record = result.records[0]
    assert record["name"] == "Live"
    assert record["careers_url"] == "https://jobs.ashbyhq.com/live"
    assert record["directory_url"] == f"{BASE}?url=jobs.ashbyhq.com/*&output=json"
    assert record["discovery_status"] == "crawl_candidate"
    assert record["crawl_job_count"] == 2
    assert {("ashby", "empty", ""), ("ashby", "gone", "")} == set(result.dead)
    assert any("flaky" in failure for failure in result.failures)
    assert api + "supabase" not in fetch.calls  # curated tenant is never probed or duplicated
    assert len([c for c in fetch.calls if c.endswith("/live")]) == 1  # case variants collapse


async def test_crawl_gives_up_on_a_page_after_three_retries_and_continues():
    fetch = with_collinfo(FakeFetch())
    pattern = "jobs.lever.co/*"
    board(fetch, pattern, "", lines("https://jobs.lever.co/acme"))
    fetch.route(page_url(pattern, 0), [error(502), error(504), httpx.ReadTimeout("slow"), error(502)])
    fetch.route("https://api.lever.co/v0/postings/acme?mode=json&limit=1", json.dumps([{"id": "x"}]))
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    result = await crawl_discover(fetch, limit=5, sleep=record_sleep, seed="t", targets=TARGETS)
    assert sleeps == [3, 7]
    assert any("page 0 failed" in f for f in result.failures)
    assert [r["slug"] for r in result.records] == ["lever-acme"]


async def test_crawl_caps_pages_urls_tenants_and_probe_budget():
    fetch = with_collinfo(FakeFetch())
    pattern = "jobs.ashbyhq.com/*"
    api = "https://api.ashbyhq.com/posting-api/job-board/"
    bodies = [lines(*(f"https://jobs.ashbyhq.com/t{page}x{n}" for n in range(10))) for page in range(50)]
    board(fetch, pattern, *bodies)
    for page in range(50):
        for n in range(10):
            fetch.route(f"{api}t{page}x{n}", json.dumps({"jobs": [{"id": 1}]}))

    result = await crawl_discover(fetch, limit=1000, max_pages=3, seed="t")
    assert len([c for c in fetch.calls if "&page=" in c]) == 3
    assert result.candidates == 30

    fetch.calls.clear()
    result = await crawl_discover(fetch, limit=1000, max_pages=50, max_urls=15, seed="t")
    assert result.candidates == 15

    fetch.calls.clear()
    result = await crawl_discover(fetch, limit=1000, max_pages=50, max_tenants=7, seed="t")
    assert result.candidates == 7

    fetch.calls.clear()
    result = await crawl_discover(fetch, limit=2, max_pages=50, seed="t")
    assert len(result.records) == 2
    assert result.probed == 8  # at most 4x the remaining budget
    assert len([c for c in fetch.calls if c.startswith(api)]) == 8


async def test_probe_budget_is_shared_round_robin_across_targets():
    fetch = with_collinfo(FakeFetch())
    board(fetch, "jobs.ashbyhq.com/*", lines(*(f"https://jobs.ashbyhq.com/a{n}" for n in range(20))))
    board(fetch, "jobs.lever.co/*", lines(*(f"https://jobs.lever.co/l{n}" for n in range(20))))
    for n in range(20):
        fetch.route(f"https://api.ashbyhq.com/posting-api/job-board/a{n}", json.dumps({"jobs": [{}]}))
        fetch.route(f"https://api.lever.co/v0/postings/l{n}?mode=json&limit=1", json.dumps([{}]))

    result = await crawl_discover(fetch, limit=4, seed="t", targets=TARGETS)
    assert Counter(r["slug"].split("-")[0] for r in result.records) == {"ashby": 2, "lever": 2}


async def test_each_ats_is_validated_with_its_own_api_shape():
    fetch = with_collinfo(FakeFetch())
    board(fetch, "boards.greenhouse.io/*", lines("https://boards.greenhouse.io/gh1", "https://boards.greenhouse.io/gh0"))
    board(fetch, "*.teamtailor.com", lines("https://tt.teamtailor.com/jobs"))
    board(fetch, "*.jobs.personio.de", lines("https://pe.jobs.personio.de/"))
    board(fetch, "careers.smartrecruiters.com/*", lines("https://careers.smartrecruiters.com/sr", "https://careers.smartrecruiters.com/sr0"))
    board(fetch, "apply.workable.com/*", lines("https://apply.workable.com/wk/j/1", "https://apply.workable.com/wk0"))
    board(fetch, "*.myworkdayjobs.com", lines("https://wd.wd5.myworkdayjobs.com/en-US/Site/job/1"))
    fetch.route("https://boards-api.greenhouse.io/v1/boards/gh1/jobs", json.dumps({"jobs": [{}]}))
    fetch.route("https://boards-api.greenhouse.io/v1/boards/gh0/jobs", json.dumps({"jobs": []}))
    fetch.route("https://tt.teamtailor.com/jobs.rss?per_page=1", "<rss><channel><item><title>x</title></item></channel></rss>")
    fetch.route("https://pe.jobs.personio.de/xml?language=en", "<workzag-jobs><position><id>1</id></position></workzag-jobs>")
    fetch.route("https://api.smartrecruiters.com/v1/companies/sr/postings?limit=1", json.dumps({"totalFound": 7, "content": [{}]}))
    fetch.route("https://api.smartrecruiters.com/v1/companies/sr0/postings?limit=1", json.dumps({"totalFound": 0, "content": []}))
    fetch.route("https://www.workable.com/api/accounts/wk", json.dumps({"jobs": [{}]}))
    fetch.route("https://www.workable.com/api/accounts/wk0", json.dumps({"name": "x"}))
    fetch.route("https://wd.wd5.myworkdayjobs.com/wday/cxs/wd/Site/jobs", json.dumps({"total": 3, "jobPostings": [{}]}))

    result = await crawl_discover(fetch, limit=50, seed="t", targets=TARGETS)
    found = {r["slug"]: r for r in result.records}
    assert set(found) == {"greenhouse-gh1", "teamtailor-tt", "personio-pe", "smartrecruiters-sr", "workable-wk",
                          "workday-wd-site"}
    assert found["greenhouse-gh1"]["careers_url"] == "https://job-boards.greenhouse.io/gh1"
    assert found["smartrecruiters-sr"]["crawl_job_count"] == 7
    assert found["workday-wd-site"]["careers_url"] == "https://wd.wd5.myworkdayjobs.com/Site"
    assert {("greenhouse", "gh0", ""), ("smartrecruiters", "sr0", ""), ("workable", "wk0", "")} <= set(result.dead)


async def test_collinfo_or_index_failures_do_not_abort():
    broken = FakeFetch({"https://index.commoncrawl.org/collinfo.json": error(503)})
    result = await crawl_discover(broken, limit=5, sleep=no_sleep)
    assert result.records == []
    assert result.failures

    fetch = with_collinfo(FakeFetch())
    fetch.route(pages_url("jobs.ashbyhq.com/*"), "not json")  # target one fails, others still run
    board(fetch, "jobs.lever.co/*", lines("https://jobs.lever.co/acme"))
    fetch.route("https://api.lever.co/v0/postings/acme?mode=json&limit=1", json.dumps([{}]))
    result = await crawl_discover(fetch, limit=5, sleep=no_sleep, seed="t", targets=TARGETS)
    assert [r["slug"] for r in result.records] == ["lever-acme"]
    assert any("jobs.ashbyhq.com" in f for f in result.failures)


# --- discovery integration -------------------------------------------------------------------------

def greenhouse_record(slug: str, planned: str) -> dict:
    return {"slug": slug, "name": slug, "careers_url": f"https://job-boards.greenhouse.io/{slug}",
            "directory_url": "https://example.test/dir", "discovery_status": "ats_detected",
            "last_planned_at": planned,
            "source": {"id": f"employer-{slug}", "name": slug, "kind": "greenhouse", "tenant": slug,
                       "url": f"https://job-boards.greenhouse.io/{slug}", "group": "employer"}}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "registry").mkdir()
    (tmp_path / "config" / "sources.yaml").write_text(yaml.safe_dump({"sources": [
        {"id": "remotive", "name": "Remotive", "kind": "remotive", "url": "https://remotive.com", "group": "feed"}]}))
    (tmp_path / "config" / "employers.yaml").write_text(yaml.safe_dump({"sources": [
        {"id": "employer-supabase", "name": "Supabase", "kind": "ashby", "tenant": "supabase",
         "url": "https://jobs.ashbyhq.com/supabase"},
        {"id": "employer-c1", "name": "C1", "kind": "greenhouse", "tenant": "c1", "url": "https://job-boards.greenhouse.io/c1"},
        {"id": "employer-c2", "name": "C2", "kind": "generic", "url": "https://c2.example/careers"}]}))
    old = [greenhouse_record(f"old{n}", f"2026-01-0{n + 1}T00:00:00+00:00") for n in range(8)]
    (tmp_path / "registry" / "discovered.json").write_text(json.dumps({"companies": old}))

    class OfflineFetcher:
        async def request(self, *args, **kwargs):
            raise ConnectionError("offline")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(discovery, "Fetcher", OfflineFetcher)
    return tmp_path


def crawl_stub(monkeypatch, records: list[dict], seen: dict):
    async def fake(fetch, **kwargs):
        seen.update(kwargs)
        return CrawlResult(index=INDEX, records=records, candidates=len(records), probed=len(records))
    monkeypatch.setattr(discovery, "crawl_discover", fake)


def crawl_record(tenant: str, count: int = 5) -> dict:
    return {"slug": f"ashby-{tenant}", "name": tenant.title(), "careers_url": f"https://jobs.ashbyhq.com/{tenant}",
            "directory_url": f"{BASE}?url=jobs.ashbyhq.com/*&output=json", "discovery_status": "crawl_candidate",
            "crawl_job_count": count}


def planned(plan: dict) -> list[dict]:
    return [s for group in plan["shards"].values() for s in group]


async def test_crawl_record_reaches_plan_as_employer_and_is_persisted(workspace, monkeypatch):
    seen: dict = {}
    crawl_stub(monkeypatch, [crawl_record("newco")], seen)
    plan = await discovery.discover("config", "run", crawl_limit=17)
    by_id = {s["id"]: s for s in planned(plan)}
    source = by_id["employer-ashby-newco"]
    assert (source["kind"], source["tenant"], source["group"]) == ("ashby", "newco", "employer")
    assert seen["limit"] == 17
    assert ("ashby", "supabase", "") in seen["exclude"]  # curated tenants are excluded from crawling
    assert ("greenhouse", "old3", "") in seen["exclude"]  # as are tenants already in the registry
    registry = json.loads((workspace / "run" / "registry.json").read_text())
    stored = {r["slug"]: r for r in registry["companies"]}
    assert stored["ashby-newco"]["discovery_status"] == "crawl_candidate"
    assert stored["ashby-newco"]["source"]["tenant"] == "newco"
    assert registry["crawl"]["index"] == INDEX

    # Next run: the crawled record is carried over even though the crawl finds nothing new.
    (workspace / "registry" / "discovered.json").write_text(json.dumps(registry))
    crawl_stub(monkeypatch, [], {})
    again = await discovery.discover("config", "run2")
    assert "employer-ashby-newco" in {s["id"] for s in planned(again)}


async def test_crawl_never_overrides_or_duplicates_curated_sources(workspace, monkeypatch):
    crawl_stub(monkeypatch, [crawl_record("supabase"), crawl_record("fresh")], {})
    plan = await discovery.discover("config", "run")
    sources = planned(plan)
    assert [s["id"] for s in sources if s.get("tenant") == "supabase"] == ["employer-supabase"]
    assert any(s["id"] == "employer-ashby-fresh" for s in sources)
    registry = json.loads((workspace / "run" / "registry.json").read_text())
    assert [r["slug"] for r in registry["companies"] if r["slug"].endswith("supabase")] == ["ashby-supabase"]
    assert plan["sources"] == len(sources)


async def test_employer_rotation_respects_limit_keeps_curated_and_marks_planned(workspace, monkeypatch):
    crawl_stub(monkeypatch, [crawl_record("newco")], {})
    plan = await discovery.discover("config", "run", employer_limit=6)
    employers = [s for s in planned(plan) if s["group"] == "employer"]
    ids = {s["id"] for s in employers}
    assert len(employers) == 6
    assert {"employer-supabase", "employer-c1", "employer-c2"} <= ids
    # Never-planned crawl record first, then the oldest planned directory records.
    assert ids - {"employer-supabase", "employer-c1", "employer-c2"} == {
        "employer-ashby-newco", "employer-old0", "employer-old1"}
    registry = json.loads((workspace / "run" / "registry.json").read_text())
    stamps = {r["slug"]: r.get("last_planned_at") for r in registry["companies"]}
    assert stamps["old0"] > "2026-06-01" and stamps["ashby-newco"] > "2026-06-01"
    assert stamps["old5"] == "2026-01-06T00:00:00+00:00"  # not planned, timestamp untouched

    # Next run rotates to the next-oldest records.
    (workspace / "registry" / "discovered.json").write_text(json.dumps(registry))
    crawl_stub(monkeypatch, [], {})
    again = await discovery.discover("config", "run2", employer_limit=6)
    rotated = {s["id"] for s in planned(again) if s["group"] == "employer"} - {
        "employer-supabase", "employer-c1", "employer-c2"}
    assert rotated == {"employer-old2", "employer-old3", "employer-old4"}


async def test_employer_limit_below_curated_count_still_keeps_every_curated_employer(workspace, monkeypatch):
    crawl_stub(monkeypatch, [], {})
    plan = await discovery.discover("config", "run", employer_limit=1)
    employers = {s["id"] for s in planned(plan) if s["group"] == "employer"}
    assert employers == {"employer-supabase", "employer-c1", "employer-c2"}


async def test_employers_are_spread_over_eight_shards_and_other_shards_are_unchanged(workspace, monkeypatch):
    crawl_stub(monkeypatch, [crawl_record(f"t{n}", n) for n in range(10)], {})
    plan = await discovery.discover("config", "run", employer_limit=600)
    employer_shards = {k: v for k, v in plan["shards"].items() if k.startswith("employer-")}
    assert set(employer_shards) == {f"employer-{n}" for n in range(8)}
    sizes = [len(v) for v in employer_shards.values()]
    assert max(sizes) - min(sizes) <= 1
    assert "feeds" in plan["shards"]
    matrix = json.loads((workspace / "run" / "matrix.json").read_text())
    assert {item["shard"] for item in matrix["include"]} == set(plan["shards"])
