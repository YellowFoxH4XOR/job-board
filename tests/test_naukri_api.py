from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from job_board.http import BlockedError
from job_board.models import Source, SourceResult
from job_board.naukri_api import collect_naukri_api, search_url


class StubClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def get(self, url, headers=None):
        self.calls.append((url, headers))
        reply = self.replies.pop(0)
        if isinstance(reply, int):
            return httpx.Response(reply, request=httpx.Request("GET", url))
        return httpx.Response(200, json=reply, request=httpx.Request("GET", url))


class StubFetch:
    def __init__(self, replies):
        self.client = StubClient(replies)

    async def request(self, url, *, headers=None, **_):
        return await self.client.get(url, headers=headers)


def job(i, **extra):
    return {
        "jobId": str(i), "title": "Python Developer", "companyName": "Acme",
        "jobDescription": "<p>Build <b>APIs</b></p>", "jdURL": f"/job-listings-python-{i}",
        "tagsAndSkills": "Python, Django,python, AWS", "createdDate": 1767225600000,
        "placeholders": [{"type": "experience", "label": "2-5 Yrs"},
                         {"type": "salary", "label": "6-12 Lacs PA"},
                         {"type": "location", "label": "Bengaluru, Hyderabad"}],
        "footerPlaceholderLabel": "2 days ago", **extra,
    }


def source(**options):
    options = {"queries": ["python developer"], "pace_seconds": 0, **options}
    return Source(id="naukri", name="Naukri", kind="naukri_api", tenant="naukri",
                  group="portal", url="https://www.naukri.com/", options=options)


def test_search_url_carries_query_slug_and_page():
    parts = urlsplit(search_url("Data Engineer", 3))
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://www.naukri.com/jobapi/v3/search"
    query = parse_qs(parts.query, keep_blank_values=True)
    assert query["keyword"] == query["k"] == ["Data Engineer"]
    assert query["seoKey"] == ["data-engineer-jobs"]
    assert query["pageNo"] == ["3"] and query["noOfResults"] == ["20"]
    assert query["urlType"] == ["search_by_keyword"] and query["latLong"] == [""]
    assert query["src"] == ["jobsearchDesk"] and query["searchType"] == ["adv"]


async def test_maps_placeholders_skills_and_dedupes_by_job_id():
    fetch = StubFetch([{"noOfResults": 3, "jobDetails": [job(1), job(2), job(1)]}])
    s = source()
    result = SourceResult(source=s)
    await collect_naukri_api(s, fetch, result)
    assert [j.sources[0].source_job_id for j in result.jobs] == ["1", "2"]
    first = result.jobs[0]
    assert first.location == "Bengaluru, Hyderabad"
    assert first.experience == "2-5 Yrs"
    assert first.salary == {"text": "6-12 Lacs PA", "min": 600000, "max": 1200000,
                            "currency": "INR", "period": "year"}
    assert first.skills == ["Python", "Django", "AWS"]
    assert first.url == "https://www.naukri.com/job-listings-python-1"
    assert first.description == "Build APIs"
    assert first.company == "Acme" and first.posted_at.startswith("2026-01-01")
    url, headers = fetch.client.calls[0]
    assert headers["appid"] == "109" and headers["systemid"] == "Naukri"
    assert headers["accept"] == "application/json" and "Mozilla" in headers["user-agent"]


async def test_stops_at_no_of_results_and_builds_one_url_per_query_page():
    page_one = {"data": {"noOfResults": 25, "jobDetails": [job(i) for i in range(20)]}}
    page_two = {"data": {"noOfResults": 25, "jobDetails": [job(i) for i in range(20, 25)]}}
    other = {"noOfResults": 1, "jobDetails": [job(99)]}
    fetch = StubFetch([page_one, page_two, other])
    s = source(queries=["python developer", "go"])
    result = SourceResult(source=s)
    await collect_naukri_api(s, fetch, result)
    keys = [(parse_qs(urlsplit(u).query)["k"][0], parse_qs(urlsplit(u).query)["pageNo"][0])
            for u, _ in fetch.client.calls]
    assert keys == [("python developer", "1"), ("python developer", "2"), ("go", "1")]
    assert len(result.jobs) == 26
    assert result.pages_fetched == 3


async def test_salary_not_disclosed_and_missing_fields():
    item = job(7, placeholders=[{"type": "salary", "label": "Not disclosed"}], tagsAndSkills="")
    fetch = StubFetch([{"noOfResults": 1, "jobDetails": [item, {"jobId": "8", "title": ""}]}])
    s = source()
    result = SourceResult(source=s)
    await collect_naukri_api(s, fetch, result)
    assert len(result.jobs) == 1
    assert result.jobs[0].salary is None and result.jobs[0].skills == []
    assert result.jobs[0].location == "" and result.jobs[0].experience is None


async def test_recaptcha_block_surfaces_as_blocked_error():
    s = source()
    result = SourceResult(source=s)
    with pytest.raises(BlockedError):
        await collect_naukri_api(s, StubFetch([406]), result)
