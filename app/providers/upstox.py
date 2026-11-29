"""UpstoxProvider: live/near-real-time MarketSnapshot from the Upstox REST APIs.

Verified against the official docs (Nov 2026); URLs are listed in README "Upstox API references".

Per refresh (default every 150 s):
  - today's 5m candles  GET /v3/historical-candle/intraday/{key}/minutes/5        (one call per instrument)
    for 50 stocks + 50 near-month stock futures (price + OI) + Nifty near-month future + India VIX + sector indexes
  - one batched LTP     GET /v3/market-quote/ltp?instrument_key=k1,k2,...         (<= 500 keys per call)
  - option chains       GET /v2/option/chain?instrument_key=<stock key>&expiry_date=YYYY-MM-DD
    for the nearest UPSTOX_OPTION_EXPIRIES monthly expiries, at most every UPSTOX_CHAIN_REFRESH_SECONDS
Once per day (cached in memory):
  - instrument master (NSE.json.gz) for key resolution
  - prior 5m candles    GET /v3/historical-candle/{key}/minutes/5/{to}/{from}     (<= 1 month range)
  - daily candles       GET /v3/historical-candle/{key}/days/1/{to}/{from}

Rate budget: Upstox limits are per API per user (50/s, 500/min, 2000/30 min for these APIs). At 150 s the
intraday API gets ~116 calls x 12 refreshes = ~1,400 per 30 min; chains ~100 per 5 min = ~600 per 30 min.
The client enforces UPSTOX_RATE_* per API group and backs off on 429.

Graceful degradation: a failure for one symbol (or one of its parts) never kills the refresh. Missing
futures/chain -> those strategies return NA ("Data missing"); no candles -> the symbol is listed in
snapshot.errors and left out of results. A 401 aborts the refresh with "token expired, regenerate".
"""
from __future__ import annotations

import json
import logging
import time as _time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ..market_calendar import IST, SESSION_CLOSE, SESSION_OPEN
from .base import DataProvider, IndexData, MarketSnapshot, OptionChain, SymbolData
from .upstox_auth import resolve_token
from .upstox_client import UpstoxAuthError, UpstoxClient, UpstoxError
from .upstox_instruments import InstrumentMaster

log = logging.getLogger(__name__)

CANDLE_COLS = ["ts", "open", "high", "low", "close", "volume", "oi"]
LAST_BAR_START = time(15, 25)
BASELINE_WINDOW = (time(9, 30), time(9, 45))


# ----------------------------------------------------------------------------- parsing helpers
def candles_to_df(candles: List[list]) -> pd.DataFrame:
    """Upstox candle arrays [ts ISO+05:30, open, high, low, close, volume, oi] -> ascending DataFrame
    (intraday responses come newest-first). ts is tz-aware Asia/Kolkata, candle START time."""
    if not candles:
        return pd.DataFrame({c: pd.Series(dtype="float64") for c in CANDLE_COLS}).assign(
            ts=pd.Series(dtype="datetime64[ns, Asia/Kolkata]"))
    rows = [list(c[:7]) + [np.nan] * (7 - len(c[:7])) for c in candles]
    df = pd.DataFrame(rows, columns=CANDLE_COLS)
    df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(IST)
    for c in CANDLE_COLS[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)


def closed_session_bars(df: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """Keep 5m candles that start inside the session (09:15..15:25) and have closed by `now`."""
    if df.empty:
        return df
    t = df["ts"].dt.time
    keep = (t >= SESSION_OPEN) & (t <= LAST_BAR_START) & (df["ts"] + pd.Timedelta(minutes=5) <= now)
    return df[keep].reset_index(drop=True)


def daily_from_candles(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "oi"])
    out = df.copy()
    out["date"] = out["ts"].dt.date
    return out[["date", "open", "high", "low", "close", "volume", "oi"]].reset_index(drop=True)


def merge_bars(*frames: Optional[pd.DataFrame]) -> pd.DataFrame:
    fs = [f for f in frames if f is not None and not f.empty]
    if not fs:
        return candles_to_df([])
    return pd.concat(fs, ignore_index=True).sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)


