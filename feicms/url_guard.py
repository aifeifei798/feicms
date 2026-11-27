"""SSRF guard for user-supplied URLs on the public proxy endpoints.

`/api/site/hls` and `/api/site/hls/seg` take a caller-named URL and fetch it with
libcurl — without this guard they are SSRF channels into the cluster. The old
`_private_host` in api_routes.py only matched the dotted-quad spellings it was
written for: `http://0x7f000001:19001/props` sailed past the regex (proved live —
libcurl resolves hex/octal/mixed numeric spellings through inet_aton, so
`0x7f000001`, `0177.0.0.1`, `127.1` are 127.0.0.1), and a public name whose A
record points at loopback (`localtest.me`) sailed past every string check.

So the host verdict is: pattern list → `ipaddress` for parseable literals →
`socket.inet_aton` for the numeric spellings ipaddress rejects → DNS resolution
for names, private/reserved on any resolved address means refuse. Redirect hops
are re-validated by the endpoint loop (`fetch_guarded`), not by libcurl's
internal redirect following — the Fetcher is called with `follow_redirects=False`
there, because a public host that 302s inward bypasses the entry URL check.

Residual: resolution is a snapshot; a DNS rebind between the check and libcurl's
connect is the same TOCTOU the per-hop loop cannot fully close. The blast radius
is GET-only and hls output must parse as m3u8 (no direct exfil), so the loop
plus the shape check keep the practical leak at zero.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

REASON = "拒绝请求内网地址"

# loopback / 私有 / 链路本地 / 保留网段（含运营商级 NAT 100.64/10，Python 不视为 private）
PRIVATE_HOST_PATTERNS = [
    re.compile(r"^localhost$", re.IGNORECASE),
    re.compile(r"^0\.0\.0\.0$"),
    re.compile(r"^127\."),
    re.compile(r"^10\."),
    re.compile(r"^192\.168\."),
    re.compile(r"^169\.254\."),  # 云元数据
    re.compile(r"^172\.(1[6-9]|2[0-9]|3[01])\."),
    re.compile(r"^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\."),
    re.compile(r"^::1$"),
    re.compile(r"^f[c-d]00:", re.IGNORECASE),  # fc00::/7 unique-local 两半都拦
    re.compile(r"^fe80:", re.IGNORECASE),
    re.compile(r"^\[::1\]$"),
]

# 十进制整数写法（2130706433 == 127.0.0.1）
DECIMAL_ALL_DIGITS = re.compile(r"^[0-9]{1,10}$")

# WHATWG 风格的 scheme 前置检查：urlsplit 对无 scheme 的串会当路径读且不报错
SCHEME_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")

URL_WHITESPACE = re.compile(r"[\t\n\r]|\u000c")


def parse_host_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The host as an address if it is one, else None (a DNS name)."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except (OSError, ValueError):
        return None


def is_blocked_host(hostname: str) -> bool:
    """True when the host literal is loopback/internal/reserved."""
    host = hostname.strip().lower()
    if not host:
        return True
    if DECIMAL_ALL_DIGITS.match(host):
        return True
    if any(pattern.match(host) for pattern in PRIVATE_HOST_PATTERNS):
        return True
    address = parse_host_address(host)
    if address is None:
        return False
    return address.is_private or address.is_reserved


def resolves_to_private(hostname: str) -> bool:
    """True when a DNS name resolves to any private/reserved address."""
    try:
        infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if address.is_private or address.is_reserved:
            return True
    return False


def has_scheme(raw: str) -> bool:
    """`new URL(raw)`'s throw stand-in: a WHATWG URL needs a scheme before the first `:`."""
    return bool(SCHEME_PATTERN.match(URL_WHITESPACE.sub("", raw).strip()))


def _host_from_netloc(netloc: str) -> str:
    """Host extraction that `urlsplit.hostname` misses: an unbracketed IPv6 literal
    (`http://fd00::1/x.m3u8`) parses as host `fd00` with port `:1`, so a private
    literal slips through as a DNS name. Read the netloc directly instead."""
    host = netloc.rsplit("@", 1)[-1]
    if host.startswith("["):
        return host.split("]", 1)[0][1:]
    if host.count(":") >= 2:
        return host
    return host.split(":", 1)[0]


def guard_host(raw: str) -> str | None:
    """None when the URL's host is safe to dial, else the refusal reason."""
    normalized = URL_WHITESPACE.sub("", raw).strip()
    if len(normalized) > 4096:
        return REASON
    try:
        parsed = urlsplit(normalized)
    except ValueError:
        return REASON
    hostname = _host_from_netloc(parsed.netloc)
    if not hostname or is_blocked_host(hostname):
        return REASON
    if parse_host_address(hostname) is None and resolves_to_private(hostname):
        return REASON
    return None


REDIRECT_STATUSES = (301, 302, 303, 307, 308)
MAX_REDIRECTS = 5


async def fetch_guarded(fetcher, url: str, *, is_bytes: bool = False, max_size: int | None = None,
                        require_m3u8: bool = False):
    """Fetch `url` through `fetcher` with redirects followed hop by hop, guarding every hop.

    `fetcher.get/get_bytes` are called with `follow_redirects=False` so each
    Location is re-checked against `guard_host` before libcurl dials it. Returns
    the final `FetchResult`; `HTTPException` is raised for refusals so the
    endpoints keep their existing status codes.
    """
    from fastapi import HTTPException

    current = URL_WHITESPACE.sub("", url).strip()
    for _ in range(MAX_REDIRECTS + 1):
        reason = guard_host(current)
        if reason is not None:
            raise HTTPException(400, reason)
        if require_m3u8:
            parts = urlsplit(current)
            if ".m3u8" not in parts.path.lower() and "m3u8" not in (parts.query or "").lower():
                raise HTTPException(400, "地址不是 m3u8 播放列表")
        if is_bytes:
            result = await fetcher.get_bytes(current, follow_redirects=False, allow_empty=True, max_size=max_size)
            if result.status_code in REDIRECT_STATUSES:
                location = (result.headers or {}).get("location")
                if not location:
                    raise HTTPException(502, "上游重定向缺少 Location")
                current = urljoin(current, location)
                continue
            if not result.content:
                raise HTTPException(502, "empty response body from upstream")
            return result
        result = await fetcher.get(current, follow_redirects=False, allow_empty=True)
        if result.status_code in REDIRECT_STATUSES:
            location = (result.headers or {}).get("location")
            if not location:
                raise HTTPException(502, "上游重定向缺少 Location")
            current = urljoin(current, location)
            continue
        if not result.text:
            raise HTTPException(502, "empty response body from upstream")
        return result
    raise HTTPException(502, "上游重定向次数过多")
