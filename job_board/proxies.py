"""Free HTTP/HTTPS proxy pool: harvest public lists, validate, persist, rotate.

Free proxies are unreliable by nature, so every public function degrades to an empty
list instead of raising.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

LOG = logging.getLogger(__name__)

SOURCES = (
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies"
    "&protocol=http&proxy_format=ipport&format=text",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://proxylist.geonode.com/api/proxy-list?limit=500&protocols=http&protocols=https",
)
CHECK_URL = "https://api.ipify.org?format=json"
STATE_PATH = Path("state/proxies.json")
MAX_AGE_SECONDS = 6 * 3600
# 600 candidates / 40 concurrent * 8s keeps a full validation under the 150s callers allow.
MAX_CANDIDATES = 600
MAX_HEALTHY = 40
CONCURRENCY = 40
TIMEOUT_SECONDS = 8.0
FETCH_TIMEOUT_SECONDS = 20.0

_ENDPOINT = re.compile(r"^(?:https?://)?([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?):(\d{1,5})(?:\D|$)")
_bad: set[str] = set()
_rotation: dict[str, int] = {}


def normalize(value: Any) -> str | None:
    """Return ``http://host:port`` for an ``ip:port`` / ``host:port`` (optionally schemed) line."""
    match = _ENDPOINT.match(str(value).strip())
    if not match:
        return None
    port = int(match.group(2))
    if not 0 < port < 65536:
        return None
    return f"http://{match.group(1).lower()}:{port}"


def parse_list(body: str) -> list[str]:
    """Extract normalized proxy URLs from a text list or a Geonode-style JSON document."""
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    found: list[str | None] = []
    if isinstance(data, dict | list):
        rows = data.get("data", []) if isinstance(data, dict) else data
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                found.append(normalize(f"{row.get('ip') or row.get('host')}:{row.get('port')}"))
            elif isinstance(row, str):
                found.append(normalize(row))
    else:
        found = [normalize(line) for line in body.splitlines()]
    return [url for url in found if url]


def cap_candidates(lists: Iterable[list[str]], cap: int = MAX_CANDIDATES) -> list[str]:
    """Round-robin across sources so one huge list cannot crowd out the others; dedupe; cap."""
    pending = [list(items) for items in lists]
    seen: set[str] = set()
    out: list[str] = []
    for index in range(max((len(items) for items in pending), default=0)):
        for items in pending:
            if index < len(items) and items[index] not in seen:
                seen.add(items[index])
                out.append(items[index])
                if len(out) >= cap:
                    return out
    return out


async def harvest(client: httpx.AsyncClient, sources: Iterable[str] = SOURCES,
                  cap: int = MAX_CANDIDATES) -> list[str]:
    async def one(url: str) -> list[str]:
        try:
            response = await client.get(url, timeout=FETCH_TIMEOUT_SECONDS)
            response.raise_for_status()
            return parse_list(response.text)
        except Exception as exc:
            LOG.warning("Proxy list unavailable (%s): %s", url.split("?")[0], type(exc).__name__)
            return []

    return cap_candidates(await asyncio.gather(*(one(url) for url in sources)), cap)


async def check(url: str, gate: asyncio.Semaphore, check_url: str = CHECK_URL,
                timeout: float = TIMEOUT_SECONDS) -> dict[str, Any] | None:
    """Return ``{url, latency_ms}`` when the proxy can fetch ``check_url``, else None."""
    async with gate:
        started = time.perf_counter()
        try:
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(proxy=url, timeout=timeout) as client:
                    response = await client.get(check_url)
                response.raise_for_status()
                if not response.json().get("ip"):
                    return None
        except Exception:
            return None
        return {"url": url, "latency_ms": round((time.perf_counter() - started) * 1000)}


async def validate(urls: list[str], keep: int = MAX_HEALTHY, check_url: str = CHECK_URL,
                   timeout: float = TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    gate = asyncio.Semaphore(CONCURRENCY)
    results = await asyncio.gather(*(check(url, gate, check_url, timeout) for url in urls))
    healthy = sorted((r for r in results if r), key=lambda r: r["latency_ms"])
    return healthy[:keep]


async def refresh(path: Path = STATE_PATH, sources: Iterable[str] = SOURCES,
                  cap: int = MAX_CANDIDATES, keep: int = MAX_HEALTHY) -> list[dict[str, Any]]:
    """Harvest, validate and persist the pool. Never raises; returns the healthy proxies."""
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            candidates = await harvest(client, sources, cap)
        healthy = await validate(candidates, keep)
        _bad.clear()
        _rotation.clear()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"updated_at": datetime.now(UTC).isoformat(),
                                    "proxies": healthy}, indent=2) + "\n")
        LOG.info("Proxy pool refreshed: %d healthy of %d candidates", len(healthy), len(candidates))
        return healthy
    except Exception as exc:
        LOG.warning("Proxy refresh failed: %s: %s", type(exc).__name__, str(exc)[:200])
        return []


def load(path: Path = STATE_PATH, max_age: float = MAX_AGE_SECONDS) -> list[dict[str, Any]]:
    """Persisted proxies, or [] when the file is missing, unreadable or older than 6 hours."""
    try:
        data = json.loads(Path(path).read_text())
        updated = datetime.fromisoformat(data["updated_at"])
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        if (datetime.now(UTC) - updated).total_seconds() > max_age:
            return []
        return [p for p in data["proxies"] if isinstance(p, dict) and normalize(p.get("url", ""))]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def proxies_list(path: Path = STATE_PATH) -> list[str]:
    """Healthy proxy URLs, fastest first, excluding any marked bad in this process."""
    return [p["url"] for p in load(path) if p["url"] not in _bad]


def pick(host: str, count: int = 1, path: Path = STATE_PATH) -> list[str]:
    """Deterministically rotate through the pool: the start offset is hash(host) plus a
    per-host counter, so repeated calls for a host walk the pool instead of reusing one proxy."""
    pool = proxies_list(path)
    if not pool or count < 1:
        return []
    count = min(count, len(pool))
    base = int.from_bytes(hashlib.sha256(host.lower().encode()).digest()[:8], "big")
    turn = _rotation.get(host, 0)
    _rotation[host] = turn + count
    return [pool[(base + turn + i) % len(pool)] for i in range(count)]


def mark_bad(url: str, path: Path = STATE_PATH) -> None:
    """Stop offering ``url`` in this process and drop it from the persisted pool."""
    _bad.add(url)
    try:
        data = json.loads(Path(path).read_text())
        kept = [p for p in data["proxies"] if p.get("url") != url]
        if len(kept) != len(data["proxies"]):
            data["proxies"] = kept
            Path(path).write_text(json.dumps(data, indent=2) + "\n")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
