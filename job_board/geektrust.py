from __future__ import annotations

from .filtering import workplace
from .http import Fetcher
from .models import Source, SourceResult, make_job, plain

# Role tabs exposed by https://www.geektrust.com/candidates/jobs; the public API requires one.
ROLES = ("BACKEND", "FRONTEND", "FULLSTACK", "MOBILE", "DESIGN", "DEVOPS", "QA",
         "PRODUCT", "DATASCIENCE", "DATAENGINEER")


async def collect_geektrust(source: Source, fetch: Fetcher, result: SourceResult) -> None:
    result.coverage_scope = (
        "Geektrust public jobs API per role tab; listings are public, job detail pages require a Geektrust account"
    )
    seen: set[str] = set()
    for role in source.options.get("roles", ROLES):
        data = await fetch.json(f"{source.url}?role={role}")
        result.pages_fetched += 1
        if not isinstance(data, list):
            raise ValueError("Geektrust jobs API did not return a list")
        for item in data:
            role_id = item.get("jobRoleId")
            if not isinstance(role_id, str) or not role_id or role_id in seen:
                continue
            seen.add(role_id)
            company_title = plain(item.get("companyTitle"))
            company = plain(item.get("companyName")) or source.company
            title = plain(item.get("jobTitle"))
            if not title:
                continue
            url = f"https://www.geektrust.com/candidates/jobs/{company_title}/{role_id}"
            locations = [plain(x.get("name")) for x in item.get("jobLocations") or [] if isinstance(x, dict)]
            locations = [x for x in locations if x]
            technologies = [plain(x.get("name")) for x in item.get("primaryTech") or [] if isinstance(x, dict)]
            technologies = [x for x in technologies if x]
            band = item.get("yrsOfExp") or {}
            experience = None
            if isinstance(band, dict) and band.get("min") is not None and band.get("max") is not None:
                experience = f"{band['min']}-{band['max']} years"
            remote_preference = plain(item.get("jobRemotePreference"))
            descriptions = [f"{company or source.name} is hiring for {title} via Geektrust."]
            if band:
                descriptions.append(f"Experience: {experience or plain(band)}.")
            company_definition = plain(item.get("companyDefinition"))
            if company_definition:
                descriptions.append(company_definition)
            salary_info = item.get("salary") if isinstance(item.get("salary"), dict) else None
            salary = None
            if salary_info and salary_info.get("showToCandidates") and salary_info.get("max"):
                salary = {"min": salary_info.get("min"), "max": salary_info.get("max"), "currency": "INR"}
                descriptions.append(
                    f"Salary: {plain(salary_info.get('min'))}-{plain(salary_info.get('max'))} INR."
                )
            location = plain(locations)
            result.jobs.append(make_job(
                source, role_id, title, company, url,
                location=location, countries=["India"] if locations else [],
                description="\n".join(descriptions),
                workplace_type=workplace(remote_preference, location, " ".join(descriptions)),
                experience=experience, skills=technologies, salary=salary,
                application_url=url,
            ))