def chain_to_table(rows: List[dict]) -> Tuple[pd.DataFrame, Optional[float]]:
    """/v2/option/chain rows -> OptionChain table columns (+ prev OI). Returns (table, underlying spot)."""
    recs, spot = [], None
    for r in rows or []:
        spot = r.get("underlying_spot_price") or spot
        c = (r.get("call_options") or {})
        p = (r.get("put_options") or {})
        cm, pm = c.get("market_data") or {}, p.get("market_data") or {}
        cg, pg = c.get("option_greeks") or {}, p.get("option_greeks") or {}
        recs.append({
            "strike": float(r.get("strike_price") or 0),
            "call_oi": float(cm.get("oi") or 0), "put_oi": float(pm.get("oi") or 0),
            "call_prev_oi": float(cm.get("prev_oi") or 0), "put_prev_oi": float(pm.get("prev_oi") or 0),
            "call_ltp": float(cm.get("ltp") or 0), "call_bid": float(cm.get("bid_price") or 0),
            "call_ask": float(cm.get("ask_price") or 0), "call_volume": float(cm.get("volume") or 0),
            "put_ltp": float(pm.get("ltp") or 0), "put_bid": float(pm.get("bid_price") or 0),
            "put_ask": float(pm.get("ask_price") or 0), "put_volume": float(pm.get("volume") or 0),
            "call_iv": float(cg.get("iv") or 0), "put_iv": float(pg.get("iv") or 0),
            "call_delta": cg.get("delta"), "put_delta": pg.get("delta"),
            "call_key": c.get("instrument_key"), "put_key": p.get("instrument_key"),
        })
    t = pd.DataFrame(recs)
    if t.empty:
        return t, spot
    t = t[t["strike"] > 0].sort_values("strike").reset_index(drop=True)
    ref = float(spot) if spot else float(t["strike"].median())
    # OTM-side IV per strike (calls above spot, puts below); fall back to the other side if missing
    otm = np.where(t["strike"] >= ref, t["call_iv"], t["put_iv"])
    oth = np.where(t["strike"] >= ref, t["put_iv"], t["call_iv"])
    iv = np.where(otm > 0, otm, oth)
    if len(iv) and np.nanmax(iv) > 0 and np.nanmax(iv) < 3:   # fraction -> percent, defensive
        iv = iv * 100
    t["iv"] = np.where(iv > 0, iv, np.nan)
    return t, (float(spot) if spot else None)


def hv_percentile(daily: pd.DataFrame, window: int = 20, lookback: int = 252) -> Optional[float]:
    """IV-Rank proxy: percentile of today's HV20 within the last year of HV20 values."""
    if daily is None or len(daily) < window + 30:
        return None
    r = np.log(daily["close"].astype(float)).diff()
    hv = (r.rolling(window).std() * np.sqrt(252)).dropna().iloc[-lookback:]
    if len(hv) < 30:
        return None
    return float((hv <= hv.iloc[-1]).mean() * 100)


