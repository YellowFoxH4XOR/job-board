from urllib.parse import parse_qs, urlsplit

import pytest

from job_board.api_feeds import collect_adzuna, collect_jooble
from job_board.http import BlockedError
from job_board.models import Source, SourceResult


class Reply:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


class StubFetcher:
    """Answers by (query, page); an Exception value is raised for that request."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def json(self, url, **kwargs):
        query = parse_qs(urlsplit(url).query)
        page = int(urlsplit(url).path.rsplit("/", 1)[1])
        self.calls.append((url, query, page))
        return self.answer(query["what"][0], page)

    async def request(self, url, *, method="GET", data=None, **kwargs):
        assert method == "POST"
        self.calls.append((url, data, data["page"]))
        return Reply(self.answer(data["keywords"], data["page"]))

    def answer(self, query, page):
        reply = self.pages.get((query, page), {})
        if isinstance(reply, Exception):
            raise reply
        return reply


def source(kind, **options):
    return Source(id=kind, name=kind.title(), kind=kind, group="feed", url=f"https://{kind}.example",
                  max_pages=3, options=options)


def adzuna_item(n, **extra):
    return {"id": str(n), "title": f"Engineer {n}", "company": {"display_name": "Acme"},
            "location": {"display_name": "Bengaluru, Karnataka"},
            "redirect_url": f"https://www.adzuna.in/land/ad/{n}?se=x", "description": "Build <b>APIs</b>",
            "created": "2026-12-01T10:00:00Z", "salary_min": 1000000, "salary_max": 2000000,
            "category": {"label": "IT Jobs"}, **extra}


def jooble_item(n, **extra):
    return {"id": n, "title": f"Engineer {n}", "company": "Acme", "location": "Pune",
            "link": f"https://jooble.org/desc/{n}", "snippet": "Build &amp; ship", "updated": "2026-12-02T00:00:00",
            "salary": "10 LPA", "type": "Full-time", **extra}


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("ADZUNA_APP_ID", "id1")
    monkeypatch.setenv("ADZUNA_APP_KEY", "key1")
    monkeypatch.setenv("JOOBLE_KEY", "jk/1")


async def test_adzuna_url_shape_mapping_and_short_page_stop(creds):
    page1 = {"results": [adzuna_item(n) for n in range(50)]}
    page2 = {"results": [adzuna_item(100)]}
    fetch = StubFetcher({("python", 1): page1, ("python", 2): page2})
    src = source("adzuna", queries=["python"])
    result = SourceResult(source=src)
    await collect_adzuna(src, fetch, result)
    assert [c[2] for c in fetch.calls] == [1, 2]
    url, query, _ = fetch.calls[0]
    assert url.startswith("https://api.adzuna.com/v1/api/jobs/in/search/1?")
    assert query == {"app_id": ["id1"], "app_key": ["key1"], "what": ["python"], "where": ["India"],
                     "results_per_page": ["50"], "max_days_old": ["30"]}
    assert len(result.jobs) == 51
    job = result.jobs[0]
    assert (job.title, job.company, job.location) == ("Engineer 0", "Acme", "Bengaluru, Karnataka")
    assert job.url == job.application_url == "https://www.adzuna.in/land/ad/0?se=x"
    assert job.description == "Build APIs"
    assert job.posted_at == "2026-12-01T10:00:00Z"
    assert job.salary == {"min": 1000000, "max": 2000000, "currency": "INR", "period": "year"}
    assert job.skills == ["IT Jobs"]
    assert job.countries == ["India"]
    assert "third-party" in result.coverage_scope
    assert result.pages_fetched == 2
    assert result.complete and result.status == "success"


async def test_adzuna_dedupes_across_queries_and_flags_page_budget(creds):
    full = {"results": [adzuna_item(n) for n in range(50)]}
    fetch = StubFetcher({("a", 1): full, ("a", 2): full, ("a", 3): full,
                         ("b", 1): {"results": [adzuna_item(0), adzuna_item(999)]}})
    src = source("adzuna", queries=["a", "b"])
    result = SourceResult(source=src)
    await collect_adzuna(src, fetch, result)
    assert [(c[1]["what"][0], c[2]) for c in fetch.calls] == [("a", 1), ("a", 2), ("a", 3), ("b", 1)]
    assert len(result.jobs) == 51  # a's 50 distinct ids + 999; id 0 repeats
    assert result.status == "partial" and not result.complete
    assert any("page budget" in w and "'a'" in w for w in result.warnings)
    assert not any("'b'" in w for w in result.warnings)


async def test_adzuna_page_error_keeps_other_queries(creds):
    fetch = StubFetcher({("a", 1): RuntimeError("boom"), ("b", 1): {"results": [adzuna_item(1)]}})
    src = source("adzuna", queries=["a", "b"])
    result = SourceResult(source=src)
    await collect_adzuna(src, fetch, result)
    assert len(result.jobs) == 1
    assert result.status == "partial"
    assert "boom" in result.errors[0]


async def test_adzuna_every_page_failing_is_failed_not_partial(creds):
    fetch = StubFetcher({("a", 1): BlockedError("HTTP 401 from api.adzuna.com")})
    src = source("adzuna", queries=["a"])
    result = SourceResult(source=src)
    await collect_adzuna(src, fetch, result)
    assert result.status == "failed" and result.errors and not result.jobs


async def test_adzuna_uses_default_queries(creds):
    fetch = StubFetcher({})
    src = source("adzuna")
    await collect_adzuna(src, fetch, SourceResult(source=src))
    assert len({c[1]["what"][0] for c in fetch.calls}) == 8


async def test_jooble_payload_mapping_and_total_count_stop(creds):
    fetch = StubFetcher({
        ("python", 1): {"totalCount": 3, "jobs": [jooble_item(1), jooble_item(2)]},
        ("python", 2): {"totalCount": 3, "jobs": [jooble_item(3)]},
    })
    src = source("jooble", queries=["python"])
    result = SourceResult(source=src)
    await collect_jooble(src, fetch, result)
    assert [(c[0], c[1]) for c in fetch.calls] == [
        ("https://jooble.org/api/jk%2F1", {"keywords": "python", "location": "India", "page": 1}),
        ("https://jooble.org/api/jk%2F1", {"keywords": "python", "location": "India", "page": 2}),
    ]
    assert len(result.jobs) == 3
    job = result.jobs[0]
    assert (job.title, job.company, job.location) == ("Engineer 1", "Acme", "Pune")
    assert job.url == "https://jooble.org/desc/1"
    assert job.description == "Build & ship"
    assert job.posted_at == "2026-12-02T00:00:00"
    assert job.salary == {"text": "10 LPA"}
    assert job.employment_type == "Full-time"
    assert "third-party" in result.coverage_scope
    assert result.complete and result.status == "success"


async def test_jooble_stops_on_empty_page_and_dedupes_across_queries(creds):
    fetch = StubFetcher({
        ("a", 1): {"totalCount": 99, "jobs": [jooble_item(1)]},
        ("a", 2): {"totalCount": 99, "jobs": []},
        ("b", 1): {"totalCount": 2, "jobs": [jooble_item(1), jooble_item(2)]},
    })
    src = source("jooble", queries=["a", "b"])
    result = SourceResult(source=src)
    await collect_jooble(src, fetch, result)
    assert [(c[1]["keywords"], c[2]) for c in fetch.calls] == [("a", 1), ("a", 2), ("b", 1)]
    assert [j.sources[0].source_job_id for j in result.jobs] == ["1", "2"]
    assert result.status == "success"


async def test_jooble_page_budget_and_page_error(creds):
    page = {"totalCount": 1000, "jobs": [jooble_item(1)]}
    fetch = StubFetcher({("a", 1): {**page}, ("a", 2): {"totalCount": 1000, "jobs": [jooble_item(2)]},
                         ("a", 3): {"totalCount": 1000, "jobs": [jooble_item(3)]},
                         ("b", 1): RuntimeError("down")})
    src = source("jooble", queries=["a", "b"])
    result = SourceResult(source=src)
    await collect_jooble(src, fetch, result)
    assert len(result.jobs) == 3
    assert result.status == "partial"
    assert any("page budget" in w for w in result.warnings)
    assert any("down" in e for e in result.errors)


@pytest.mark.parametrize("collect, kind, env", [
    (collect_adzuna, "adzuna", ["ADZUNA_APP_ID", "ADZUNA_APP_KEY"]),
    (collect_jooble, "jooble", ["JOOBLE_KEY"]),
])
async def test_missing_credentials_block_without_requests(monkeypatch, collect, kind, env):
    for name in ("ADZUNA_APP_ID", "ADZUNA_APP_KEY", "JOOBLE_KEY"):
        monkeypatch.delenv(name, raising=False)
    fetch = StubFetcher({})
    src = source(kind, queries=["python"])
    result = SourceResult(source=src)
    with pytest.raises(BlockedError, match="credentials not configured"):
        await collect(src, fetch, result)
    assert fetch.calls == []
    assert result.status == "blocked" and not result.complete
    assert any("credentials not configured" in w for w in result.warnings)


async def test_adzuna_partial_credentials_still_blocked(monkeypatch):
    monkeypatch.setenv("ADZUNA_APP_ID", "id1")
    monkeypatch.delenv("ADZUNA_APP_KEY", raising=False)
    src = source("adzuna")
    result = SourceResult(source=src)
    with pytest.raises(BlockedError, match="ADZUNA_APP_KEY"):
        await collect_adzuna(src, StubFetcher({}), result)
