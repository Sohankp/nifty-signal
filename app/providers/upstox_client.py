"""Thin Upstox REST client on httpx: typed errors, per-API rate limiting, retry/backoff.

Why plain httpx instead of the official `upstox-python-sdk` (v2.31.0 on PyPI, built on urllib3,
six, websocket-client and protobuf): we only need ~6 read-only GET endpoints; httpx is already a
dependency, lets tests swap in `httpx.MockTransport` without network, and gives us direct control of
rate limiting, retries and error mapping. The SDK would add its own retry/model layer we would have to
wrap anyway. Endpoints and payloads follow the official docs (URLs in README "Upstox API references").

Secrets: the access token is only ever placed in the Authorization header. Nothing here logs headers,
tokens, or response bodies of auth calls.
"""
from __future__ import annotations

import collections
import logging
import random
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

TOKEN_HELP = ("regenerate it with `python scripts/upstox_login.py` or open /auth/upstox/login "
              "(Upstox tokens expire daily at about 03:30 IST)")


# ----------------------------------------------------------------------------- errors
class UpstoxError(Exception):
    """Base class. `status` is the HTTP status (None for local/network errors), `code` the UDAPI code."""

    def __init__(self, message: str, status: Optional[int] = None, code: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code


class UpstoxAuthError(UpstoxError):
    """401 / missing / expired token. Never retried."""


class UpstoxRateLimitError(UpstoxError):
    """429 after all retries, or the local rate budget would need too long a wait."""


class UpstoxServerError(UpstoxError):
    """5xx after all retries."""


class UpstoxNetworkError(UpstoxError):
    """Timeout / connection error after all retries."""


class UpstoxRequestError(UpstoxError):
    """Other 4xx (bad instrument key, bad date range, ...) or a non-success payload."""


def parse_error(resp: httpx.Response) -> Tuple[Optional[str], str]:
    """Upstox error body: {"status":"error","errors":[{"errorCode":"UDAPI100050","message":"..."}]}"""
    try:
        body = resp.json()
        e = (body.get("errors") or [{}])[0]
        return e.get("errorCode") or e.get("error_code"), e.get("message") or resp.reason_phrase
    except Exception:
        return None, (resp.text or resp.reason_phrase or "")[:200]


# ----------------------------------------------------------------------------- rate limiting
class RateLimiter:
    """Per-second token bucket + sliding-window caps for longer windows.

    The token bucket (capacity = per-second limit, refill = per-second limit / s) smooths bursts. Upstox
    quotas for minute and 30-minute windows are hard counts, which a large token bucket can exceed by up
    to 2x inside one window, so those are enforced with exact sliding-window logs. Thread-safe.
    `clock` and `sleep` are injectable for tests."""

    def __init__(self, per_second: int, windows: Sequence[Tuple[int, float]] = (),
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 max_wait: float = 30.0):
        self.capacity = float(max(per_second, 1))
        self.tokens = self.capacity
        self.rate = float(max(per_second, 1))
        self.windows = [(int(n), float(sec)) for n, sec in windows if n and n > 0]
        self.logs: List[Deque[float]] = [collections.deque() for _ in self.windows]
        self.clock, self.sleep, self.max_wait = clock, sleep, max_wait
        self.last = clock()
        self._lock = threading.Lock()
        self.waited_s = 0.0

    def _wait_needed(self, now: float) -> float:
        self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
        self.last = now
        wait = 0.0 if self.tokens >= 1 else (1 - self.tokens) / self.rate
        for (limit, sec), lg in zip(self.windows, self.logs):
            while lg and lg[0] <= now - sec:
                lg.popleft()
            if len(lg) >= limit:
                wait = max(wait, lg[0] + sec - now)
        return wait

    def try_acquire(self) -> float:
        """Take a slot and return 0.0, or return the seconds to wait (nothing taken)."""
        with self._lock:
            now = self.clock()
            w = self._wait_needed(now)
            if w > 0:
                return w
            self.tokens -= 1
            for lg in self.logs:
                lg.append(now)
            return 0.0

    def acquire(self) -> None:
        total = 0.0
        while True:
            w = self.try_acquire()
            if w <= 0:
                self.waited_s += total
                return
            if total + w > self.max_wait:
                raise UpstoxRateLimitError(
                    f"local rate budget exhausted (would wait {w:.0f}s); lower refresh frequency or symbols")
            self.sleep(w)
            total += w


def api_group(path: str) -> str:
    """Upstox limits are per API; we keep one limiter per endpoint family."""
    if path.startswith("/v3/historical-candle/intraday"):
        return "intraday_candle"
    if path.startswith("/v3/historical-candle"):
        return "historical_candle"
    if "/market-quote/" in path:
        return "market_quote"
    if path.startswith("/v2/option/chain"):
        return "option_chain"
    if path.startswith("/v2/option/contract"):
        return "option_contract"
    return "other"


def enc_key(instrument_key: str) -> str:
    """Instrument keys go into URL paths encoded (NSE_EQ|INE848E01016 -> NSE_EQ%7CINE848E01016)."""
    return quote(instrument_key, safe="")


# ----------------------------------------------------------------------------- client
class UpstoxClient:
    def __init__(self, token_provider: Callable[[], str], base_url: str = "https://api.upstox.com",
                 timeout: float = 10.0, max_retries: int = 3, backoff_base: float = 0.5,
                 rate_per_second: int = 20, rate_per_minute: int = 400, rate_per_30min: int = 1800,
                 rate_max_wait: float = 30.0, transport: Optional[httpx.BaseTransport] = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self._token_provider = token_provider
        self.http = httpx.Client(base_url=base_url, timeout=timeout, transport=transport,
                                 headers={"Accept": "application/json"})
        self.max_retries, self.backoff_base = max_retries, backoff_base
        self._limits = (rate_per_second, ((rate_per_minute, 60.0), (rate_per_30min, 1800.0)), rate_max_wait)
        self._limiters: Dict[str, RateLimiter] = {}
        self._llock = threading.Lock()
        self.sleep, self.clock = sleep, clock
        self.stats: Dict[str, Any] = {"requests": collections.Counter(), "retries": 0, "http_429": 0,
                                      "http_5xx": 0, "errors": 0}

    def limiter(self, group: str) -> RateLimiter:
        with self._llock:
            if group not in self._limiters:
                ps, win, mw = self._limits
                self._limiters[group] = RateLimiter(ps, win, clock=self.clock, sleep=self.sleep, max_wait=mw)
            return self._limiters[group]

    def close(self):
        self.http.close()

    def _backoff(self, attempt: int, resp: Optional[httpx.Response]) -> float:
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra:
                try:
                    return min(float(ra), 30.0)
                except ValueError:
                    pass
        return min(self.backoff_base * (2 ** attempt), 8.0) * (1 + random.random() * 0.25)

    def get(self, path: str, params: Optional[dict] = None) -> Any:
        """GET and return the `data` field of a success payload. Raises a typed UpstoxError."""
        token = self._token_provider()   # raises UpstoxAuthError if missing/expired
        group = api_group(path)
        lim = self.limiter(group)
        last_exc: Optional[UpstoxError] = None
        for attempt in range(self.max_retries + 1):
            lim.acquire()
            self.stats["requests"][group] += 1
            resp = None
            try:
                resp = self.http.get(path, params=params, headers={"Authorization": f"Bearer {token}"})
            except httpx.TransportError as exc:
                last_exc = UpstoxNetworkError(f"network error on {group}: {type(exc).__name__}")
            if resp is not None:
                st = resp.status_code
                if st == 200:
                    try:
                        body = resp.json()
                    except ValueError:
                        raise UpstoxRequestError(f"{group}: non-JSON response", st)
                    if body.get("status") not in (None, "success"):
                        code, msg = parse_error(resp)
                        raise UpstoxRequestError(f"{group}: {code or ''} {msg}".strip(), st, code)
                    return body.get("data")
                code, msg = parse_error(resp)
                if st == 401:
                    self.stats["errors"] += 1
                    raise UpstoxAuthError(f"Upstox token expired or invalid ({code or 401}: {msg}); {TOKEN_HELP}",
                                          st, code)
                if st == 429:
                    self.stats["http_429"] += 1
                    last_exc = UpstoxRateLimitError(f"{group}: rate limited by Upstox (429 {code or ''})", st, code)
                elif st >= 500:
                    self.stats["http_5xx"] += 1
                    last_exc = UpstoxServerError(f"{group}: Upstox server error {st} {code or ''} {msg}".strip(), st, code)
                else:
                    self.stats["errors"] += 1
                    raise UpstoxRequestError(f"{group}: HTTP {st} {code or ''} {msg}".strip(), st, code)
            if attempt < self.max_retries:
                self.stats["retries"] += 1
                d = self._backoff(attempt, resp)
                log.warning("upstox %s retry %d/%d in %.1fs (%s)", group, attempt + 1, self.max_retries, d, last_exc)
                self.sleep(d)
        self.stats["errors"] += 1
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------ endpoint helpers
    def intraday_candles(self, key: str, unit: str = "minutes", interval: int = 5) -> list:
        """GET /v3/historical-candle/intraday/{key}/{unit}/{interval} (current session)."""
        d = self.get(f"/v3/historical-candle/intraday/{enc_key(key)}/{unit}/{interval}")
        return (d or {}).get("candles") or []

    def historical_candles(self, key: str, unit: str, interval: int, to_date, from_date) -> list:
        """GET /v3/historical-candle/{key}/{unit}/{interval}/{to_date}/{from_date} (to_date first)."""
        d = self.get(f"/v3/historical-candle/{enc_key(key)}/{unit}/{interval}/{to_date}/{from_date}")
        return (d or {}).get("candles") or []

    def ltp(self, keys: Sequence[str]) -> Dict[str, dict]:
        """GET /v3/market-quote/ltp, up to 500 keys per call. Returns {instrument_key: quote}.
        The response is keyed by 'SEGMENT:SYMBOL', so we re-key by the `instrument_token` field."""
        out: Dict[str, dict] = {}
        keys = list(dict.fromkeys(keys))
        for i in range(0, len(keys), 500):
            d = self.get("/v3/market-quote/ltp", {"instrument_key": ",".join(keys[i:i + 500])}) or {}
            for v in d.values():
                if isinstance(v, dict) and v.get("instrument_token"):
                    out[v["instrument_token"]] = v
        return out

    def option_chain(self, underlying_key: str, expiry_date: str) -> list:
        """GET /v2/option/chain?instrument_key=...&expiry_date=YYYY-MM-DD"""
        return self.get("/v2/option/chain", {"instrument_key": underlying_key, "expiry_date": expiry_date}) or []
