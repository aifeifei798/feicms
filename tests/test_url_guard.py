"""url_guard/ratelimit/security-header tests (redteam-report.md findings)."""

import socket

import pytest
from fastapi import HTTPException

from feicms.fetcher import FetchResult
from feicms.ratelimit import SlidingWindowLimiter
from feicms.url_guard import fetch_guarded, guard_host, is_blocked_host, parse_host_address, resolves_to_private


HEX_LOOPBACKS = [
    "http://0x7f000001:19001/props",
    "http://0x7f.0.0.1/",
    "http://0177.0.0.1/x.m3u8",
    "http://127.1/x.m3u8",
    "http://2130706433/x.m3u8",
    "http://[::ffff:7f00:1]/x.m3u8",
    "http://100.64.0.1/x.m3u8",
    "http://fd00::1/x.m3u8",
]


@pytest.mark.parametrize("url", HEX_LOOPBACKS)
def test_numeric_loopback_spellings_refused(url):
    assert guard_host(url) == "拒绝请求内网地址"


def test_classic_blocklist_refused():
    for host in ["localhost", "127.0.0.1", "169.254.169.254", "192.168.31.11"]:
        assert is_blocked_host(host)


def test_public_host_allowed():
    assert guard_host("https://example.com/a.m3u8") is None


def test_parse_host_address_normalizes():
    assert str(parse_host_address("0x7f000001")) == "127.0.0.1"
    assert parse_host_address("example.com") is None


def test_dns_rebind_refused(monkeypatch):
    def fake_getaddrinfo(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert resolves_to_private("localtest.me")
    assert guard_host("http://localtest.me:19001/props") == "拒绝请求内网地址"


def test_dns_public_allowed(monkeypatch):
    def fake_getaddrinfo(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert guard_host("http://example.com/x") is None


@pytest.fixture()
def public_dns(monkeypatch):
    """This host's resolver sinkholes invalid names to a private address — fake public DNS
    so fetch_guarded tests exercise the redirect loop, not the environment."""

    def fake_getaddrinfo(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


class _FakeFetcher:
    """Redirects a public host inward, then would serve secrets — hops must be re-checked."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def get(self, url, referer=None, *, follow_redirects=True, allow_empty=False):
        self.urls.append(url)
        if "/r.m3u8" in url:
            return FetchResult(text="", status_code=302, latency_ms=1, engine="fake",
                               headers={"location": "http://0x7f000001:19001/props"})
        return FetchResult(text="playlist", status_code=200, latency_ms=1, engine="fake")

    async def get_bytes(self, url, referer=None, max_size=None, *, follow_redirects=True, allow_empty=False):
        self.urls.append(url)
        if "/r.m3u8" in url:
            return FetchResult(text="", content=b"", status_code=302, latency_ms=1, engine="fake",
                               headers={"location": "http://0x7f000001:8000/api/stats"})
        return FetchResult(text="", content=b"chunk", status_code=200, latency_ms=1, engine="fake")


@pytest.mark.asyncio
async def test_fetch_guarded_blocks_redirect_inward(public_dns):
    fetcher = _FakeFetcher()
    with pytest.raises(HTTPException) as exc:
        await fetch_guarded(fetcher, "https://ok.example/r.m3u8", require_m3u8=True)
    assert exc.value.status_code == 400
    assert exc.value.detail == "拒绝请求内网地址"
    assert fetcher.urls == ["https://ok.example/r.m3u8"]  # inward hop never fetched


@pytest.mark.asyncio
async def test_fetch_guarded_requires_m3u8_shape(public_dns):
    fetcher = _FakeFetcher()
    with pytest.raises(HTTPException) as exc:
        await fetch_guarded(fetcher, "https://ok.example/not-playlist", require_m3u8=True)
    assert exc.value.status_code == 400
    assert exc.value.detail == "地址不是 m3u8 播放列表"
    assert fetcher.urls == []  # refused before any fetch


@pytest.mark.asyncio
async def test_fetch_guarded_serves_public_playlist(public_dns):
    fetcher = _FakeFetcher()
    result = await fetch_guarded(fetcher, "https://ok.example/ok.m3u8", require_m3u8=True)
    assert result.status_code == 200


def test_sliding_window_limits():
    limiter = SlidingWindowLimiter(3, 60.0)
    assert [limiter.allow("ip") for _ in range(4)] == [True, True, True, False]


# --- app-level behaviour ---

def _client():
    from fastapi.testclient import TestClient

    from feicms.api import app

    return TestClient(app)


def test_login_rate_limit_429():
    client = _client()
    codes = []
    for _ in range(11):
        codes.append(client.post("/api/login", json={"username": "u", "password": "wrong"}).status_code)
    assert codes[-1] == 429


def test_docs_off_by_default():
    client = _client()
    # `/docs` falls through to the SPA catch-all (HTML shell), not the Swagger page.
    docs = client.get("/docs")
    assert "swagger" not in docs.text.lower()
    assert client.get("/openapi.json").status_code == 404


def test_security_headers_present():
    client = _client()
    response = client.get("/health")
    assert response.headers["x-frame-options"] == "SAMEORIGIN"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"


def test_mcp_info_hides_tools_anonymously():
    client = _client()
    body = client.get("/mcp").json()
    assert body["authenticated"] is False
    assert "tools" not in body
