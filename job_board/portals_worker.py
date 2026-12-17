"""Isolate each JobSpy request so an unresponsive portal can be terminated cleanly."""
from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
import sys

PROXY_SITES = {"linkedin", "glassdoor", "indeed"}
BLOCK_MARKERS = ("403", "429", "blocked", "captcha")


def resolve_proxies(site: str) -> list[str]:
    configured = [p.strip() for p in os.environ.get("JOBSPY_PROXIES", "").split(",") if p.strip()]
    if configured:
        return configured
    if site in PROXY_SITES:
        from .proxies import proxies_list

        return proxies_list()
    return []


def main() -> None:
    from jobspy import scrape_jobs

    request = json.load(sys.stdin)
    site = request["site"]
    kwargs = {"site_name": [site], "search_term": request["query"],
              "location": "India", "country_indeed": "India", "results_wanted": request.get("limit", 1000),
              "offset": request.get("offset", 0), "description_format": "plain",
              "fetch_description": request.get("fetch_description", False), "verbose": 1}
    signature = inspect.signature(scrape_jobs)
    if not any(p.kind == p.VAR_KEYWORD for p in signature.parameters.values()):
        kwargs = {k: v for k, v in kwargs.items() if k in signature.parameters}
    # Direct first; only pay the proxy latency when the runner's own address is refused.
    pool = resolve_proxies(site)
    attempts: list[list[str]] = [[]]
    attempts += [pool[i:i + 3] for i in range(0, min(len(pool), 9), 3)]
    records: list[dict] = []
    errors: dict = {}
    warnings: dict = {}
    logs: list[str] = []
    used = 0
    for proxies in attempts:
        captured = io.StringIO()
        call = dict(kwargs)
        if proxies:
            call["proxies"] = proxies
            used += len(proxies)
        with contextlib.redirect_stdout(captured):
            frame = scrape_jobs(**call)
        logs.append(captured.getvalue()[-1200:])
        records.extend(json.loads(frame.to_json(orient="records", date_format="iso")))
        errors = frame.attrs.get("errors", {}) or {}
        warnings = frame.attrs.get("warnings", {}) or {}
        if records and not errors:
            break
        if not any(marker in str(errors).lower() for marker in BLOCK_MARKERS):
            break
    deduped = list({item.get("id") or item.get("job_url"): item for item in records}.values())
    json.dump({"jobs": deduped, "errors": errors, "warnings": warnings,
               "log": "\n".join(logs)[-2000:], "proxy_count": used}, sys.stdout)


if __name__ == "__main__":
    main()
