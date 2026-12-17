from __future__ import annotations

import os
from urllib.parse import quote, urlencode

from .filtering import workplace
from .http import BlockedError, Fetcher
from .models import Source, SourceResult, make_job, plain

ADZUNA_URL = "https://api.adzuna.com/v1/api/jobs/in/search/{page}"
ADZUNA_PAGE_SIZE = 50
JOOBLE_URL = "https://jooble.org/api/{key}"
DEFAULT_QUERIES = [
    "software engineer", "backend developer", "frontend developer", "data engineer",
    "data scientist", "machine learning engineer", "devops engineer", "qa engineer",
]


def queries(source: Source) -> list[str]:
    return list(source.options.get("queries") or DEFAULT_QUERIES)


def require_credentials(result: SourceResult, *names: str) -> list[str]:
    values = [os.getenv(name, "").strip() for name in names]
    if not all(values):
        missing = ", ".join(n for n, v in zip(names, values, strict=True) if not v)
        result.status = "blocked"
        result.complete = False
        result.warn(f"credentials not configured ({missing})")
        raise BlockedError(f"credentials not configured ({missing})")
    return values


def page_failed(result: SourceResult, query: str, page: int, exc: Exception) -> None:
    result.errors.append(f"{query!r} page {page}: {type(exc).__name__}: {str(exc)[:300]}")
    result.partial(f"Query {query!r} stopped at page {page} after a request error")


def settle(result: SourceResult) -> None:
    """A source whose every request failed produced nothing, so it is not a partial success."""
    if result.errors and not result.jobs:
        result.status = "failed"


async def collect_adzuna(source: Source, fetch: Fetcher, result: SourceResult) -> None:
    result.coverage_scope = ("Adzuna India search API (third-party index of listings published elsewhere); "
                             "last 30 days, capped pages per query; links are Adzuna redirects")
    app_id, app_key = require_credentials(result, "ADZUNA_APP_ID", "ADZUNA_APP_KEY")
    seen: set[str] = set()
    for query in queries(source):
        for page in range(1, source.max_pages + 1):
            params = {"app_id": app_id, "app_key": app_key, "what": query, "where": "India",
                      "results_per_page": ADZUNA_PAGE_SIZE, "max_days_old": 30}
            try:
                data = await fetch.json(f"{ADZUNA_URL.format(page=page)}?{urlencode(params)}", cache=False)
            except Exception as exc:
                page_failed(result, query, page, exc)
                break
            result.pages_fetched += 1
            items = data.get("results") or []
            for item in items:
                key = str(item.get("id") or item.get("redirect_url") or "")
                url = item.get("redirect_url")
                if not key or not url or key in seen or not item.get("title"):
                    continue
                seen.add(key)
                location = plain((item.get("location") or {}).get("display_name"))
                description = plain(item.get("description"))
                salary = None
                if item.get("salary_min") or item.get("salary_max"):
                    salary = {"min": item.get("salary_min"), "max": item.get("salary_max"),
                              "currency": "INR", "period": "year"}
                employment = plain([item.get("contract_time"), item.get("contract_type")]) or None
                result.jobs.append(make_job(
                    source, key, item["title"], (item.get("company") or {}).get("display_name"), url,
                    location=location, countries=["India"], workplace_type=workplace(None, location, description),
                    description=description, posted_at=item.get("created"), salary=salary,
                    employment_type=employment, application_url=url,
                    skills=[label] if (label := plain((item.get("category") or {}).get("label"))) else []))
            if len(items) < ADZUNA_PAGE_SIZE:
                break
        else:
            result.partial(f"Adzuna page budget reached for query {query!r}")
    settle(result)


async def collect_jooble(source: Source, fetch: Fetcher, result: SourceResult) -> None:
    result.coverage_scope = ("Jooble India search API (third-party index of listings published elsewhere); "
                             "capped pages per query; links are Jooble redirects")
    (key,) = require_credentials(result, "JOOBLE_KEY")
    url = JOOBLE_URL.format(key=quote(key, safe=""))
    seen: set[str] = set()
    for query in queries(source):
        fetched = 0
        for page in range(1, source.max_pages + 1):
            try:
                response = await fetch.request(url, method="POST", cache=False,
                                               data={"keywords": query, "location": "India", "page": page})
                data = response.json()
            except Exception as exc:
                page_failed(result, query, page, exc)
                break
            result.pages_fetched += 1
            items = data.get("jobs") or []
            if not items:
                break
            fetched += len(items)
            for item in items:
                link = item.get("link")
                job_id = str(item.get("id") or link or "")
                if not job_id or not link or job_id in seen or not item.get("title"):
                    continue
                seen.add(job_id)
                location = plain(item.get("location"))
                description = plain(item.get("snippet"))
                result.jobs.append(make_job(
                    source, job_id, item["title"], item.get("company"), link,
                    location=location, countries=["India"], workplace_type=workplace(None, location, description),
                    description=description, posted_at=item.get("updated"),
                    salary={"text": plain(item["salary"])} if plain(item.get("salary")) else None,
                    employment_type=plain(item.get("type")) or None, application_url=link))
            if fetched >= (data.get("totalCount") or 0):
                break
        else:
            result.partial(f"Jooble page budget reached for query {query!r}")
    settle(result)
