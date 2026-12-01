"""Load a BarStore from cache, the mock provider, or Upstox (with on-disk cache)."""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import pandas as pd

from ..config import PROJECT_DIR, Settings
from ..market_calendar import IST, prev_weekday
from ..providers.mock import MockProvider
from ..providers.upstox import candles_to_df, daily_from_candles, merge_bars
from .config import BacktestConfig
from .store import BarStore, _empty_5m, frame_ok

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


# Failed or empty series are retried with exponential backoff. The first live run lost
# sector series when the local rate budget was shared with the running app.
FETCH_ATTEMPTS = 4
FETCH_BACKOFF_BASE = 5.0


def fetch_many(provider, fn: Callable, keys: List, *, attempts: int = FETCH_ATTEMPTS,
               sleep: Callable[[float], None] = time.sleep, base: float = FETCH_BACKOFF_BASE):
    """Fetch ``keys`` in parallel, then retry failures and empty frames with backoff.

    Returns ``(found, errors)``. An auth error is re-raised by the provider's pool
    (or here, if a caller returns it as a value).
    """
    pending = list(dict.fromkeys(keys))
    found: Dict = {}
    errors: Dict = {}
    if not pending:
        return found, errors
    for attempt in range(attempts):
        if not pending:
            break
        if attempt:
            delay = base * (2 ** (attempt - 1))
            log.warning("backtest fetch: retrying %d series in %.1fs (attempt %d/%d)",
                        len(pending), delay, attempt + 1, attempts)
            sleep(delay)

        def _safe(key):
            try:
                return fn(key)
            except Exception as exc:  # noqa: BLE001 - recorded and retried
                return exc

        batch = provider._parallel(_safe, pending)
        nxt = []
        for key, value in batch.items():
            if isinstance(value, Exception):
                if type(value).__name__ == "UpstoxAuthError":
                    raise value
                errors[key] = value
                nxt.append(key)
                continue
            if not frame_ok(value):
                errors[key] = RuntimeError(f"empty series for {key}")
                nxt.append(key)
                continue
            found[key] = value
            errors.pop(key, None)
        pending = nxt
    return found, errors


def cache_covers(store: Optional[BarStore], cfg: BacktestConfig) -> bool:
    """True when the cache can satisfy this run with zero API calls."""
    if store is None or cfg.force_fetch:
        return False
    symbols = list(cfg.symbols) if cfg.symbols else None
    if not store.is_complete(cfg.start_date, cfg.end_date, symbols):
        return False
    if cfg.refetch_missing and store.series_gaps(symbols, include_futures=True):
        return False
    return True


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


def _take(found: dict, errors: dict, key: str, label: str, warnings: List[str]):
    """Return a fetched frame, or None when it is still missing after retries."""
    if key in found:
        return found[key]
    err = errors.get(key)
    if err is not None:
        warnings.append(f"{label}: {type(err).__name__}: {err}")
    return None


