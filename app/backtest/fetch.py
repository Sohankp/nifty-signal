"""Load a BarStore from cache, the mock provider, or Upstox (with on-disk cache)."""
from __future__ import annotations

import json
import logging
import threading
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
from .store import (BarStore, _empty_5m, covers_most, daily_row_count, frame_dates, frame_ok,
                    min_daily_rows, weekdays_between)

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


class RequestPacer:
    """Process-local cap. The live app's limiter does not span processes."""

    def __init__(self, max_rps: float = 0.0, concurrency: int = 0):
        self.min_gap = (1.0 / max_rps) if max_rps and max_rps > 0 else 0.0
        self._sem = threading.BoundedSemaphore(concurrency) if concurrency and concurrency > 0 else None
        self._lock = threading.Lock()
        self._next = 0.0

    def acquire(self) -> None:
        if self._sem is not None:
            self._sem.acquire()
        if self.min_gap <= 0:
            return
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next - now)
            self._next = max(self._next, now) + self.min_gap
        if delay:
            time.sleep(delay)

    def release(self) -> None:
        if self._sem is not None:
            self._sem.release()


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


def _source_compatible(store: BarStore, cfg: BacktestConfig) -> bool:
    """Mock and Upstox caches are not interchangeable. Auto never accepts mock."""
    src = (store.meta or {}).get("source")
    want = cfg.source
    if want == "auto":
        return src == "upstox"
    if src in ("mock", "upstox") and want in ("mock", "upstox") and src != want:
        return False
    return True


def cache_dir_for(cfg: BacktestConfig) -> Path:
    """Upstox stays in ``cache_dir``. Mock writes to ``cache_dir/mock`` so it cannot overwrite it."""
    base = Path(cfg.cache_dir)
    if cfg.source == "mock":
        return base if base.name == "mock" else base / "mock"
    return base


def cache_covers(store: Optional[BarStore], cfg: BacktestConfig) -> bool:
    """True when the cache can satisfy this run with zero API calls."""
    if store is None or cfg.force_fetch:
        return False
    if not _source_compatible(store, cfg):
        return False
    symbols = list(cfg.symbols) if cfg.symbols else None
    if not store.is_complete(cfg.start_date, cfg.end_date, symbols):
        return False
    warm = store.covered_bounds()[0]
    # A stored Upstox warmup that starts after the requested warmup does not cover
    # indicators. Mock history is whatever the synthetic provider built; it cannot
    # be extended by another download of the same provider.
    if (store.meta.get("source") != "mock" and store.meta.get("warmup_start")
            and warm is not None and warm > warmup_start(cfg)):
        return False
    if cfg.refetch_missing:
        if store.failed_map():
            return False
        if store.series_gaps(symbols, include_futures=True, replay_start=cfg.start_date,
                             replay_end=cfg.end_date, include_failed=True):
            return False
    return True


def download_action(store: BarStore, df, sessions: List[date], ident: str,
                    cfg: BacktestConfig, ranges: List[Tuple[date, date]]) -> str:
    """``skip``, ``extend``, or ``full``.

    A series recorded in ``failed_series`` is skipped unless this run asked to
    retry (``--refetch-missing`` or ``--force-fetch``). A series that already
    covers the old window is extended, not re-downloaded, when the end date moves.
    """
    if ident in store.failed_map() and not (cfg.refetch_missing or cfg.force_fetch):
        return "skip"
    old0, old1 = store.covered_bounds()
    if ranges and old0 is not None and old1 is not None and frame_ok(df):
        old_sessions = weekdays_between(old0, old1)
        held = [d for d in sessions if old0 <= d <= old1]
        if covers_most(df, old_sessions or held) and not covers_most(df, sessions):
            return "extend"
    if store.replay_window_covered(cfg.start_date, cfg.end_date) and (
            covers_most(df, sessions) if sessions else frame_ok(df)):
        return "skip"
    return "full"


