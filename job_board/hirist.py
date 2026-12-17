from __future__ import annotations

import re
from datetime import UTC, datetime

from .filtering import workplace
from .http import Fetcher
from .models import Source, SourceResult, make_job, plain


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


async def collect_hirist(source: Source, fetch: Fetcher, result: SourceResult) -> None:
    categories = source.options.get("category_ids", [1])
    size = int(source.options.get("page_size", 20))
    result.coverage_scope = "Hirist public category API; configured job categories and paginated listings"
    for category_id in categories:
        for page in range(source.max_pages):
            data = await fetch.json(
                f"{source.url}?page={page}&industry=&categoryId={category_id}&size={size}"
            )
            result.pages_fetched += 1
            items = data.get("data") or []
            if isinstance(data.get("totalJobs"), int):
                result.expected_count = max(result.expected_count or 0, data["totalJobs"])
            for item in items:
                job_id = item.get("id")
                title = plain(item.get("title"))
                if not job_id or not title:
                    continue
                company = plain((item.get("companyData") or {}).get("companyName")) or source.name
                url = f"https://www.hirist.com/j/{slug(company)}-{slug(title)}-{job_id}"
                locations = [plain(x.get("name")) for x in item.get("locations") or [] if isinstance(x, dict)]
                locations = [x for x in locations if x]
                skills = [plain(x.get("name")) for x in item.get("tags") or [] if isinstance(x, dict)]
                skills = [x for x in skills if x]
                band = item.get("yrsOfExp") or {}
                low, high = item.get("min"), item.get("max")
                experience = f"{low}-{high} years" if low is not None and high is not None else None
                if band:
                    experience = experience or plain(band)
                remote = bool(item.get("workFromHome"))
                created = item.get("createdTime")
                posted_at = (datetime.fromtimestamp(created / 1000, UTC).isoformat()
                             if isinstance(created, (int, float)) and created else None)
                description = "\n".join(filter(None, [
                    f"{company} is hiring for {title} via Hirist.",
                    f"Experience: {experience}." if experience else None,
                    f"Locations: {', '.join(locations)}." if locations else None,
                    f"Skills: {', '.join(skills)}." if skills else None,
                    "Work from home available." if remote else None,
                ]))
                result.jobs.append(make_job(
                    source, job_id, title, company, url,
                    location=plain(locations), countries=["India"] if locations else [],
                    description=description, experience=experience, skills=skills,
                    posted_at=posted_at, workplace_type=workplace("remote" if remote else None, plain(locations), description),
                    application_url=url,
                ))
            if not data.get("hasMore") or len(items) < size:
                break
        else:
            result.partial("Hirist page budget reached")
