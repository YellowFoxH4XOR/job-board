import json
from datetime import UTC, datetime, timedelta

import pytest

from job_board import proxies


@pytest.fixture(autouse=True)
def clean_state():
    proxies._bad.clear()
    proxies._rotation.clear()
    yield
    proxies._bad.clear()
    proxies._rotation.clear()


def write_state(path, urls, age_hours=0.0):
    updated = datetime.now(UTC) - timedelta(hours=age_hours)
    path.write_text(json.dumps({"updated_at": updated.isoformat(),
                                "proxies": [{"url": u, "latency_ms": 100 + i}
                                            for i, u in enumerate(urls)]}))


def test_parse_list_normalizes_text_and_geonode_json():
    text = "1.2.3.4:8080\nhttp://Example.com:3128\r\nnot a proxy\n5.6.7.8:99999\n1.2.3.4:8080\n"
    assert proxies.parse_list(text) == ["http://1.2.3.4:8080", "http://example.com:3128",
                                        "http://1.2.3.4:8080"]
    geonode = json.dumps({"data": [{"ip": "9.9.9.9", "port": "80", "protocols": ["http"]}]})
    assert proxies.parse_list(geonode) == ["http://9.9.9.9:80"]


def test_cap_candidates_dedupes_and_interleaves_sources():
    out = proxies.cap_candidates([["http://a:1", "http://a:2", "http://a:3"],
                                  ["http://a:1", "http://b:1"]], cap=4)
    assert out == ["http://a:1", "http://a:2", "http://b:1", "http://a:3"]
    assert len(proxies.cap_candidates([[f"http://h:{i}" for i in range(1, 50)]], cap=5)) == 5


def test_load_ignores_missing_stale_and_corrupt_state(tmp_path):
    path = tmp_path / "proxies.json"
    assert proxies.load(path) == []
    write_state(path, ["http://1.1.1.1:80"], age_hours=7)
    assert proxies.load(path) == []
    write_state(path, ["http://1.1.1.1:80"], age_hours=1)
    assert proxies.proxies_list(path) == ["http://1.1.1.1:80"]
    path.write_text("{not json")
    assert proxies.load(path) == []


def test_pick_rotates_deterministically_and_skips_bad(tmp_path):
    path = tmp_path / "proxies.json"
    pool = [f"http://10.0.0.{i}:80" for i in range(1, 6)]
    write_state(path, pool)
    first = [proxies.pick("linkedin.com", 1, path)[0] for _ in range(5)]
    assert sorted(first) == sorted(pool)  # walks the whole pool rather than reusing one proxy
    proxies._rotation.clear()
    assert [proxies.pick("linkedin.com", 1, path)[0] for _ in range(5)] == first
    assert len(set(proxies.pick("indeed.com", 3, path))) == 3
    proxies.mark_bad(first[0], path)
    assert first[0] not in proxies.proxies_list(path)
    assert first[0] not in proxies.load(path) and len(proxies.load(path)) == 4
    assert proxies.pick("x", 10, path).__len__() == 4


def test_pick_with_empty_pool_degrades(tmp_path):
    assert proxies.pick("linkedin.com", 3, tmp_path / "missing.json") == []


async def test_validate_keeps_fastest_healthy_and_never_raises(monkeypatch):
    latency = {"http://a:1": 30, "http://b:1": 10, "http://c:1": None, "http://d:1": 20}

    async def fake_check(url, gate, check_url, timeout):
        if latency[url] is None:
            return None
        return {"url": url, "latency_ms": latency[url]}

    monkeypatch.setattr(proxies, "check", fake_check)
    healthy = await proxies.validate(list(latency), keep=2)
    assert [p["url"] for p in healthy] == ["http://b:1", "http://d:1"]


async def test_check_rejects_unreachable_proxy():
    gate = proxies.asyncio.Semaphore(1)
    assert await proxies.check("http://127.0.0.1:1", gate, timeout=1) is None


async def test_refresh_writes_state_and_degrades_when_lists_unavailable(tmp_path, monkeypatch):
    path = tmp_path / "state" / "proxies.json"

    async def fake_harvest(client, sources, cap):
        return ["http://a:1"]

    async def fake_validate(urls, keep):
        return [{"url": urls[0], "latency_ms": 5}]

    monkeypatch.setattr(proxies, "harvest", fake_harvest)
    monkeypatch.setattr(proxies, "validate", fake_validate)
    assert await proxies.refresh(path) == [{"url": "http://a:1", "latency_ms": 5}]
    data = json.loads(path.read_text())
    assert data["proxies"] == [{"url": "http://a:1", "latency_ms": 5}] and data["updated_at"]
    assert proxies.proxies_list(path) == ["http://a:1"]

    async def boom(client, sources, cap):
        raise OSError("offline")

    monkeypatch.setattr(proxies, "harvest", boom)
    assert await proxies.refresh(tmp_path / "other.json") == []
