"""A tiny in-process fake of the Upstox REST API (httpx.MockTransport) for credential-free tests.
Response shapes follow the official docs (candles newest-first for intraday, keyed quotes, chain rows)."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import unquote

import httpx
import numpy as np

IST_OFF = "+05:30"
FIXTURE = Path(__file__).parent / "fixtures" / "upstox_instruments_small.json"
BASE = {"NSE_EQ|INE002A01018": 1500.0, "NSE_EQ|INE467B01029": 3100.0, "NSE_INDEX|Nifty 50": 26000.0,
        "NSE_INDEX|India VIX": 13.0, "NSE_INDEX|Nifty Energy": 35000.0, "NSE_INDEX|Nifty IT": 36000.0}


def _rng(*parts):
    return np.random.default_rng(int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:8], 16))


def _base(key):
    if key in BASE:
        return BASE[key]
    return 26100.0 if key in NIFTY_FUTS else 1510.0


NIFTY_FUTS = set()
for r in json.loads(FIXTURE.read_text()):
    if r.get("instrument_type") == "FUT" and r.get("underlying_symbol") == "NIFTY":
        NIFTY_FUTS.add(r["instrument_key"])


def bars_for_day(key, d: date, until: datetime | None = None):
    g = _rng(key, d.isoformat())
    px = _base(key) * (1 + g.normal(0, 0.01))
    oi = 1e5 * g.uniform(0.8, 1.2)
    out = []
    t = datetime.combine(d, time(9, 15))
    for k in range(75):
        ts = t + timedelta(minutes=5 * k)
        if until is not None and ts > until.replace(tzinfo=None):
            break
        o = px
        c = o * (1 + g.normal(0, 0.0015))
        h, lo = max(o, c) * 1.0007, min(o, c) * 0.9993
        vol = 0 if "INDEX" in key else int(g.uniform(1e4, 5e4))
        is_oi = key.startswith("NSE_FO")
        oi = oi * (1 + g.normal(0, 0.002)) if is_oi else 0
        out.append([ts.strftime("%Y-%m-%dT%H:%M:%S") + IST_OFF, round(o, 2), round(h, 2), round(lo, 2), round(c, 2), vol, round(oi)])
        px = c
    return out


def weekdays(a: date, b: date):
    d = a
    while d <= b:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


class FakeUpstox:
    def __init__(self, now: datetime, fail: dict | None = None, token="test-token-123"):
        self.now, self.fail, self.token = now, fail or {}, token
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        self.calls.append(path)
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"status": "error", "errors": [{"errorCode": "UDAPI100050",
                                  "message": "Invalid token used to access API"}]})
        for frag, status in self.fail.items():
            if frag in path or frag in str(request.url):
                return httpx.Response(status, json={"status": "error", "errors": [{"errorCode": "UDAPI_TEST", "message": "boom"}]})
        if path.startswith("/v3/historical-candle/intraday/"):
            key = path.split("/")[4]
            today = self.now.date()
            c = bars_for_day(key, today, self.now) if today.weekday() < 5 else []
            return httpx.Response(200, json={"status": "success", "data": {"candles": list(reversed(c))}})
        if path.startswith("/v3/historical-candle/"):
            parts = path.split("/")
            key, unit, to_d, from_d = parts[3], parts[4], date.fromisoformat(parts[6]), date.fromisoformat(parts[7])
            out = []
            for d in weekdays(from_d, to_d):
                b = bars_for_day(key, d)
                if unit == "days":
                    out.append([d.isoformat() + "T00:00:00" + IST_OFF, b[0][1], max(x[2] for x in b), min(x[3] for x in b),
                                b[-1][4], sum(x[5] for x in b), b[-1][6]])
                else:
                    out.extend(b)
            return httpx.Response(200, json={"status": "success", "data": {"candles": list(reversed(out))}})
        if path == "/v3/market-quote/ltp":
            keys = request.url.params["instrument_key"].split(",")
            return httpx.Response(200, json={"status": "success", "data": {
                f"SYM:{i}": {"last_price": _base(k), "instrument_token": k, "ltq": 1, "volume": 100, "cp": _base(k) * 0.99}
                for i, k in enumerate(keys)}})
        if path == "/v2/option/chain":
            spot = _base(request.url.params["instrument_key"])
            rows = []
            for k in range(1400, 1610, 10):
                rows.append({"expiry": request.url.params["expiry_date"], "pcr": 1.0, "strike_price": float(k),
                             "underlying_key": request.url.params["instrument_key"], "underlying_spot_price": spot,
                             "call_options": {"instrument_key": f"NSE_FO|C{k}", "market_data": {
                                 "ltp": max(spot - k, 0) + 10, "volume": 5000, "oi": 20000 + k, "close_price": 10,
                                 "bid_price": 9.9, "bid_qty": 500, "ask_price": 10.1, "ask_qty": 500, "prev_oi": 18000 + k},
                                 "option_greeks": {"vega": 1, "theta": -1, "gamma": 0.001, "delta": 0.5, "iv": 24.5, "pop": 40}},
                             "put_options": {"instrument_key": f"NSE_FO|P{k}", "market_data": {
                                 "ltp": max(k - spot, 0) + 10, "volume": 5000, "oi": 25000 + k, "close_price": 10,
                                 "bid_price": 9.9, "bid_qty": 500, "ask_price": 10.1, "ask_qty": 500, "prev_oi": 21000 + k},
                                 "option_greeks": {"vega": 1, "theta": -1, "gamma": 0.001, "delta": -0.5, "iv": 26.0, "pop": 40}}})
            return httpx.Response(200, json={"status": "success", "data": rows})
        return httpx.Response(404, json={"status": "error", "errors": [{"errorCode": "NF", "message": path}]})