def fetch_upstox(settings: Settings, cfg: BacktestConfig, existing: Optional[BarStore] = None) -> BarStore:
    """Download bars through the existing rate-limited Upstox client and cache them.

    When ``existing`` is a partial cache, only series that are missing are requested.
    Failed and empty responses are retried with backoff (see ``fetch_many``).
    """
    from ..providers.upstox import UpstoxProvider

    end = cfg.end_date
    start = warmup_start(cfg)
    daily_from = end - timedelta(days=cfg.daily_lookback_days)

    provider = UpstoxProvider(settings, start_feed=False)
    try:
        provider.master.ensure()
        master = provider.master
        client = provider.client
        file_constituents = json.loads(Path(settings.CONSTITUENTS_PATH).read_text())["constituents"]
        refetched: List[str] = []

        if existing is not None:
            store = existing
            warnings = list(store.meta.get("warnings") or [])
            base_constituents = list(store.constituents) or list(file_constituents)
        else:
            warnings = []
            base_constituents = list(file_constituents)
            if cfg.symbols:
                want = set(cfg.symbols)
                base_constituents = [c for c in base_constituents if c["symbol"] in want]
            store = BarStore(constituents=base_constituents, meta={
                "source": "upstox",
                "replay_start": cfg.start_date.isoformat(),
                "replay_end": end.isoformat(),
                "warmup_start": start.isoformat(),
            })
        if cfg.symbols:
            want = set(cfg.symbols)
            constituents = [c for c in base_constituents if c["symbol"] in want]
        else:
            constituents = list(base_constituents)
        store.meta["fetched_at"] = datetime.now(IST).isoformat()

        # Sessions we *plan* to cover (weekdays); actual trading days come from returned bars.
        planned: List[date] = []
        d = start
        while d <= end:
            if d.weekday() < 5:
                planned.append(d)
            d += timedelta(days=1)

        def get5(key: str) -> pd.DataFrame:
            return _historical_chunked(client, key, "minutes", 5, start, end, _MAX_5M_SPAN_DAYS)

        def getd(key: str) -> pd.DataFrame:
            raw = client.historical_candles(key, "days", 1, end.isoformat(), daily_from.isoformat())
            return daily_from_candles(candles_to_df(raw or []))

        # --- equities (skip series the cache already holds)
        eq_keys = {}
        for c in constituents:
            k = master.equity_key(c["symbol"])
            if not k:
                warnings.append(f"{c['symbol']}: equity key not in instrument master")
                continue
            eq_keys[c["symbol"]] = k
        key_to_sym = {v: k for k, v in eq_keys.items()}
        need5 = [k for sym, k in eq_keys.items() if not frame_ok(store.equity_5m.get(sym))]
        needd = [k for sym, k in eq_keys.items() if not frame_ok(store.equity_daily.get(sym))]
        eq5, err5 = fetch_many(provider, get5, need5)
        eqd, errd = fetch_many(provider, getd, needd)
        for key, df in eq5.items():
            sym = key_to_sym[key]
            store.equity_5m[sym] = df
            refetched.append(f"equity_5m:{sym}")
        for key, err in err5.items():
            warnings.append(f"{key_to_sym[key]} 5m: {type(err).__name__}: {err}")
        for key, df in eqd.items():
            sym = key_to_sym[key]
            store.equity_daily[sym] = df
            refetched.append(f"equity_daily:{sym}")
        for key, err in errd.items():
            warnings.append(f"{key_to_sym[key]} daily: {type(err).__name__}: {err}")

        # --- stock futures (only underlyings whose series is missing)
        stock_need = [c["symbol"] for c in constituents if not frame_ok(store.fut_5m.get(c["symbol"]))]
        nifty5_need = not frame_ok(store.fut_5m.get("NIFTY"))
        nifty_d_need = not frame_ok(store.nifty_daily)
        fut_keys: Dict[str, set[str]] = {}
        bars_by_key: Dict[str, pd.DataFrame] = {}
        if stock_need or nifty5_need or nifty_d_need:
            underlyings = list(stock_need)
            if nifty5_need or nifty_d_need:
                underlyings.append("NIFTY")
            fut_keys = {u: set() for u in underlyings}
            for d in planned:
                for underlying in underlyings:
                    fut = master.future(underlying, d)
                    if fut and fut.expiry == d:
                        fut = master.future(underlying, d, 1) or fut
                    if fut:
                        fut_keys[underlying].add(fut.key)
            download_under = set(stock_need)
            if nifty5_need:
                download_under.add("NIFTY")
            all_fut = sorted({k for u, keys in fut_keys.items() if u in download_under for k in keys})
            fut_found, fut_err = fetch_many(provider, get5, all_fut)
            bars_by_key = dict(fut_found)
            for key, err in fut_err.items():
                warnings.append(f"future {key}: {type(err).__name__}: {err}")

            actual_sessions = store.sessions_in(start, end)
            if not actual_sessions:
                # fall back to planned if equity fetch failed to populate dates
                actual_sessions = planned

            for underlying in sorted(download_under):
                store.fut_5m[underlying] = _stitch_near_month(
                    master, underlying, actual_sessions, bars_by_key, None, warnings)
                if frame_ok(store.fut_5m.get(underlying)):
                    refetched.append(f"fut_5m:{underlying}")

        # Nifty index as fallback when the future cannot be stitched. Skipped when the
        # cache already has a Nifty 5m series.
        nifty_idx = master.index_key("NIFTY 50") if (nifty5_need or nifty_d_need) else None
        nifty_idx_5m = _empty_5m()
        nifty_idx_d = pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "oi"])
        if nifty5_need:
            if nifty_idx:
                found, errs = fetch_many(provider, get5, [nifty_idx])
                got = _take(found, errs, nifty_idx, "Nifty index 5m", warnings)
                if got is not None:
                    nifty_idx_5m = got
            if not frame_ok(store.fut_5m.get("NIFTY")):
                store.fut_5m["NIFTY"] = nifty_idx_5m
                store.meta["nifty_source"] = "index"
                store.meta["nifty_has_volume"] = False
                warnings.append("Nifty near-month future series missing; using Nifty 50 index (no volume/OI).")
                if frame_ok(nifty_idx_5m):
                    refetched.append("nifty_5m:NIFTY")
            else:
                store.meta["nifty_source"] = store.meta.get("nifty_source") or "future"
                store.meta["nifty_has_volume"] = True
                if frame_ok(nifty_idx_5m):
                    have = set(store.fut_5m["NIFTY"]["ts"].dt.date)
                    actual_sessions = store.sessions_in(start, end) or planned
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
                if "fut_5m:NIFTY" not in refetched and frame_ok(store.fut_5m.get("NIFTY")):
                    refetched.append("nifty_5m:NIFTY")

        if nifty_d_need:
            fut_daily_parts = []
            for key in fut_keys.get("NIFTY", ()):
                found, errs = fetch_many(provider, getd, [key])
                got = _take(found, errs, key, f"Nifty future daily {key}", warnings)
                if got is not None:
                    fut_daily_parts.append(got)
            if fut_daily_parts:
                daily = pd.concat(fut_daily_parts, ignore_index=True)
                daily = daily.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
                store.nifty_daily = daily
                if store.meta.get("nifty_source") != "index":
                    store.meta["nifty_source"] = "future"
                    store.meta["nifty_has_volume"] = True
            elif nifty_idx:
                found, errs = fetch_many(provider, getd, [nifty_idx])
                got = _take(found, errs, nifty_idx, "Nifty index daily", warnings)
                if got is not None:
                    nifty_idx_d = got
                store.nifty_daily = nifty_idx_d
                if not frame_ok(store.fut_5m.get("NIFTY")) or store.meta.get("nifty_source") == "index":
                    store.meta["nifty_source"] = "index"
                    store.meta["nifty_has_volume"] = False
            if frame_ok(store.nifty_daily):
                refetched.append("nifty_daily:NIFTY")

        # --- VIX and sectors (only the names still missing)
        vix_key = master.index_key("INDIA VIX")
        if vix_key and not frame_ok(store.vix_5m):
            found, errs = fetch_many(provider, get5, [vix_key])
            got = _take(found, errs, vix_key, "VIX", warnings)
            if got is not None:
                store.vix_5m = got
                refetched.append("vix_5m:INDIA VIX")
        sector_names = sorted({c.get("sector_index") for c in constituents if c.get("sector_index")})
        need_s5 = [n for n in sector_names if not frame_ok(store.sector_5m.get(n))]
        need_sd = [n for n in sector_names if not frame_ok(store.sector_daily.get(n))]
        sec_keys = {}
        for name in sorted(set(need_s5) | set(need_sd)):
            k = master.index_key(name)
            if k:
                sec_keys[name] = k
            else:
                warnings.append(f"sector {name}: not in instrument master")
        if sec_keys:
            k2n = {v: k for k, v in sec_keys.items()}
            keys5 = [sec_keys[n] for n in need_s5 if n in sec_keys]
            keysd = [sec_keys[n] for n in need_sd if n in sec_keys]
            s5, e5 = fetch_many(provider, get5, keys5)
            sd, ed = fetch_many(provider, getd, keysd)
            for key, df in s5.items():
                name = k2n[key]
                store.sector_5m[name] = df
                refetched.append(f"sector_5m:{name}")
            for key, err in e5.items():
                warnings.append(f"{k2n[key]} 5m: {type(err).__name__}: {err}")
            for key, df in sd.items():
                name = k2n[key]
                store.sector_daily[name] = df
                refetched.append(f"sector_daily:{name}")
            for key, err in ed.items():
                warnings.append(f"{k2n[key]} daily: {type(err).__name__}: {err}")

        store.meta["warnings"] = warnings
        if fut_keys:
            prev = dict(store.meta.get("future_keys_resolved") or {})
            prev.update({u: sorted(ks) for u, ks in fut_keys.items() if ks})
            store.meta["future_keys_resolved"] = prev
        if existing is not None:
            store.meta["refetched_series"] = refetched
            store.meta["cache_hit"] = False
        return store
    finally:
        provider.close()


def load_or_fetch(settings: Settings, cfg: BacktestConfig) -> BarStore:
    """Use a complete cache (zero API calls). A partial cache is filled, not treated as done.

    Gap fills request only the missing series. ``--refetch-missing`` also fills stock
    futures, which are reported but do not by themselves fail ``is_complete``.
    """
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    cached = None if cfg.force_fetch else BarStore.load(cfg.cache_dir)
    if cache_covers(cached, cfg):
        log.info("backtest cache hit at %s (zero API calls)", cfg.cache_dir)
        cached.meta = {**cached.meta, "cache_hit": True}
        return cached
    if cfg.source == "mock":
        store = store_from_mock(settings, cfg)
    elif cached is not None and not cfg.force_fetch:
        log.info("backtest cache is partial at %s; fetching missing series only", cfg.cache_dir)
        store = fetch_upstox(settings, cfg, existing=cached)
        store.meta["cache_hit"] = False
    else:
        store = fetch_upstox(settings, cfg)
        store.meta["cache_hit"] = False
    store.save(cfg.cache_dir)
    return store
