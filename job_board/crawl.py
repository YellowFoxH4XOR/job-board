"""Discover employer ATS tenants from the Common Crawl URL index.

Candidates are extracted from archived board URLs, then validated against each
ATS's public API so only tenants with at least one live posting are returned.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from .models import now_iso

COLLINFO_URL = "https://index.commoncrawl.org/collinfo.json"
RETRY_DELAYS = (3, 7)
RETRY_STATUSES = {500, 502, 503, 504, 522, 524}
INDEX_TIMEOUT = 22
DEAD_STATUSES = {400, 404, 410, 422}
TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
LOCALE = re.compile(r"[a-z]{2}(?:-[A-Za-z]{2})?")
WORKDAY_HOST = re.compile(r"([a-z0-9][a-z0-9-]*)\.(wd\d+)\.myworkdayjobs\.com")
RESERVED_PATHS = {
    "embed", "j", "jobs", "api", "v1", "v0", "static", "assets", "robots.txt", "sitemap.xml", "favicon.ico",
    "login", "sign_in", "signin", "users", "job_app", "applications", "cdn-cgi", "_next", "widget",
}
RESERVED_SUBDOMAINS = {"www", "app", "api", "support", "docs", "help", "blog", "assets", "static", "cdn",
                       "career", "careers", "jobs", "partner", "partners", "marketing", "status", "mail"}
RESERVED_SITES = RESERVED_PATHS | {"wday", "login", "authentication", "d", "wd"}


@dataclass(frozen=True)
class Target:
    kind: str
    pattern: str  # index query `url=` value


TARGETS = (
    Target("greenhouse", "job-boards.greenhouse.io/*"),
    Target("greenhouse", "boards.greenhouse.io/*"),
    Target("ashby", "jobs.ashbyhq.com/*"),
    Target("lever", "jobs.lever.co/*"),
    Target("lever", "jobs.eu.lever.co/*"),
    Target("workable", "apply.workable.com/*"),
    Target("smartrecruiters", "careers.smartrecruiters.com/*"),
    Target("smartrecruiters", "jobs.smartrecruiters.com/*"),
    Target("teamtailor", "*.teamtailor.com"),
    Target("personio", "*.jobs.personio.de"),
    Target("personio", "*.jobs.personio.com"),
    Target("workday", "*.myworkdayjobs.com"),
)


@dataclass(frozen=True)
class Candidate:
    kind: str
    tenant: str
    url: str  # canonical careers URL
    site: str = ""
    pattern: str = ""  # index query that surfaced the tenant

    @property
    def key(self) -> tuple[str, str, str]:
        return self.kind, self.tenant.lower(), self.site.lower()


@dataclass
class CrawlResult:
    index: str = ""
    records: list[dict] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    dead: list[tuple[str, str, str]] = field(default_factory=list)
    candidates: int = 0
    probed: int = 0


def identity(kind: str, tenant: str, site: str = "") -> tuple[str, str, str]:
    return kind, tenant.lower(), site.lower()


def extract_candidate(url: str) -> Candidate | None:
    """Map one archived URL to a canonical tenant, or None for reserved/tenantless paths."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    path = [p for p in parts.path.split("/") if p]
    first = path[0] if path else ""
    if host in {"job-boards.greenhouse.io", "boards.greenhouse.io"}:
        kind, canonical = "greenhouse", "https://job-boards.greenhouse.io/{}"
    elif host == "jobs.ashbyhq.com":
        kind, canonical = "ashby", "https://jobs.ashbyhq.com/{}"
    elif host in {"jobs.lever.co", "jobs.eu.lever.co"}:
        kind, canonical = "lever", f"https://{host}/{{}}"
    elif host == "apply.workable.com":
        kind, canonical = "workable", "https://apply.workable.com/{}"
    elif host in {"careers.smartrecruiters.com", "jobs.smartrecruiters.com"}:
        kind, canonical = "smartrecruiters", "https://jobs.smartrecruiters.com/{}"
    else:
        kind = canonical = ""
    if kind:
        if first.lower() in RESERVED_PATHS or not TENANT.fullmatch(first):
            return None
        return Candidate(kind, first, canonical.format(first))
    labels = host.split(".")
    if host.endswith(".teamtailor.com") and len(labels) == 3:
        tenant = labels[0]
        if tenant in RESERVED_SUBDOMAINS or not TENANT.fullmatch(tenant):
            return None
        return Candidate("teamtailor", tenant, f"https://{host}")
    if len(labels) == 4 and labels[1] == "jobs" and labels[2] == "personio" and labels[3] in {"de", "com"}:
        tenant = labels[0]
        if tenant in RESERVED_SUBDOMAINS or not TENANT.fullmatch(tenant):
            return None
        return Candidate("personio", tenant, f"https://{host}")
    match = WORKDAY_HOST.fullmatch(host)
    if match and path:
        site = path[1] if LOCALE.fullmatch(first) and len(path) > 1 else first
        if (match[1] in RESERVED_SUBDOMAINS or site.lower() in RESERVED_SITES
                or LOCALE.fullmatch(site) or not TENANT.fullmatch(site)):
            return None
        return Candidate("workday", match[1], f"https://{host}/{site}", site)
    return None


