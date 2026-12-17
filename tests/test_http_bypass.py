from typing import Any, cast

import httpx
import pytest

from job_board.http import BlockedError, Fetcher


class Direct:
    def __init__(self, status=403):
        self.status = status

    async def request(self, method, url, **_):
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nAllow: /", request=httpx.Request(method, url))
        return httpx.Response(self.status, text="<html>Access Denied</html>",
                              request=httpx.Request(method, url))

    async def get(self, url, **_):
        return await self.request("GET", url)


class Impersonator:
    def __init__(self, status=200, body="<html>ok</html>"):
        self.status = status
        self.body = body
        self.calls = []

    def available(self):
        return True

    async def fetch(self, url, *, method="GET", data=None, headers=None, proxy=None):
        from job_board.impersonate import Result

        self.calls.append({"url": url, "proxy": proxy, "headers": headers})
        return Result(self.status, self.body.encode(), "text/html", url)


@pytest.fixture
def fetcher(tmp_path, monkeypatch):
    instance = Fetcher(cache_dir=str(tmp_path))
    instance.client = cast(Any, Direct())
    instance.impersonator = cast(Any, Impersonator())
    monkeypatch.setattr("job_board.proxies.proxies_list", lambda: [])

    async def no_refresh():
        return []

    monkeypatch.setattr("job_board.proxies.refresh", no_refresh)
    yield instance


async def test_robots_denial_never_retries_the_page(fetcher, monkeypatch):
    calls = []

    async def rules(method, url, **_):
        calls.append(url)
        return httpx.Response(200, text="User-agent: *\nDisallow: /private", request=httpx.Request(method, url))

    monkeypatch.setattr(fetcher.client, "request", rules)
    with pytest.raises(BlockedError, match="robots.txt"):
        await fetcher.request("https://blocked.test/private", html=True)
    assert calls == ["https://blocked.test/robots.txt"]
    assert not fetcher.impersonator.calls


def visits(fetcher):
    return [call["url"] for call in fetcher.impersonator.calls if not call["url"].endswith("robots.txt")]


async def test_impersonation_succeeds_after_a_403(fetcher):
    response = await fetcher.request("https://blocked.test/list", html=True)
    assert response.status_code == 200 and "ok" in response.text
    assert visits(fetcher) == ["https://blocked.test/list"]
    assert fetcher.escalations["blocked.test"] >= 1


async def test_verification_body_still_fails_after_impersonation(fetcher):
    fetcher.impersonator.body = "<html>Just a moment...</html>"
    with pytest.raises(BlockedError):
        await fetcher.request("https://blocked.test/list", html=True)
    assert visits(fetcher) == ["https://blocked.test/list"]


async def test_escalate_false_skips_the_ladder(fetcher):
    with pytest.raises(BlockedError):
        await fetcher.request("https://blocked.test/list", html=True, escalate=False)
    assert visits(fetcher) == []


async def test_proxy_headers_include_caller_headers(fetcher, monkeypatch):
    fetcher.impersonator.status = 403
    monkeypatch.setattr("job_board.proxies.proxies_list", lambda: ["http://1.2.3.4:8080"])
    monkeypatch.setattr("job_board.http.via_relay", lambda *a, **k: _none())
    with pytest.raises(BlockedError):
        await fetcher.request("https://blocked.test/api", headers={"appid": "109"})
    proxied = [call for call in fetcher.impersonator.calls if call["proxy"]]
    assert proxied[0]["proxy"] == "http://1.2.3.4:8080"
    assert proxied[0]["headers"]["appid"] == "109"


async def _none():
    return None


async def test_relay_is_the_last_rung(fetcher, monkeypatch):
    fetcher.impersonator.status = 429
    calls = []

    async def relay(_client, url, *, html=None):
        if not url.endswith("robots.txt"):
            calls.append(url)
        return 200, "<html>relayed</html>", "text/html"

    monkeypatch.setattr("job_board.http.via_relay", relay)
    response = await fetcher.request("https://blocked.test/list", html=True)
    assert "relayed" in response.text and calls == ["https://blocked.test/list"]
