from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# curl_cffi reproduces a real browser TLS/HTTP2 fingerprint and header order, which is what
# most "managed" bot rules key on. It is optional so core collection still runs without it.
DEFAULT_IMPERSONATION = "chrome"


@dataclass
class Result:
    status: int
    content: bytes
    content_type: str
    url: str

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


class Impersonator:
    def __init__(self, impersonation: str = DEFAULT_IMPERSONATION):
        self.impersonation = impersonation
        self.session = None

    def available(self) -> bool:
        if self.session is not None:
            return True
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError:
            return False
        self.session = AsyncSession(impersonate=self.impersonation, timeout=40, verify=True)
        return True

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    async def fetch(self, url: str, *, method: Any = "GET", data: dict | None = None,
                    headers: dict | None = None, proxy: str | None = None) -> Result:
        if not self.available() or self.session is None:
            raise RuntimeError("curl_cffi is not installed")
        response = await self.session.request(
            method, url, json=data, headers=headers,
            proxies={"http": proxy, "https": proxy} if proxy else None,
            allow_redirects=True,
        )
        return Result(response.status_code, response.content,
                      response.headers.get("content-type", "application/octet-stream"), str(response.url))
