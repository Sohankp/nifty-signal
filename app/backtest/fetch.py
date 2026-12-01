"""Load a BarStore from cache, the mock provider, or Upstox (with on-disk cache)."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import pandas as pd

from ..config import PROJECT_DIR, Settings
from ..market_calendar import IST, prev_weekday
from ..providers.mock import MockProvider
from ..providers.upstox import candles_to_df, daily_from_candles, merge_bars
from .config import BacktestConfig
from .store import BarStore, _empty_5m

log = logging.getLogger(__name__)

# 5m historical calls are limited to ~1 month of calendar range.
_MAX_5M_SPAN_DAYS = 27


def month_windows(start: date, end: date, span: int = _MAX_5M_SPAN_DAYS) -> List[Tuple[date, date]]:
    out: List[Tuple[date, date]] = []
    cur = start
    while cur <= end:
        nxt = min(end, cur + timedelta(days=span))
        out.append((cur, nxt))
        cur = nxt + timedelta(days=1)
    return out


def warmup_start(cfg: BacktestConfig) -> date:
    d = cfg.start_date
    left = cfg.warmup_sessions
    while left > 0:
        d = prev_weekday(d)
        left -= 1
    return d


# --------------------------------------------------------------------------- mock extract
def store_from_mock(settings: Settings, cfg: BacktestConfig) -> BarStore:
    """Build a BarStore from MockProvider (full prior sessions + the simulated last day).

    Option chains from the mock are discarded so the backtest path matches the
    historical design (option_chain_walls_pcr is always NA).
    """
    snap = MockProvider(settings).get_snapshot()
    store = BarStore(constituents=json.loads(Path(settings.CONSTITUENTS_PATH).read_text())["constituents"],
                     meta={"source": "mock", "nifty_source": "mock", "nifty_has_volume": True,
                           "as_of": snap.as_of.isoformat(), "session_date": snap.session_date.isoformat()})
    want = set(cfg.symbols) if cfg.symbols else None
    for sym, sd in snap.symbols.items():
        if want and sym not in want:
            continue
        store.equity_5m[sym] = sd.intraday.copy()
        store.equity_daily[sym] = sd.daily.copy()
        if sd.fut is not None and not sd.fut.empty:
            # Mock only supplies today's futures bars; still store what we have.
            store.fut_5m[sym] = sd.fut.copy()
    store.fut_5m["NIFTY"] = snap.nifty.intraday.copy()
    store.nifty_daily = snap.nifty.daily.copy()
    for name, idx in snap.sectors.items():
        store.sector_5m[name] = idx.intraday.copy()
        store.sector_daily[name] = idx.daily.copy()
    store.vix_5m = snap.vix.copy() if snap.vix is not None else _empty_5m()
    if want:
        store.constituents = [c for c in store.constituents if c["symbol"] in want]
    return store


# --------------------------------------------------------------------------- credentials (never print secrets)
def credential_status(settings: Settings) -> dict:
    """Describe whether a usable Upstox token exists, without exposing its value."""
    env_path = PROJECT_DIR / ".env"
    token_path = Path(settings.UPSTOX_TOKEN_FILE)
    info = {
        "env_file_present": env_path.exists(),
        "token_file_present": token_path.exists(),
        "token_file_bytes": token_path.stat().st_size if token_path.exists() else 0,
        "access_token_env_set": bool(settings.UPSTOX_ACCESS_TOKEN),
        "usable": False,
        "source": None,
        "expires_at": None,
        "reason": "no token found",
    }
    try:
        from ..providers.upstox_auth import resolve_token
        tok, source, exp = resolve_token(settings)
        # Do not keep or log the token.
        _ = type(tok), len(tok) if tok else 0
        if tok:
            info["usable"] = True
            info["source"] = source
            info["expires_at"] = exp.isoformat() if exp else None
            info["reason"] = "ok"
            if exp is not None and exp <= datetime.now(IST):
                info["usable"] = False
                info["reason"] = f"token expired at {exp.isoformat()}"
    except Exception as exc:  # noqa: BLE001
        info["reason"] = f"{type(exc).__name__}: {exc}"
        # The exception message must not include the token; our auth helpers do not embed it.
    return info


# --------------------------------------------------------------------------- Upstox fetch
def _historical_chunked(client, key: str, unit: str, interval: int,
                        start: date, end: date, span: int) -> pd.DataFrame:
    frames = []
    for a, b in month_windows(start, end, span):
        raw = client.historical_candles(key, unit, interval, b.isoformat(), a.isoformat())
        frames.append(candles_to_df(raw or []))
    return merge_bars(*frames)


def _stitch_near_month(master, underlying: str, sessions: List[date],
                       bars_by_key: Dict[str, pd.DataFrame],
                       fallback: Optional[pd.DataFrame],
                       warnings: List[str]) -> pd.DataFrame:
    pieces = []
    for d in sessions:
        fut = master.future(underlying, d)
        if fut and fut.expiry == d:
            fut = master.future(underlying, d, 1) or fut
        if fut is None or fut.key not in bars_by_key or bars_by_key[fut.key].empty:
            if fallback is not None and not fallback.empty:
                day = fallback[fallback["ts"].dt.date == d]
                if not day.empty:
                    pieces.append(day)
                    continue
            warnings.append(f"{underlying}: no near-month future bars on {d}")
            continue
        day = bars_by_key[fut.key][bars_by_key[fut.key]["ts"].dt.date == d]
        pieces.append(day)
    if not pieces:
        return _empty_5m()
    return merge_bars(*pieces)


def fetch_upstox(settings: Settings, cfg: BacktestConfig) -> BarStore:
    """Download bars through the existing rate-limited Upstox client and cache them."""
    from ..providers.upstox import UpstoxProvider
    from ..providers.upstox_instruments import InstrumentMaster

    end = cfg.end_date
    start = warmup_start(cfg)
    daily_from = end - timedelta(days=cfg.daily_lookback_days)

    provider = UpstoxProvider(settings, start_feed=False)
    try:
        provider.master.ensure()
        master = provider.master
        client = provider.client
        constituents = json.loads(Path(settings.CONSTITUENTS_PATH).read_text())["constituents"]
        if cfg.symbols:
            want = set(cfg.symbols)
            constituents = [c for c in constituents if c["symbol"] in want]
        warnings: List[str] = []

        # Sessions we *plan* to cover (weekdays); actual trading days come from returned bars.
        planned: List[date] = []
        d = start
        while d <= end:
            if d.weekday() < 5:
                planned.append(d)
            d += timedelta(days=1)

        store = BarStore(constituents=constituents, meta={
            "source": "upstox",
            "replay_start": cfg.start_date.isoformat(),
            "replay_end": end.isoformat(),
            "warmup_start": start.isoformat(),
            "fetched_at": datetime.now(IST).isoformat(),
        })

        def get5(key: str) -> pd.DataFrame:
            return _historical_chunked(client, key, "minutes", 5, start, end, _MAX_5M_SPAN_DAYS)

        def getd(key: str) -> pd.DataFrame:
            raw = client.historical_candles(key, "days", 1, end.isoformat(), daily_from.isoformat())
            return daily_from_candles(candles_to_df(raw or []))

        # --- equities
        eq_keys = {}
        for c in constituents:
            k = master.equity_key(c["symbol"])
            if not k:
                warnings.append(f"{c['symbol']}: equity key not in instrument master")
                continue
            eq_keys[c["symbol"]] = k
        eq5 = provider._parallel(get5, list(eq_keys.values()))
        eqd = provider._parallel(getd, list(eq_keys.values()))
        key_to_sym = {v: k for k, v in eq_keys.items()}
        for key, df in eq5.items():
            sym = key_to_sym[key]
            if isinstance(df, Exception):
                warnings.append(f"{sym} 5m: {type(df).__name__}: {df}")
            else:
                store.equity_5m[sym] = df
        for key, df in eqd.items():
            sym = key_to_sym[key]
            if isinstance(df, Exception):
                warnings.append(f"{sym} daily: {type(df).__name__}: {df}")
            else:
                store.equity_daily[sym] = df

        # --- stock futures (collect every near-month key we can resolve, then stitch)
        fut_keys: Dict[str, set[str]] = {c["symbol"]: set() for c in constituents}
        fut_keys["NIFTY"] = set()
        for d in planned:
            for underlying in list(fut_keys):
                fut = master.future(underlying, d)
                if fut and fut.expiry == d:
                    fut = master.future(underlying, d, 1) or fut
                if fut:
                    fut_keys[underlying].add(fut.key)
        all_fut = sorted({k for keys in fut_keys.values() for k in keys})
        fut_bars = provider._parallel(get5, all_fut)
        bars_by_key: Dict[str, pd.DataFrame] = {}
        for key, df in fut_bars.items():
            if isinstance(df, Exception):
                warnings.append(f"future {key}: {type(df).__name__}: {df}")
            else:
                bars_by_key[key] = df

        actual_sessions = store.sessions_in(start, end)
        if not actual_sessions:
            # fall back to planned if equity fetch failed to populate dates
            actual_sessions = planned

        for underlying, keys in fut_keys.items():
            fallback = None
            if underlying == "NIFTY":
                # If a month is missing from the master (expired), use the index series.
                fallback = None
            store.fut_5m[underlying] = _stitch_near_month(
                master, underlying, actual_sessions, bars_by_key, fallback, warnings)

        # Nifty index as fallback price series when the future cannot be stitched.
        nifty_idx = master.index_key("NIFTY 50")
        nifty_idx_5m = _empty_5m()
        if nifty_idx:
            try:
                nifty_idx_5m = get5(nifty_idx)
                nifty_idx_d = getd(nifty_idx)
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"Nifty index: {type(exc).__name__}: {exc}")
                nifty_idx_d = pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "oi"])
        else:
            nifty_idx_d = pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "oi"])

        if store.fut_5m.get("NIFTY") is None or store.fut_5m["NIFTY"].empty:
            store.fut_5m["NIFTY"] = nifty_idx_5m
            store.nifty_daily = nifty_idx_d
            store.meta["nifty_source"] = "index"
            store.meta["nifty_has_volume"] = False
            warnings.append("Nifty near-month future series missing; using Nifty 50 index (no volume/OI).")
        else:
            store.meta["nifty_source"] = "future"
            store.meta["nifty_has_volume"] = True
            # Daily from the future contract keys, stitched by date, else index daily.
            fut_daily_parts = []
            for key in fut_keys["NIFTY"]:
                try:
                    fut_daily_parts.append(getd(key))
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"Nifty future daily {key}: {type(exc).__name__}: {exc}")
            if fut_daily_parts:
                daily = pd.concat(fut_daily_parts, ignore_index=True)
                daily = daily.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
                store.nifty_daily = daily
            else:
                store.nifty_daily = nifty_idx_d
            # Fill any session without a future bar from the index (expired contract not in master).
            if nifty_idx_5m is not None and not nifty_idx_5m.empty:
                have = set(store.fut_5m["NIFTY"]["ts"].dt.date) if not store.fut_5m["NIFTY"].empty else set()
                missing = [d for d in actual_sessions if d not in have]
                if missing:
                    fill = nifty_idx_5m[nifty_idx_5m["ts"].dt.date.isin(missing)]
                    if not fill.empty:
                        store.fut_5m["NIFTY"] = merge_bars(store.fut_5m["NIFTY"], fill)
                        store.meta["nifty_index_fill_days"] = [d.isoformat() for d in missing]
                        warnings.append(
                            f"Filled {len(missing)} session(s) of Nifty from the index because the "
                            "expired near-month future was not in the instrument master."
                        )

        # --- VIX and sectors
        vix_key = master.index_key("INDIA VIX")
        if vix_key:
            try:
                store.vix_5m = get5(vix_key)
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"VIX: {type(exc).__name__}: {exc}")
        sector_names = sorted({c.get("sector_index") for c in constituents if c.get("sector_index")})
        sec_keys = {}
        for name in sector_names:
            k = master.index_key(name)
            if k:
                sec_keys[name] = k
            else:
                warnings.append(f"sector {name}: not in instrument master")
        if sec_keys:
            s5 = provider._parallel(get5, list(sec_keys.values()))
            sd = provider._parallel(getd, list(sec_keys.values()))
            k2n = {v: k for k, v in sec_keys.items()}
            for key, df in s5.items():
                name = k2n[key]
                if isinstance(df, Exception):
                    warnings.append(f"{name} 5m: {type(df).__name__}: {df}")
                else:
                    store.sector_5m[name] = df
            for key, df in sd.items():
                name = k2n[key]
                if isinstance(df, Exception):
                    warnings.append(f"{name} daily: {type(df).__name__}: {df}")
                else:
                    store.sector_daily[name] = df

        store.meta["warnings"] = warnings
        store.meta["future_keys_resolved"] = {u: sorted(ks) for u, ks in fut_keys.items() if ks}
        return store
    finally:
        provider.close()


def load_or_fetch(settings: Settings, cfg: BacktestConfig) -> BarStore:
    """Use the cache when it covers the requested window, otherwise fetch and save."""
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    if not cfg.force_fetch:
        cached = BarStore.load(cfg.cache_dir)
        if cached is not None and cached.is_complete(cfg.start_date, cfg.end_date,
                                                     list(cfg.symbols) if cfg.symbols else None):
            log.info("backtest cache hit at %s (zero API calls)", cfg.cache_dir)
            cached.meta = {**cached.meta, "cache_hit": True}
            return cached
    if cfg.source == "mock":
        store = store_from_mock(settings, cfg)
    else:
        store = fetch_upstox(settings, cfg)
    store.save(cfg.cache_dir)
    return store
