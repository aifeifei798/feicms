"""IP sliding-window rate limiting for unauthenticated endpoints.

The red-team pass (redteam-report.md, round 4) found `/api/login` answering 12
rapid attempts with no backoff (brute-forceable) and `/provide/vod` serving
~25 KB pages with no limit (a 1M-row catalog can be crawled cheaply, and the
small-request/big-response ratio is amplification material). Keyed on the TCP
peer address, not `X-Forwarded-For`: the app runs uvicorn directly, so the
header is whatever the caller claims.
"""

from __future__ import annotations

import time
from collections import deque

from fastapi import Request

# Login: 10/min per IP — enough for a fat-fingered human, hopeless for a wordlist.
LOGIN_ATTEMPTS = 10
LOGIN_WINDOW_S = 60.0

# TVBox-style vod pulls are paginated scans; 120/min per IP keeps real players
# comfortable while cutting crawl throughput by orders of magnitude.
VOD_REQUESTS = 120
VOD_WINDOW_S = 60.0

_MAX_KEYS = 10_000


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_s
        hits = self._hits.get(key)
        if hits is None:
            if len(self._hits) >= _MAX_KEYS:
                self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > cutoff}
            hits = deque()
            self._hits[key] = hits
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True


login_limiter = SlidingWindowLimiter(LOGIN_ATTEMPTS, LOGIN_WINDOW_S)
vod_limiter = SlidingWindowLimiter(VOD_REQUESTS, VOD_WINDOW_S)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"
