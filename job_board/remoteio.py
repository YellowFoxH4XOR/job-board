"""Read Remote.io's active sitemap and public job-page metadata, not its client API."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import httpx
from bs4 import BeautifulSoup

from .filtering import INDIA, TECH, WORLDWIDE, workplace
from .http import Fetcher
from .models import Job, Source, SourceResult, make_job, plain
from .web import from_jobposting, jobposting_nodes

_JOB = re.compile(r"https://remote\.io/remote-jobs/[\w-]+/([\w-]+)-(\d+)/?")
_HEADING = re.compile(r"(.+) at (.+?) \(Remote(?: in)? (.+?)\) \| Remote\.io", re.I)


def _candidates(xml: str, limit: int) -> list[str]:
    root = ET.fromstring(xml)
    if root.tag.split('}')[-1] != 'urlset':
        raise ValueError('Expected an active job sitemap')
    preferred, others = [], []
    for loc in root.iterfind('{*}url/{*}loc'):
        url = (loc.text or '').strip()
        match = _JOB.fullmatch(url)
        if not match:
            continue
        title = match[1].partition('-at-')[0].replace('-', ' ')
        if INDIA.search(title) or WORLDWIDE.search(title):
            preferred.append(url)
        elif len(others) < limit and TECH.search(title):
            others.append(url)
    return list(dict.fromkeys(preferred + others))[:limit]


def _vacancies(source: Source, url: str, html: str) -> list[Job]:
    match = _JOB.fullmatch(url)
    if not match:
        return []
    soup = BeautifulSoup(html, 'html.parser')
    og = soup.select_one('meta[property="og:title"]')
    heading = plain(og.get('content') if og else soup.title.get_text() if soup.title else '')
    if 'position closed' in heading.lower():
        return []
    for node in jobposting_nodes(soup, url):
        job = from_jobposting(node, source, url)
        if job and job.location:
            return [job]
    # The public HTML can be an empty app shell with a complete Open Graph title.
    fields = _HEADING.fullmatch(heading)
    if not fields:
        return []
    title, company, location = fields.groups()
    meta = soup.select_one('meta[property="og:description"], meta[name="description"]')
    description = plain(meta.get('content')) if meta else ''
    return [make_job(source, match[2], title, company, url, location=location,
                     workplace_type=workplace('remote', location, description),
                     description=description, application_url=url)]


async def collect_remoteio(source: Source, fetch: Fetcher, result: SourceResult) -> None:
    result.coverage_scope = 'Remote.io active sitemap; India and worldwide titles first, then technology roles'
    result.partial('Bounded sample of active job pages; descriptions may be metadata summaries')
    xml = await fetch.text(source.url, html=True, escalate=False)
    result.pages_fetched += 1
    urls = _candidates(xml, source.max_details)
    for url in urls:
        try:
            response = await fetch.request(url, html=True, escalate=False)
        except httpx.HTTPError as exc:
            result.warn(f'Job page unavailable: {url}: {type(exc).__name__}')
            continue
        result.pages_fetched += 1
        result.jobs.extend(_vacancies(source, str(response.url), response.text))
    if not result.jobs:
        result.status = 'failed' if urls and result.pages_fetched == 1 else 'unsupported'
        result.errors.append('No readable active job pages in the Remote.io sitemap sample')