def index_url(index: str) -> str:
    return f"https://index.commoncrawl.org/{index}-index"


def query_url(index: str, pattern: str) -> str:
    return f"{index_url(index)}?url={pattern}&output=json"


async def latest_index(fetch, fallback: str = "") -> str:
    for attempt in range(3):
        try:
            data = await asyncio.wait_for(fetch.json(COLLINFO_URL, cache=False), 25)
        except Exception:
            if attempt == 2:
                if fallback:
                    return fallback
                raise
            await asyncio.sleep(2 ** attempt)
            continue
        ids = [item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str)]
        if ids:
            return max(ids)
    raise ValueError("Common Crawl collinfo listed no indexes")


async def _get(fetch, url: str, sleep: Callable[[float], Awaitable], *, timeout: float = INDEX_TIMEOUT) -> httpx.Response:
    """GET with the Common Crawl retry policy: one retry, short backoff. The index 504s a lot."""
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return await asyncio.wait_for(fetch.request(url, cache=False), timeout)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in RETRY_STATUSES or attempt == len(RETRY_DELAYS):
                raise
        except (httpx.TransportError, TimeoutError):
            if attempt == len(RETRY_DELAYS):
                raise
        await sleep(RETRY_DELAYS[attempt])
    raise RuntimeError("unreachable")


def pick_pages(total: int, limit: int, rng: random.Random) -> list[int]:
    if total <= limit:
        return list(range(total))
    return sorted(rng.sample(range(total), limit))


async def scan_target(fetch, index: str, target: Target, *, max_pages: int, max_urls: int, max_tenants: int,
                      exclude: Iterable[tuple[str, str, str]], rng: random.Random,
                      sleep: Callable[[float], Awaitable], deadline: float,
                      failures: list[str]) -> list[Candidate]:
    excluded = set(exclude)
    base = query_url(index, target.pattern)

    def budget() -> float:
        return max(6.0, min(INDEX_TIMEOUT, deadline - time.monotonic()))

    try:
        response = await asyncio.wait_for(
            _get(fetch, f"{base}&showNumPages=true&pageSize=1", sleep, timeout=budget()), budget() + 4)
        body = json.loads(response.text)
        pages = int(body["pages"] if isinstance(body, dict) else body)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            failures.append(f"{target.pattern}: page count failed: HTTP {exc.response.status_code}")
        return []
    except Exception as exc:
        failures.append(f"{target.pattern}: page count failed: {type(exc).__name__}: {str(exc)[:150]}")
        return []
    found: dict[tuple[str, str, str], Candidate] = {}
    parsed = errors = 0
    for page in pick_pages(pages, max_pages, rng):
        if time.monotonic() > deadline or parsed >= max_urls or len(found) >= max_tenants or errors >= 3:
            break
        try:
            response = await asyncio.wait_for(
                _get(fetch, f"{base}&pageSize=1&page={page}&fl=url,timestamp", sleep, timeout=budget()),
                budget() + 4)
        except Exception as exc:
            errors += 1
            failures.append(f"{target.pattern}: page {page} failed: {type(exc).__name__}: {str(exc)[:150]}")
            continue
        errors = 0
        for line in response.text.splitlines():
            if parsed >= max_urls or len(found) >= max_tenants:
                break
            try:
                record = json.loads(line)
                url = record["url"]
            except (ValueError, KeyError, TypeError):
                continue
            if not isinstance(url, str):
                continue
            parsed += 1
            candidate = extract_candidate(url)
            if candidate and candidate.key not in excluded and candidate.key not in found:
                found[candidate.key] = replace(candidate, pattern=target.pattern)
    return list(found.values())