def stock_symbols_to_fetch(cfg: BacktestConfig, store: BarStore, symbols: List[str]) -> List[str]:
    """Stock futures are downloaded only with ``--refetch-missing``."""
    if not cfg.refetch_missing:
        return []
    sessions = weekdays_between(cfg.start_date, cfg.end_date)
    ranges = store.missing_ranges(warmup_start(cfg), cfg.end_date)
    out = []
    for sym in symbols:
        action = download_action(store, store.fut_5m.get(sym), sessions, f"fut_5m:{sym}", cfg, ranges)
        if action != "skip":
            out.append(sym)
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
    days = sorted({d for df in store.equity_5m.values() for d in frame_dates(df)})
    if days:
        store.meta["warmup_start"] = days[0].isoformat()
        store.meta["replay_start"] = days[0].isoformat()
        store.meta["replay_end"] = days[-1].isoformat()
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
                        start: date, end: date, span: int,
                        empty_notes: Optional[List[str]] = None) -> pd.DataFrame:
    frames = []
    for a, b in month_windows(start, end, span):
        raw = client.historical_candles(key, unit, interval, b.isoformat(), a.isoformat())
        df = candles_to_df(raw or [])
        if not frame_ok(df):
            msg = f"empty {unit}/{interval} chunk {a.isoformat()}..{b.isoformat()} for {key}"
            log.warning("historical candles: %s", msg)
            if empty_notes is not None:
                empty_notes.append(msg)
        frames.append(df)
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
    if cfg.concurrency and cfg.concurrency > 0:
        provider.s = settings.model_copy(update={"UPSTOX_MAX_CONCURRENCY": int(cfg.concurrency)})
    pacer = RequestPacer(cfg.max_rps, cfg.concurrency)
    try:
        provider.master.ensure()
        master = provider.master
        client = provider.client
        _raw_hist = client.historical_candles

        def _paced_hist(key, unit, interval, to_date, from_date):
            pacer.acquire()
            try:
                return _raw_hist(key, unit, interval, to_date, from_date)
            finally:
                pacer.release()

        client.historical_candles = _paced_hist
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

        empty_notes: List[str] = list(store.meta.get("empty_chunks") or [])
        sessions = weekdays_between(cfg.start_date, end)
        ranges = store.missing_ranges(start, end) if existing is not None else []
        failed = store.meta.setdefault("failed_series", {})

        def _mark_fail(ident: str, err: BaseException) -> None:
            reason = f"{type(err).__name__}: {err}"
            failed[ident] = {"reason": reason, "at": datetime.now(IST).isoformat()}
            warnings.append(f"{ident}: {reason}")

        def _mark_ok(ident: str) -> None:
            failed.pop(ident, None)
            refetched.append(ident)

        def get5(key: str) -> pd.DataFrame:
            return _historical_chunked(client, key, "minutes", 5, start, end, _MAX_5M_SPAN_DAYS, empty_notes)

        def get5_extend(key: str) -> pd.DataFrame:
            parts = [_historical_chunked(client, key, "minutes", 5, a, b, _MAX_5M_SPAN_DAYS, empty_notes)
                     for a, b in ranges]
            return merge_bars(*parts)

        def getd(key: str) -> pd.DataFrame:
            raw = client.historical_candles(key, "days", 1, end.isoformat(), daily_from.isoformat())
            return daily_from_candles(candles_to_df(raw or []))

        def _partition(bucket, names_keys, kind: str):
            """Split instrument keys into extend vs full downloads. Returns (extend, full)."""
            ext, full = [], []
            for name, key in names_keys:
                action = download_action(store, bucket.get(name), sessions, f"{kind}:{name}", cfg, ranges)
                if action == "extend":
                    ext.append((name, key))
                elif action == "full":
                    full.append((name, key))
            return ext, full

        # --- equities (skip series the cache already holds, extend when the end date moves)
        eq_keys = {}
        for c in constituents:
            k = master.equity_key(c["symbol"])
            if not k:
                warnings.append(f"{c['symbol']}: equity key not in instrument master")
                continue
            eq_keys[c["symbol"]] = k
        key_to_sym = {v: k for k, v in eq_keys.items()}
        ext5, full5 = _partition(store.equity_5m, list(eq_keys.items()), "equity_5m")
        # Daily frames use a date column, so covers_most (which reads ts) does not apply.
        ext_d, full_d = [], []
        need_rows = min_daily_rows(len(sessions))
        for sym, key in eq_keys.items():
            ident = f"equity_daily:{sym}"
            if ident in failed and not (cfg.refetch_missing or cfg.force_fetch):
                continue
            if daily_row_count(store.equity_daily.get(sym)) >= need_rows and not ranges:
                continue
            if daily_row_count(store.equity_daily.get(sym)) >= need_rows and ranges:
                ext_d.append((sym, key))
            else:
                full_d.append((sym, key))

        eq5, err5 = fetch_many(provider, get5_extend if ranges else get5, [k for _, k in ext5])
        # Extension calls return only the new span; merge. Full calls replace.
        for key, df in eq5.items():
            sym = key_to_sym[key]
            store.equity_5m[sym] = merge_bars(store.equity_5m.get(sym), df)
            if frame_ok(store.equity_5m.get(sym)):
                _mark_ok(f"equity_5m:{sym}")
            else:
                _mark_fail(f"equity_5m:{sym}", RuntimeError("empty series"))
        for key, err in err5.items():
            _mark_fail(f"equity_5m:{key_to_sym[key]}", err)
        full5_keys = [k for _, k in full5]
        eq5b, err5b = fetch_many(provider, get5, full5_keys)
        for key, df in eq5b.items():
            sym = key_to_sym[key]
            store.equity_5m[sym] = df
            if frame_ok(df):
                _mark_ok(f"equity_5m:{sym}")
            else:
                _mark_fail(f"equity_5m:{sym}", RuntimeError("empty series"))
        for key, err in err5b.items():
            _mark_fail(f"equity_5m:{key_to_sym[key]}", err)

        eqd, errd = fetch_many(provider, getd, [k for _, k in full_d + ext_d])
        for key, df in eqd.items():
            sym = key_to_sym[key]
            prev = store.equity_daily.get(sym)
            store.equity_daily[sym] = df if not frame_ok(prev) else (
                pd.concat([prev, df], ignore_index=True).drop_duplicates("date", keep="last")
                if "date" in getattr(df, "columns", []) else df)
            if frame_ok(store.equity_daily.get(sym)):
                _mark_ok(f"equity_daily:{sym}")
            else:
                _mark_fail(f"equity_daily:{sym}", RuntimeError("empty series"))
        for key, err in errd.items():
            _mark_fail(f"equity_daily:{key_to_sym[key]}", err)

        # --- stock futures only when --refetch-missing; Nifty is always required
        syms = [c["symbol"] for c in constituents]
        stock_need = stock_symbols_to_fetch(cfg, store, syms)
        nifty_action = download_action(
            store, store.fut_5m.get("NIFTY"), sessions, "nifty_5m:NIFTY", cfg, ranges)
        nifty5_need = nifty_action != "skip"
        nifty_failed = "nifty_daily:NIFTY" in failed and not (cfg.refetch_missing or cfg.force_fetch)
        nifty_d_need = (not nifty_failed) and (
            daily_row_count(store.nifty_daily) < need_rows or bool(ranges))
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
                ident = "nifty_5m:NIFTY" if underlying == "NIFTY" else f"fut_5m:{underlying}"
                if frame_ok(store.fut_5m.get(underlying)):
                    _mark_ok(ident)
                else:
                    _mark_fail(ident, RuntimeError("empty futures series"))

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
                _mark_ok("nifty_daily:NIFTY")
            else:
                _mark_fail("nifty_daily:NIFTY", RuntimeError("empty Nifty daily"))

        # --- VIX and sectors (skip adequate series and ones that already failed)
        vix_key = master.index_key("INDIA VIX")
        vix_action = download_action(store, store.vix_5m, sessions, "vix_5m:INDIA VIX", cfg, ranges)
        if vix_key and vix_action != "skip":
            fn = get5_extend if vix_action == "extend" and ranges else get5
            found, errs = fetch_many(provider, fn, [vix_key])
            got = _take(found, errs, vix_key, "VIX", warnings)
            if got is not None:
                store.vix_5m = merge_bars(store.vix_5m, got) if vix_action == "extend" else got
                _mark_ok("vix_5m:INDIA VIX")
            elif errs.get(vix_key) is not None:
                _mark_fail("vix_5m:INDIA VIX", errs[vix_key])
        sector_names = sorted({c.get("sector_index") for c in constituents if c.get("sector_index")})
        sec_pairs = []
        for name in sector_names:
            k = master.index_key(name)
            if k:
                sec_pairs.append((name, k))
            else:
                warnings.append(f"sector {name}: not in instrument master")
        ext_s5, full_s5 = _partition(store.sector_5m, sec_pairs, "sector_5m")
        need_sd = []
        for name, key in sec_pairs:
            ident = f"sector_daily:{name}"
            if ident in failed and not (cfg.refetch_missing or cfg.force_fetch):
                continue
            if daily_row_count(store.sector_daily.get(name)) >= need_rows and not ranges:
                continue
            need_sd.append(name)
        k2n = {key: name for name, key in sec_pairs}
        s5, e5 = fetch_many(provider, get5_extend if ranges else get5, [k for _, k in ext_s5])
        for key, df in s5.items():
            name = k2n[key]
            store.sector_5m[name] = merge_bars(store.sector_5m.get(name), df)
            if frame_ok(store.sector_5m.get(name)):
                _mark_ok(f"sector_5m:{name}")
            else:
                _mark_fail(f"sector_5m:{name}", RuntimeError("empty series"))
        for key, err in e5.items():
            _mark_fail(f"sector_5m:{k2n[key]}", err)
        s5b, e5b = fetch_many(provider, get5, [k for _, k in full_s5])
        for key, df in s5b.items():
            name = k2n[key]
            store.sector_5m[name] = df
            if frame_ok(df):
                _mark_ok(f"sector_5m:{name}")
            else:
                _mark_fail(f"sector_5m:{name}", RuntimeError("empty series"))
        for key, err in e5b.items():
            _mark_fail(f"sector_5m:{k2n[key]}", err)
        keysd = [k for name, k in sec_pairs if name in need_sd]
        sd, ed = fetch_many(provider, getd, keysd)
        for key, df in sd.items():
            name = k2n[key]
            prev = store.sector_daily.get(name)
            store.sector_daily[name] = df if not frame_ok(prev) else pd.concat(
                [prev, df], ignore_index=True).drop_duplicates("date", keep="last")
            if frame_ok(store.sector_daily.get(name)):
                _mark_ok(f"sector_daily:{name}")
            else:
                _mark_fail(f"sector_daily:{name}", RuntimeError("empty series"))
        for key, err in ed.items():
            _mark_fail(f"sector_daily:{k2n[key]}", err)

        store.meta["warnings"] = warnings
        store.meta["empty_chunks"] = empty_notes
        store.meta["failed_series"] = failed
        store.meta["source"] = "upstox"
        prev_warm = store.meta.get("warmup_start")
        store.meta["warmup_start"] = start.isoformat() if not prev_warm else min(str(prev_warm), start.isoformat())
        store.meta["replay_start"] = cfg.start_date.isoformat()
        store.meta["replay_end"] = end.isoformat()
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

    Mock data is stored under ``cache_dir/mock`` and never replaces an Upstox cache.
    Gap fills request only the missing series. Stock futures are fetched only with
    ``--refetch-missing``. Tried-and-failed series do not force another download
    until ``--refetch-missing`` or ``--force-fetch``.
    """
    dest = cache_dir_for(cfg)
    dest.mkdir(parents=True, exist_ok=True)
    cached = None if cfg.force_fetch else BarStore.load(dest)
    if cache_covers(cached, cfg):
        log.info("backtest cache hit at %s (zero API calls)", dest)
        cached.meta = {**cached.meta, "cache_hit": True}
        return cached
    if cfg.source == "mock":
        store = store_from_mock(settings, cfg)
    elif cached is not None and not cfg.force_fetch and _source_compatible(cached, cfg):
        log.info("backtest cache is partial at %s; fetching missing series only", dest)
        store = fetch_upstox(settings, cfg, existing=cached)
        store.meta["cache_hit"] = False
    else:
        store = fetch_upstox(settings, cfg)
        store.meta["cache_hit"] = False
    store.save(dest)
    return store