# ----------------------------------------------------------------------------- provider
class UpstoxProvider(DataProvider):
    name = "upstox"

    def __init__(self, settings, transport=None, now: Optional[Callable[[], datetime]] = None,
                 sleep: Callable[[float], None] = _time.sleep, instrument_get: Optional[Callable[[str], bytes]] = None,
                 start_feed: bool = True):
        self.s = settings
        self.now = now or (lambda: datetime.now(IST))
        cfg = json.loads(Path(settings.CONSTITUENTS_PATH).read_text())
        cons = cfg["constituents"]
        if settings.UPSTOX_SYMBOLS:
            want = {x.strip().upper() for x in settings.UPSTOX_SYMBOLS.split(",") if x.strip()}
            cons = [c for c in cons if c["symbol"].upper() in want]
        self.constituents, self.index_cfg = cons, cfg["index"]
        self.client = UpstoxClient(
            self._token, base_url=settings.UPSTOX_BASE_URL, timeout=settings.UPSTOX_TIMEOUT_SECONDS,
            max_retries=settings.UPSTOX_MAX_RETRIES, backoff_base=settings.UPSTOX_BACKOFF_BASE_SECONDS,
            rate_per_second=settings.UPSTOX_RATE_PER_SECOND, rate_per_minute=settings.UPSTOX_RATE_PER_MINUTE,
            rate_per_30min=settings.UPSTOX_RATE_PER_30MIN, rate_max_wait=settings.UPSTOX_RATE_MAX_WAIT_SECONDS,
            transport=transport, sleep=sleep)
        self.cache_dir = Path(settings.UPSTOX_CACHE_DIR)
        self.master = InstrumentMaster(settings.UPSTOX_INSTRUMENTS_URL, self.cache_dir,
                                       settings.UPSTOX_INSTRUMENTS_REFRESH_AFTER, http_get=instrument_get, now=self.now)
        self._hist_day: Optional[date] = None
        self._hist5: Dict[str, pd.DataFrame] = {}
        self._daily: Dict[str, pd.DataFrame] = {}
        self._hist_err: Dict[str, str] = {}
        self._chain_cache: Dict[Tuple[str, date], Tuple[float, list]] = {}
        self._oi_base: Dict[str, Dict[str, Any]] = {}
        self._oi_base_day: Optional[date] = None
        self.token_source: Optional[str] = None
        self.token_expires: Optional[datetime] = None
        self.last_meta: Dict[str, Any] = {}
        self.feed = None
        self._start_feed = start_feed and settings.UPSTOX_WEBSOCKET_ENABLED

    # ------------------------------------------------------------------ auth / status
    def _token(self) -> str:
        tok, src, exp = resolve_token(self.s, self.now())
        self.token_source, self.token_expires = src, exp
        return tok

    def status(self) -> Dict[str, Any]:
        st = self.client.stats
        return {
            "provider": "upstox",
            "token_source": self.token_source,
            "token_expires_at": self.token_expires.isoformat() if self.token_expires else None,
            "instruments_loaded_at": self.master.loaded_at.isoformat() if self.master.loaded_at else None,
            "instruments_warning": self.master.stale_warning,
            "history_day": self._hist_day.isoformat() if self._hist_day else None,
            "symbols_configured": len(self.constituents),
            "requests": dict(st["requests"]), "retries": st["retries"], "http_429": st["http_429"],
            "http_5xx": st["http_5xx"], "request_errors": st["errors"],
            "rate_limit_wait_s": round(sum(l.waited_s for l in self.client._limiters.values()), 1),
            "websocket": self.feed.status() if self.feed else ({"state": "disabled"} if not self.s.UPSTOX_WEBSOCKET_ENABLED else {"state": "not started"}),
            **{k: v for k, v in self.last_meta.items() if k in ("market_status", "session_date", "data_label")},
        }

    def close(self):
        if self.feed:
            self.feed.stop()
        self.client.close()

    # ------------------------------------------------------------------ helpers
    def _parallel(self, fn: Callable, items: List) -> Dict[Any, Any]:
        out: Dict[Any, Any] = {}
        if not items:
            return out
        with ThreadPoolExecutor(max_workers=max(1, self.s.UPSTOX_MAX_CONCURRENCY)) as ex:
            futs = {ex.submit(fn, it): it for it in items}
            for f, it in futs.items():
                try:
                    out[it] = f.result()
                except Exception as exc:   # noqa: BLE001 - recorded per item
                    out[it] = exc
        for v in out.values():
            if isinstance(v, UpstoxAuthError):
                raise v
        return out

    def _resolve(self, today: date) -> Dict[str, Any]:
        m = self.master
        r: Dict[str, Any] = {"symbols": {}, "errors": {}, "sectors": {}}
        for c in self.constituents:
            sym = c["symbol"]
            eq = m.equity_key(sym)
            if not eq:
                r["errors"][sym] = "instrument key not found in Upstox master (symbol renamed or delisted?)"
                continue
            fut = m.future(sym, today) if self.s.UPSTOX_FETCH_FUTURES else None
            if fut and fut.expiry == today:              # roll to next month on expiry day
                fut = m.future(sym, today, 1) or fut
            exps = m.option_expiries(sym, today, self.s.UPSTOX_OPTION_EXPIRIES) if self.s.UPSTOX_FETCH_OPTION_CHAIN else []
            r["symbols"][sym] = {"cfg": c, "eq": eq, "fut": fut, "expiries": exps}
        nf = m.future(self.index_cfg.get("symbol", "NIFTY"), today)
        if nf and nf.expiry == today:
            nf = m.future("NIFTY", today, 1) or nf
        if nf is None:
            raise UpstoxError("Nifty near-month future not found in the instrument master")
        r["nifty_fut"] = nf.key
        r["nifty_index"] = m.index_key("NIFTY 50")
        r["vix"] = m.index_key("INDIA VIX")
        for name in sorted({c["sector_index"] for c in self.constituents if c.get("sector_index")}):
            k = m.index_key(name)
            if k:
                r["sectors"][name] = k
            else:
                log.warning("sector index %s not found in Upstox master; rel-strength uses no sector", name)
        return r

    def _ensure_history(self, res: Dict[str, Any], today: date) -> None:
        if self._hist_day != today:
            self._hist5, self._daily, self._hist_err, self._hist_day = {}, {}, {}, today
        to = today - timedelta(days=1)
        k5 = [v["eq"] for v in res["symbols"].values()] + [v["fut"].key for v in res["symbols"].values() if v["fut"]]
        k5 += [res["nifty_fut"]] + ([res["vix"]] if res["vix"] else []) + list(res["sectors"].values())
        kd = [v["eq"] for v in res["symbols"].values()] + [res["nifty_fut"]] + list(res["sectors"].values())
        need5 = [k for k in dict.fromkeys(k5) if k not in self._hist5]
        needd = [k for k in dict.fromkeys(kd) if k not in self._daily]
        f5 = (to - timedelta(days=self.s.UPSTOX_HISTORY_DAYS_5M - 1)).isoformat()
        fd = (to - timedelta(days=self.s.UPSTOX_DAILY_HISTORY_DAYS)).isoformat()
        r5 = self._parallel(lambda k: candles_to_df(self.client.historical_candles(k, "minutes", 5, to.isoformat(), f5)), need5)
        rd = self._parallel(lambda k: daily_from_candles(candles_to_df(self.client.historical_candles(k, "days", 1, to.isoformat(), fd))), needd)
        for k, v in r5.items():
            if isinstance(v, Exception):
                self._hist_err[k] = f"5m history: {v}"     # retried next refresh
            else:
                self._hist5[k] = v
        for k, v in rd.items():
            if isinstance(v, Exception):
                self._hist_err[k] = f"daily history: {v}"
            else:
                self._daily[k] = v

    # ------------------------------------------------------------------ option chains
    def _baseline_file(self, d: date) -> Path:
        return self.cache_dir / f"oi_baseline_{d.isoformat()}.json"

    def _load_baselines(self, d: date):
        if self._oi_base_day == d:
            return
        self._oi_base_day, self._oi_base = d, {}
        f = self._baseline_file(d)
        if f.exists():
            try:
                self._oi_base = json.loads(f.read_text())
            except Exception:
                self._oi_base = {}

    def _save_baselines(self, d: date):
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._baseline_file(d).write_text(json.dumps(self._oi_base))
        except OSError as exc:
            log.warning("could not persist OI baseline: %s", exc)

    def _apply_baseline(self, sym: str, exp: date, t: pd.DataFrame, now: datetime, session_date: date,
                        fetched_at: datetime) -> Tuple[pd.DataFrame, str]:
        key = f"{sym}|{exp.isoformat()}"
        base = self._oi_base.get(key)
        in_window = (session_date == now.date() and BASELINE_WINDOW[0] <= fetched_at.time() < BASELINE_WINDOW[1])
        if base is None and in_window:
            base = {"at": fetched_at.strftime("%H:%M"),
                    "strikes": {str(k): [c, p] for k, c, p in zip(t["strike"], t["call_oi"], t["put_oi"])}}
            self._oi_base[key] = base
            self._save_baselines(session_date)
        t = t.copy()
        if base:
            m = base["strikes"]
            t["call_oi_base"] = [m.get(str(k), [c, p])[0] for k, c, p in zip(t["strike"], t["call_oi"], t["put_oi"])]
            t["put_oi_base"] = [m.get(str(k), [c, p])[1] for k, c, p in zip(t["strike"], t["call_oi"], t["put_oi"])]
            return t, f"OI baseline: snapshot at {base['at']} IST"
        t["call_oi_base"], t["put_oi_base"] = t["call_prev_oi"], t["put_prev_oi"]
        return t, "OI baseline: prior-day OI (no 09:30-09:45 snapshot captured this session)"

    def _fetch_chains(self, res: Dict[str, Any], now: datetime) -> Dict[Tuple[str, date], Any]:
        due = []
        mono = _time.monotonic()
        need_baseline = BASELINE_WINDOW[0] <= now.time() < BASELINE_WINDOW[1]
        for sym, v in res["symbols"].items():
            for exp in v["expiries"]:
                c = self._chain_cache.get((sym, exp))
                has_base = f"{sym}|{exp.isoformat()}" in self._oi_base
                if c is None or mono - c[0] >= self.s.UPSTOX_CHAIN_REFRESH_SECONDS or (need_baseline and not has_base):
                    due.append((sym, exp))
        got = self._parallel(lambda it: self.client.option_chain(res["symbols"][it[0]]["eq"], it[1].isoformat()), due)
        errs = {}
        for it, v in got.items():
            if isinstance(v, Exception):
                errs[it] = str(v)
            else:
                self._chain_cache[it] = (mono, v, now)
        return errs

    # ------------------------------------------------------------------ IV rank storage
    def _iv_rank(self, sym: str, iv_now: Optional[float], session_date: date, live_day: bool,
                 daily: pd.DataFrame) -> Tuple[Optional[float], bool]:
        f = self.cache_dir / "iv_history.json"
        hist: Dict[str, Dict[str, float]] = {}
        try:
            if f.exists():
                hist = json.loads(f.read_text())
        except Exception:
            hist = {}
        h = hist.setdefault(sym, {})
        if iv_now and live_day:
            h[session_date.isoformat()] = round(float(iv_now), 3)
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                f.write_text(json.dumps(hist))
            except OSError:
                pass
        vals = [v for k, v in sorted(h.items())][-252:]
        if iv_now and len(vals) >= self.s.UPSTOX_IV_RANK_MIN_DAYS:
            lo, hi = min(vals), max(vals)
            return (float((iv_now - lo) / (hi - lo) * 100) if hi > lo else 50.0), False
        p = hv_percentile(daily)
        return p, p is not None

    # ------------------------------------------------------------------ main
    def get_snapshot(self) -> MarketSnapshot:
        now = self.now()
        today = now.date()
        self._token()                              # fail fast with a clear auth message
        self.master.ensure()
        res = self._resolve(today)
        errors: Dict[str, str] = dict(res["errors"])
        warnings: Dict[str, List[str]] = {}
        self._ensure_history(res, today)
        if self._start_feed and self.feed is None:
            self._start_live_feed(res)

        syms = res["symbols"]
        keys = [v["eq"] for v in syms.values()] + [v["fut"].key for v in syms.values() if v["fut"]]
        keys += [res["nifty_fut"]] + ([res["vix"]] if res["vix"] else []) + list(res["sectors"].values())
        keys = list(dict.fromkeys(keys))
        intr = self._parallel(lambda k: closed_session_bars(candles_to_df(self.client.intraday_candles(k, "minutes", 5)), now), keys)
        try:
            quotes = self.client.ltp([v["eq"] for v in syms.values()] + [v["fut"].key for v in syms.values() if v["fut"]]
                                     + [k for k in (res["vix"], res["nifty_fut"], res.get("nifty_index")) if k])
        except UpstoxAuthError:
            raise
        except UpstoxError as exc:
            quotes = {}
            warnings.setdefault("_market", []).append(f"LTP quotes unavailable: {exc}")

        def series(k: str) -> pd.DataFrame:
            today_df = intr.get(k)
            if isinstance(today_df, Exception):
                raise today_df
            return merge_bars(closed_session_bars(self._hist5.get(k, candles_to_df([])), now), today_df)

        # ---- Nifty (near-month future: has volume and OI) defines the session
        try:
            n5 = series(res["nifty_fut"])
        except UpstoxError as exc:
            raise UpstoxError(f"Nifty future candles unavailable: {exc}") from exc
        if n5.empty:
            raise UpstoxError("no Nifty future candles returned (market data unavailable?)")
        session_date = n5["ts"].dt.date.max()
        last_ts = n5.loc[n5["ts"].dt.date == session_date, "ts"].max()
        as_of = (last_ts + pd.Timedelta(minutes=5)).to_pydatetime()
        nd = self._daily.get(res["nifty_fut"], daily_from_candles(candles_to_df([])))
        nifty = IndexData("NIFTY", n5, nd, True)

        open_now = today.weekday() < 5 and SESSION_OPEN <= now.time() < SESSION_CLOSE
        if session_date == today and open_now:
            status, label = "live", "Upstox live (REST, closed 5m candles)"
        elif session_date == today:
            status, label = "closed", f"Upstox — market closed, today's session {today.isoformat()}"
        else:
            status = "last_session"
            label = f"Upstox — market closed, showing last session {session_date.isoformat()}"
            if open_now:
                label += " (no closed candle yet today, or exchange holiday)"
        live_day = session_date == today

        sectors: Dict[str, IndexData] = {}
        for name, k in res["sectors"].items():
            try:
                s5 = series(k)
                if not s5.empty:
                    sectors[name] = IndexData(name, s5, self._daily.get(k, daily_from_candles(candles_to_df([]))), False)
            except UpstoxError as exc:
                warnings.setdefault("_market", []).append(f"sector {name}: {exc}")
        vix = None
        if res["vix"]:
            try:
                v5 = series(res["vix"])
                v5 = v5[v5["ts"].dt.date == session_date]
                vix = v5[["ts", "close"]].reset_index(drop=True) if not v5.empty else None
            except UpstoxError as exc:
                warnings.setdefault("_market", []).append(f"India VIX: {exc}")

        chain_errs = self._fetch_chains(res, now) if self.s.UPSTOX_FETCH_OPTION_CHAIN else {}
        self._load_baselines(session_date)
        ticks = self.feed.snapshot() if self.feed else {}

        symbols: Dict[str, SymbolData] = {}
        for sym, v in syms.items():
            c, w = v["cfg"], []
            try:
                i5 = series(v["eq"])
                if i5.empty or not (i5["ts"].dt.date == session_date).any():
                    errors[sym] = f"no 5m candles for session {session_date}" + (
                        f" ({self._hist_err[v['eq']]})" if v["eq"] in self._hist_err else "")
                    continue
                i5 = i5[i5["ts"] <= last_ts].reset_index(drop=True)
                daily = self._daily.get(v["eq"])
                if daily is None or daily.empty:
                    errors[sym] = "daily history unavailable" + (f" ({self._hist_err.get(v['eq'])})" if v["eq"] in self._hist_err else "")
                    continue
                sd = SymbolData(symbol=sym, sector=c["sector"], sector_index=c.get("sector_index"),
                                intraday=i5[["ts", "open", "high", "low", "close", "volume"]], daily=daily)
                # futures price + OI
                if v["fut"]:
                    try:
                        f5 = series(v["fut"].key)
                        prev = f5[f5["ts"].dt.date < session_date]
                        cur = f5[(f5["ts"].dt.date == session_date) & (f5["ts"] <= last_ts)]
                        if cur.empty or prev.empty or cur["oi"].fillna(0).eq(0).all():
                            w.append("futures OI/price incomplete")
                        else:
                            sd.fut = cur[["ts", "close", "oi"]].reset_index(drop=True)
                            sd.fut_prev_close = float(prev["close"].iloc[-1])
                            sd.fut_prev_oi = float(prev["oi"].iloc[-1]) or None
                    except UpstoxError as exc:
                        w.append(f"futures: {exc}")
                # option chains
                spot = float(i5["close"].iloc[-1])
                for exp in v["expiries"]:
                    if (sym, exp) in chain_errs and (sym, exp) not in self._chain_cache:
                        w.append(f"chain {exp}: {chain_errs[(sym, exp)]}")
                        continue
                    cached = self._chain_cache.get((sym, exp))
                    if not cached:
                        continue
                    t, _spot = chain_to_table(cached[1])
                    if t.empty:
                        w.append(f"chain {exp}: empty response (not offered for this stock/expiry?)")
                        continue
                    t, note = self._apply_baseline(sym, exp, t, now, session_date, cached[2])
                    sd.chains[exp] = OptionChain(exp, t, baseline_note=note)
                if sd.chains:
                    near = min(sd.chains)
                    t = sd.chains[near].table
                    atm = t.iloc[int((t["strike"] - spot).abs().idxmin())]
                    sd.iv_now = float(atm["iv"]) if pd.notna(atm["iv"]) else None
                    sd.strike_step = self.master.strike_step(sym, near, spot)
                sd.iv_rank, sd.iv_rank_is_proxy = self._iv_rank(sym, sd.iv_now, session_date, live_day, daily)
                # display-only live quote (REST LTP, overlaid by WebSocket ticks when enabled)
                q = quotes.get(v["eq"])
                live = {"ltp": q.get("last_price"), "cp": q.get("cp"), "volume": q.get("volume"), "source": "rest_ltp"} if q else {}
                if v["eq"] in ticks:
                    live.update({k: x for k, x in ticks[v["eq"]].items() if k != "received_at"})
                    live["source"] = "websocket"
                fq = ticks.get(v["fut"].key) if v["fut"] else None
                if fq and fq.get("oi") is not None:
                    live["fut_oi"] = fq["oi"]
                sd.live = live or None
                symbols[sym] = sd
            except UpstoxAuthError:
                raise
            except Exception as exc:   # noqa: BLE001 - never let one symbol kill the refresh
                log.warning("upstox: %s skipped: %s", sym, exc)
                errors[sym] = f"{type(exc).__name__}: {exc}"
            if w:
                warnings[sym] = w

        idx_q = quotes.get(res["nifty_index"]) if res.get("nifty_index") else None
        nifty_idx_chg = None
        if idx_q and idx_q.get("last_price") and idx_q.get("cp"):
            try:
                nifty_idx_chg = (float(idx_q["last_price"]) / float(idx_q["cp"]) - 1.0) * 100.0
            except (TypeError, ValueError, ZeroDivisionError):
                nifty_idx_chg = None
        meta = {"market_status": status, "data_label": label, "session_date": session_date.isoformat(),
                "fetched_at": now.isoformat(), "symbols_ok": len(symbols), "symbols_errored": len(errors),
                "nifty_instrument": res["nifty_fut"], "websocket": self.feed.status()["state"] if self.feed else "disabled",
                "nifty_index_change_pct": nifty_idx_chg,
                "nifty_index_ltp": None if not idx_q else idx_q.get("last_price")}
        self.last_meta = meta
        if not symbols:
            raise UpstoxError(f"no symbol could be built ({len(errors)} errors), e.g. {next(iter(errors.items()), ('', ''))}")
        return MarketSnapshot(as_of=as_of, session_date=session_date, symbols=symbols, nifty=nifty, sectors=sectors,
                              vix=vix, ban_list=set(), results_calendar={}, source="upstox",
                              errors=errors, warnings=warnings, meta=meta)

    # ------------------------------------------------------------------ WebSocket (optional)
    def _start_live_feed(self, res: Dict[str, Any]):
        from .upstox_stream import UpstoxLiveFeed
        syms = res["symbols"].values()
        base_keys = [v["eq"] for v in syms] + [v["fut"].key for v in syms if v["fut"]]
        base_keys += [k for k in (res["nifty_fut"], res["vix"]) if k]
        subs = {self.s.UPSTOX_WEBSOCKET_MODE: base_keys}
        if self.s.UPSTOX_WEBSOCKET_OPTION_GREEKS:
            opt = []
            for sym, v in res["symbols"].items():
                if not v["expiries"]:
                    continue
                spot = None
                h = self._hist5.get(v["eq"])
                if h is not None and not h.empty:
                    spot = float(h["close"].iloc[-1])
                cons = self.master.options.get(sym.upper(), {}).get(v["expiries"][0], [])
                if spot and cons:
                    k = min({c.strike for c in cons}, key=lambda s: abs(s - spot))
                    opt += [c.key for c in cons if c.strike == k]
            subs["option_greeks"] = opt

        def authorize() -> str:
            d = self.client.get("/v3/feed/market-data-feed/authorize") or {}
            url = d.get("authorized_redirect_uri") or d.get("authorizedRedirectUri")
            if not url:
                raise UpstoxError("feed authorize returned no URL")
            return url

        self.feed = UpstoxLiveFeed(authorize, subs)
        self.feed.start()
