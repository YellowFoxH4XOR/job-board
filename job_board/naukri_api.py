"""Direct Naukri search adapter (``kind: naukri_api``).

Pages Naukri's own JSON search endpoint per configured query so a throttled portal cannot
swallow the whole JobSpy run; the ``jobspy`` Naukri source is unaffected.
"""
from __future__ import annotations

import asyncio
import base64
import functools
import math
import re
import secrets
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urljoin

import httpx

from .filtering import workplace
from .http import BlockedError
from .models import Source, SourceResult, make_job, plain

ENDPOINT = "https://www.naukri.com/jobapi/v3/search"
PAGE_SIZE = 20
HEADERS = {
    "appid": "109",
    "systemid": "Naukri",
    "accept": "application/json",
    "content-type": "application/json",
    "user-agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
}
_SALARY = re.compile(r"([\d.]+)\s*-\s*([\d.]+)\s*(lacs?|lakhs?|cr|crores?)", re.I)
NKPARAM_PUBLIC_KEY = (
    "MFwwDQYJKoZIhvcNAQEBBQADSwAwSAJBALrlQ+RjR0RjJwBF1xuisHmdFv334MImK6LgzJhmLhN7"
    "B5yuEyaKoasgXQk3+OQglsOaBxEJ0j5PcTL3nbOvt80CAwEAAQ=="
)


def _read_der(data: bytes, i: int) -> tuple[bytes, int]:
    length = data[i + 1]
    i += 2
    if length & 0x80:
        size = length & 0x7F
        length = int.from_bytes(data[i:i + size], "big")
        i += size
    return data[i:i + length], i + length


@functools.cache
def _public_key() -> tuple[int, int]:
    key, _ = _read_der(base64.b64decode(NKPARAM_PUBLIC_KEY), 0)
    _, i = _read_der(key, 0)
    bit_string, _ = _read_der(key, i)
    rsa_key, _ = _read_der(bit_string[1:], 0)
    modulus, i = _read_der(rsa_key, 0)
    exponent, _ = _read_der(rsa_key, i)
    return int.from_bytes(modulus, "big"), int.from_bytes(exponent, "big")


def generate_nkparam(page: str) -> str:
    """Naukri's timestamped request token; without it the API answers 406 recaptcha."""
    modulus, exponent = _public_key()
    size = (modulus.bit_length() + 7) // 8
    message = f"v0|{int(time.time() * 1000)}|121_{page}".encode()
    padding = bytes(secrets.randbelow(255) + 1 for _ in range(size - 3 - len(message)))
    block = b"\x00\x02" + padding + b"\x00" + message
    cipher = pow(int.from_bytes(block, "big"), exponent, modulus)
    return base64.b64encode(cipher.to_bytes(size, "big")).decode()


def slug(query: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")


def search_url(query: str, page: int) -> str:
    params = {"noOfResults": PAGE_SIZE, "urlType": "search_by_keyword", "searchType": "adv",
              "keyword": query, "pageNo": page, "k": query, "seoKey": f"{slug(query)}-jobs",
              "src": "jobsearchDesk", "latLong": ""}
    return f"{ENDPOINT}?{urlencode(params)}"


def parse_salary(text: str) -> dict[str, Any] | None:
    text = plain(text)
    if not text or "not disclosed" in text.lower():
        return None
    salary: dict[str, Any] = {"text": text}
    match = _SALARY.search(text)
    if match:
        unit = 10_000_000 if match.group(3).lower().startswith("cr") else 100_000
        salary.update(min=round(float(match.group(1)) * unit), max=round(float(match.group(2)) * unit),
                      currency="INR", period="year")
    return salary


def placeholders(item: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for holder in item.get("placeholders") or []:
        if isinstance(holder, dict):
            label = plain(holder.get("label"))
            kind = plain(holder.get("type") or holder.get("key"))
            if not kind and label.lower() in {"location", "experience", "salary"}:
                kind, label = label, plain(holder.get("value"))
            if label and kind:
                out.setdefault(kind.lower(), label)
    return out


def split_skills(value: Any) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    skills: list[str] = []
    for raw in value if isinstance(value, list) else []:
        skill = plain(raw.get("label") if isinstance(raw, dict) else raw)
        if skill and skill.lower() not in {s.lower() for s in skills}:
            skills.append(skill)
    return skills


def posted(value: Any) -> str | None:
    if isinstance(value, int | float) and value > 0:
        return datetime.fromtimestamp(value / 1000, UTC).isoformat()
    return plain(value) or None


def parse_page(data: dict[str, Any]) -> tuple[int | None, list[dict[str, Any]]]:
    details = data.get("jobDetails")
    if details is None and isinstance(data.get("data"), dict):
        data = data["data"]
        details = data.get("jobDetails")
    total = data.get("noOfResults")
    return (total if isinstance(total, int) else None,
            [d for d in details or [] if isinstance(d, dict)])


async def fetch_page(fetch: Any, url: str) -> dict[str, Any]:
    try:
        response = await fetch.request(url, headers=HEADERS | {"nkparam": generate_nkparam("srp")})
    except httpx.HTTPError as exc:
        raise BlockedError(f"Naukri search failed: {exc}") from exc
    if response.status_code in {401, 403, 406, 429}:
        raise BlockedError(f"HTTP {response.status_code} from www.naukri.com")
    return response.json()


def to_job(source: Source, item: dict[str, Any]):
    held = placeholders(item)
    title = plain(item.get("title"))
    link = item.get("jdURL") or item.get("jobUrl")
    if not title or not link:
        return None
    url = urljoin("https://www.naukri.com/", link)
    location = held.get("location", "")
    description = plain(item.get("jobDescription"))
    return make_job(
        source, item.get("jobId") or url, title, item.get("companyName"), url,
        location=location, description=description,
        workplace_type=workplace(None, location, f"{title} {description}"),
        skills=split_skills(item.get("tagsAndSkills")),
        salary=parse_salary(held.get("salary", "")),
        experience=held.get("experience") or None,
        posted_at=posted(item.get("createdDate")), application_url=url)


async def collect_naukri_api(source: Source, fetch: Any, result: SourceResult) -> None:
    limit = source.options.get("results_per_query", 1000)
    pace = source.options.get("pace_seconds", 1.0)
    queries = source.options.get("queries", ["software engineer"])
    result.partial("Keyword-query coverage; Naukri caps search results and this is not a full-site census")
    result.coverage_scope = "Configured Naukri keyword searches via its public search API"
    seen: set[str] = set()
    pages_per_query = min(source.max_pages, math.ceil(limit / PAGE_SIZE))
    for query in queries:
        for page in range(1, pages_per_query + 1):
            if page > 1 and pace:
                await asyncio.sleep(pace)
            total, items = parse_page(await fetch_page(fetch, search_url(query, page)))
            result.pages_fetched += 1
            new = 0
            for item in items:
                key = str(item.get("jobId") or item.get("jdURL") or item.get("jobUrl") or "")
                if not key or key in seen:
                    continue
                seen.add(key)
                job = to_job(source, item)
                if job:
                    new += 1
                    result.jobs.append(job)
            if not items or page * PAGE_SIZE >= (total if total is not None else math.inf):
                break
            if not new:
                result.warn(f"{query}: pagination repeated existing IDs; stopping this query")
                break
        else:
            result.warn(f"{query}: configured result limit reached ({limit})")
