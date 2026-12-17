from __future__ import annotations

from urllib.parse import quote

import httpx

# Reader/proxy relays fetch the target from their own egress addresses. They are the last resort
# when a source blocks our runner outright; each is tried at most once per request.
RELAYS = (
    ("https://api.allorigins.win/raw?url={}", "raw"),
    ("https://api.codetabs.com/v1/proxy?quest={}", "raw"),
    ("https://r.jina.ai/{}", "reader"),
)


async def via_relay(client: httpx.AsyncClient, url: str, *, html: bool) -> tuple[int, str, str] | None:
    """Return (status, body, content_type) or None when no relay answers."""
    for template, mode in RELAYS:
        target = template.format(quote(url, safe="")) if "?" in template else template.format(url)
        headers = {"Accept": "text/html,application/json,text/plain;q=0.9,*/*;q=0.8"} if html else {
            "Accept": "application/json,text/markdown,text/plain;q=0.9,*/*;q=0.8"}
        if mode == "reader":
            headers["x-respond-with"] = "html" if html else "text"
            headers["x-return-format"] = "html" if html else "text"
        try:
            response = await client.get(target, headers=headers, timeout=45)
        except httpx.HTTPError:
            continue
        if response.status_code != 200 or not response.text.strip():
            continue
        if not html and response.text.lstrip()[:1] not in "[{":
            continue
        if html and len(response.text) < 500:
            continue
        return response.status_code, response.text, response.headers.get("content-type", "text/plain")
    return None