def probe_request(candidate: Candidate) -> tuple[str, str, dict | None]:
    """Return (method, url, body) of the public API call that lists postings."""
    parts = urlsplit(candidate.url)
    tenant = candidate.tenant
    if candidate.kind == "greenhouse":
        return "GET", f"https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs", None
    if candidate.kind == "lever":
        host = "api.eu.lever.co" if parts.hostname == "jobs.eu.lever.co" else "api.lever.co"
        return "GET", f"https://{host}/v0/postings/{tenant}?mode=json&limit=1", None
    if candidate.kind == "ashby":
        return "GET", f"https://api.ashbyhq.com/posting-api/job-board/{tenant}", None
    if candidate.kind == "smartrecruiters":
        return "GET", f"https://api.smartrecruiters.com/v1/companies/{tenant}/postings?limit=1", None
    if candidate.kind == "workable":
        return "GET", f"https://www.workable.com/api/accounts/{tenant}", None
    if candidate.kind == "teamtailor":
        return "GET", f"{candidate.url}/jobs.rss?per_page=1", None
    if candidate.kind == "personio":
        return "GET", f"{candidate.url}/xml?language=en", None
    if candidate.kind == "workday":
        return ("POST", f"https://{parts.netloc}/wday/cxs/{tenant}/{candidate.site}/jobs",
                {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    raise ValueError(f"Unsupported ATS kind: {candidate.kind}")


def count_postings(kind: str, response: httpx.Response) -> int:
    """Number of postings in a 200 response; 0 when the body is not a posting listing."""
    if response.status_code != 200:
        return 0
    if kind == "teamtailor":
        return len(re.findall(r"<item[\s>]", response.text))
    if kind == "personio":
        return len(re.findall(r"<position[\s>]", response.text))
    try:
        data = response.json()
    except ValueError:
        return 0
    if kind == "lever":
        return len(data) if isinstance(data, list) else 0
    if not isinstance(data, dict):
        return 0
    if kind in {"greenhouse", "ashby", "workable"}:
        jobs = data.get("jobs")
        return len(jobs) if isinstance(jobs, list) else 0
    if kind == "smartrecruiters":
        total = data.get("totalFound")
        content = data.get("content")
        if isinstance(total, int) and total > 0:
            return total
        return len(content) if isinstance(content, list) else 0
    if kind == "workday":
        total = data.get("total")
        postings = data.get("jobPostings")
        if isinstance(total, int) and total > 0:
            return total
        return len(postings) if isinstance(postings, list) else 0
    return 0


async def probe(fetch, candidate: Candidate, gate: asyncio.Semaphore, timeout: float = 20) -> tuple[int | None, str]:
    """(job_count, "") when live, (0, "") when dead, (None, reason) when the probe itself failed."""
    method, url, body = probe_request(candidate)
    async with gate:
        try:
            response = await asyncio.wait_for(fetch.request(url, method=method, data=body, cache=False), timeout)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in DEAD_STATUSES:
                return 0, ""
            return None, f"HTTP {exc.response.status_code}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {str(exc)[:120]}"
    return count_postings(candidate.kind, response), ""


def prettify(tenant: str) -> str:
    return " ".join(re.sub(r"[-_]+", " ", tenant).split()).title()


def make_record(candidate: Candidate, index: str, job_count: int) -> dict:
    slug = f"{candidate.kind}-{candidate.tenant.lower()}"
    if candidate.site:
        slug += f"-{candidate.site.lower()}"
    return {"slug": slug, "name": prettify(candidate.tenant), "careers_url": candidate.url,
            "directory_url": query_url(index, candidate.pattern), "discovery_status": "crawl_candidate",
            "crawl_job_count": job_count, "crawl_index": index, "last_checked_at": now_iso()}


async def crawl_discover(fetch, *, limit: int = 300, exclude: Iterable[tuple[str, str, str]] = (),
                         max_pages: int = 8, max_urls: int = 50_000, max_tenants: int = 1500,
                         seed: str | None = None, time_budget: float = 600, fallback_index: str = "",
                         sleep: Callable[[float], Awaitable] = asyncio.sleep,
                         probe_timeout: float = 20, targets: Iterable[Target] | None = None) -> CrawlResult:
    """Return up to `limit` live, not-yet-known tenant records.

    `exclude` holds (kind, lowercase tenant, lowercase site) identities that are already
    curated, planned or recently found dead. Failures are recorded and never abort discovery.
    """
    result = CrawlResult()
    if limit <= 0:
        return result
    start = time.monotonic()
    deadline = start + time_budget
    scan_deadline = start + time_budget * 0.5
    rng = random.Random(seed if seed is not None else datetime.now(UTC).date().isoformat())
    excluded = set(exclude)
    try:
        result.index = await latest_index(fetch, fallback_index)
    except Exception as exc:
        result.failures.append(f"collinfo failed: {type(exc).__name__}: {str(exc)[:150]}")
        return result

    pools: dict[str, list[Candidate]] = {}
    seen: set[tuple[str, str, str]] = set()
    # Greenhouse and Ashby answer the index most reliably: always scan both, then rotate two others.
    chosen = list(targets) if targets else [*TARGETS[:3], *rng.sample(TARGETS[3:], k=min(len(TARGETS[3:]), 2))]
    for target in chosen:
        if time.monotonic() > scan_deadline:
            result.failures.append("scan budget reached before all sampled hosts")
            break
        try:
            found = await asyncio.wait_for(
                scan_target(fetch, result.index, target, max_pages=max_pages, max_urls=max_urls,
                            max_tenants=max_tenants, exclude=excluded, rng=rng, sleep=sleep,
                            deadline=scan_deadline, failures=result.failures),
                max(1.0, scan_deadline - time.monotonic()) + 5)
        except TimeoutError:
            result.failures.append(f"{target.pattern}: scan budget reached")
            continue
        for candidate in found:
            if candidate.key not in seen:
                seen.add(candidate.key)
                pools.setdefault(candidate.kind, []).append(candidate)
    for pool in pools.values():
        rng.shuffle(pool)
    queues = {kind: deque(pool) for kind, pool in pools.items()}
    result.candidates = len(seen)

    gate = asyncio.Semaphore(8)
    while queues and len(result.records) < limit and time.monotonic() < deadline:
        remaining = limit - len(result.records)
        batch: list[Candidate] = []
        # Round-robin so no single ATS consumes the probe budget.
        while len(batch) < min(60, 4 * remaining) and queues:
            for kind in list(queues):
                batch.append(queues[kind].popleft())
                if not queues[kind]:
                    del queues[kind]
                if len(batch) >= min(60, 4 * remaining):
                    break
        budget = max(1.0, min(60.0, deadline - time.monotonic()))
        try:
            outcomes = await asyncio.wait_for(
                asyncio.gather(*(probe(fetch, c, gate, probe_timeout) for c in batch)), budget)
        except TimeoutError:
            result.failures.append("probe budget reached before all candidates")
            break
        result.probed += len(batch)
        for candidate, (count, error) in zip(batch, outcomes, strict=True):
            if count is None:
                result.failures.append(f"{candidate.kind}/{candidate.tenant}: probe failed: {error}")
            elif count > 0:
                if len(result.records) < limit:
                    result.records.append(make_record(candidate, result.index, count))
            else:
                result.dead.append(candidate.key)
    return result
