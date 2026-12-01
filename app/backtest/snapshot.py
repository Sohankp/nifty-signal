"""Point-in-time MarketSnapshot construction. No lookahead."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional

import pandas as pd

from ..market_calendar import IST
from ..providers.base import IndexData, MarketSnapshot, SymbolData
from ..providers.upstox import hv_percentile
from .store import BarStore, _empty_5m


CHAIN_NA_REASON = "no historical data"


def _asof_ok(ts: pd.Series, as_of: datetime) -> pd.Series:
    """True for bars whose close time is at or before as_of."""
    return (ts + pd.Timedelta(minutes=5)) <= as_of


def slice_5m(df: Optional[pd.DataFrame], as_of: datetime) -> pd.DataFrame:
    if df is None or df.empty:
        return _empty_5m()
    out = df.loc[_asof_ok(df["ts"], as_of)].copy()
    return out.reset_index(drop=True)


def slice_daily(df: Optional[pd.DataFrame], session_date: date) -> pd.DataFrame:
    """Completed daily candles strictly before the session (same rule as InstrumentCtx)."""
    if df is None or df.empty:
        return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "oi"])
    d = df.copy()
    dates = pd.to_datetime(d["date"]).dt.date
    return d.loc[dates < session_date].reset_index(drop=True)


def _prev_session_last(df: pd.DataFrame, session_date: date) -> Optional[pd.Series]:
    if df is None or df.empty:
        return None
    prior = df[df["ts"].dt.date < session_date]
    if prior.empty:
        return None
    return prior.iloc[-1]


def build_snapshot(store: BarStore, session_date: date, as_of: datetime,
                   symbols: Optional[list[str]] = None) -> MarketSnapshot:
    """MarketSnapshot as the live engine would see it at the close of ``as_of``'s bar.

    Option chains are always empty (never synthesized). IV rank is the app's HV
    percentile proxy, computed on daily history strictly before the session.
    Futures frames and OI are sliced to this bar only.
    """
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=IST)
    else:
        as_of = as_of.astimezone(IST)

    want = symbols or [c["symbol"] for c in store.constituents]
    cfg_by = {c["symbol"]: c for c in store.constituents}
    out_symbols: dict[str, SymbolData] = {}
    errors: dict[str, str] = {}
    warnings: dict[str, list[str]] = {}

    for sym in want:
        cfg = cfg_by.get(sym, {"symbol": sym, "sector": "", "sector_index": None})
        eq5 = slice_5m(store.equity_5m.get(sym), as_of)
        today = eq5[eq5["ts"].dt.date == session_date] if not eq5.empty else eq5
        if eq5.empty or today.empty:
            errors[sym] = "no 5m bars up to this time"
            continue
        daily = slice_daily(store.equity_daily.get(sym), session_date)
        fut_all = store.fut_5m.get(sym)
        fut_today = None
        fut_prev_close = fut_prev_oi = None
        if fut_all is not None and not fut_all.empty:
            fut_cut = slice_5m(fut_all, as_of)
            fut_today = fut_cut[fut_cut["ts"].dt.date == session_date].reset_index(drop=True)
            prev = _prev_session_last(fut_cut, session_date)
            if prev is not None:
                fut_prev_close = float(prev["close"]) if pd.notna(prev["close"]) else None
                fut_prev_oi = float(prev["oi"]) if "oi" in prev.index and pd.notna(prev["oi"]) else None
            if fut_today is not None and fut_today.empty:
                fut_today = None
        iv_rank, is_proxy = None, False
        if daily is not None and not daily.empty:
            p = hv_percentile(daily)
            if p is not None:
                iv_rank, is_proxy = float(p), True
        out_symbols[sym] = SymbolData(
            symbol=sym,
            sector=cfg.get("sector") or "",
            sector_index=cfg.get("sector_index"),
            intraday=eq5,
            daily=daily,
            fut=fut_today,
            fut_prev_close=fut_prev_close,
            fut_prev_oi=fut_prev_oi,
            chains={},  # never synthesize historical option chains
            iv_now=None,
            iv_rank=iv_rank,
            iv_rank_is_proxy=is_proxy,
        )

    nifty_5m = slice_5m(store.fut_5m.get("NIFTY"), as_of)
    nifty_daily = slice_daily(store.nifty_daily, session_date)
    nifty_has_vol = bool(store.meta.get("nifty_has_volume", True)) and not nifty_5m.empty
    nifty = IndexData("NIFTY", nifty_5m, nifty_daily, has_volume=nifty_has_vol)

    sectors: dict[str, IndexData] = {}
    for name, df in store.sector_5m.items():
        s5 = slice_5m(df, as_of)
        sd = slice_daily(store.sector_daily.get(name), session_date)
        sectors[name] = IndexData(name, s5, sd, has_volume=False)

    vix = slice_5m(store.vix_5m, as_of)
    if not vix.empty:
        vix = vix[vix["ts"].dt.date == session_date].reset_index(drop=True)
        if vix.empty:
            vix = None
    else:
        vix = None

    return MarketSnapshot(
        as_of=as_of,
        session_date=session_date,
        symbols=out_symbols,
        nifty=nifty,
        sectors=sectors,
        vix=vix,
        ban_list=set(),
        results_calendar={},
        source="backtest",
        errors=errors,
        warnings=warnings,
        meta={
            "data_label": "Backtest (point-in-time, no option chain)",
            "session_date": session_date.isoformat(),
            "market_status": "backtest",
            "nifty_source": store.meta.get("nifty_source"),
        },
    )
