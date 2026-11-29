#!/usr/bin/env python
"""Verify live Upstox access without starting the server.

    .venv/bin/python scripts/upstox_check.py [--symbol RELIANCE]

Prints: token source/expiry (never the token), the resolved instrument keys, an LTP quote, today's and prior
5m candle counts, the near-month future's OI, India VIX, and the option-chain size. Exit code 0 = all good.
Uses about 7 API calls.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.market_calendar import IST  # noqa: E402
from app.providers.upstox import candles_to_df, closed_session_bars  # noqa: E402
from app.providers.upstox_auth import resolve_token  # noqa: E402
from app.providers.upstox_client import UpstoxAuthError, UpstoxClient, UpstoxError  # noqa: E402
from app.providers.upstox_instruments import InstrumentMaster  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="RELIANCE")
    a = ap.parse_args()
    s = Settings()
    now = datetime.now(IST)
    ok = True
    try:
        _, src, exp = resolve_token(s, now)
        print(f"token: {src}" + (f", expires {exp:%d %b %H:%M} IST" if exp else " (expiry unknown for .env tokens; ~03:30 IST)"))
        m = InstrumentMaster(s.UPSTOX_INSTRUMENTS_URL, s.UPSTOX_CACHE_DIR, s.UPSTOX_INSTRUMENTS_REFRESH_AFTER)
        m.ensure()
        eq = m.equity_key(a.symbol)
        fut = m.future(a.symbol, now.date())
        exps = m.option_expiries(a.symbol, now.date(), 1)
        vix = m.index_key("INDIA VIX")
        print(f"instrument master: {m.cache_file} ({'stale: ' + m.stale_warning if m.stale_warning else 'fresh'})")
        print(f"{a.symbol}: equity {eq}, future {fut.key if fut else None} ({fut.expiry if fut else '-'}), "
              f"option expiries {[e.isoformat() for e in exps]}")
        if not eq:
            print("symbol not found in the instrument master")
            return 1
        c = UpstoxClient(lambda: resolve_token(s)[0], base_url=s.UPSTOX_BASE_URL, timeout=s.UPSTOX_TIMEOUT_SECONDS)
        q = c.ltp([k for k in (eq, fut.key if fut else None, vix) if k])
        e = q.get(eq, {})
        print(f"LTP quote {a.symbol}: last_price={e.get('last_price')} prev_close={e.get('cp')} volume={e.get('volume')}")
        today = closed_session_bars(candles_to_df(c.intraday_candles(eq, "minutes", 5)), now)
        print(f"today's closed 5m candles: {len(today)}" + (f" (last {today['ts'].iloc[-1]:%H:%M} IST)" if len(today) else
                                                          " (market closed / not opened yet)"))
        to = now.date() - timedelta(days=1)
        hist = candles_to_df(c.historical_candles(eq, "minutes", 5, to.isoformat(), (to - timedelta(days=6)).isoformat()))
        print(f"prior 5m candles (last 7 days): {len(hist)} across {hist['ts'].dt.date.nunique() if len(hist) else 0} sessions")
        if fut:
            fq = candles_to_df(c.intraday_candles(fut.key, "minutes", 5))
            print(f"future {fut.key}: {len(fq)} intraday candles, latest OI {fq['oi'].iloc[-1] if len(fq) else 'n/a'}")
        if vix:
            print(f"India VIX: {q.get(vix, {}).get('last_price')}")
        if exps:
            rows = c.option_chain(eq, exps[0].isoformat())
            print(f"option chain {exps[0]}: {len(rows)} strikes" + ("" if rows else " (empty: chain not available for this underlying?)"))
        print(f"requests by API: {dict(c.stats['requests'])}")
    except UpstoxAuthError as exc:
        print(f"AUTH: {exc}")
        return 2
    except UpstoxError as exc:
        print(f"Upstox error: {exc}")
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
