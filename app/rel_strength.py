"""Display-only relative strength vs Nifty. Does not vote and must not be fed into the strategies.

rs_pct = stock's % change today minus Nifty's % change today, both vs the previous close.

This is *not* strategy #10 (Relative Strength vs Nifty & sector), which is a voting rule: it also
requires the stock and Nifty to be on the same side of VWAP, a minimum RS threshold from the spec,
and the sector index to agree, and it can return Neutral when the stock is decoupled from Nifty.

Data:
  - Mock (and any fallback): last closed 5m close vs the previous daily close, for the stock and
    for the Nifty series the provider already exposes (the near-month future in the mock).
  - Upstox: prefer the LTP batch (`last_price` / `cp`) for the stock and for the Nifty 50 *index*
    (not the future). Falls back to the closed-candle series if a quote is missing.
"""
from __future__ import annotations

from typing import Optional, Tuple

from .models import RelStrength, StockDetail
from .providers.base import MarketSnapshot

RS_TOOLTIP = (
    "Display metric only: today's % change minus Nifty's % change, both vs the previous close. "
    "This is not the Relative Strength vs Nifty & sector strategy, which also requires VWAP "
    "alignment, a minimum RS, and the sector to agree, and is the one that votes."
)


def classify(rs_pct: Optional[float], threshold: float = 0.3) -> Optional[str]:
    if rs_pct is None:
        return None
    if rs_pct >= threshold:
        return "Outperforming"
    if rs_pct <= -threshold:
        return "Underperforming"
    return "In line"


def day_change_pct(last: Optional[float], prev: Optional[float]) -> Optional[float]:
    try:
        last_f, prev_f = float(last), float(prev)
    except (TypeError, ValueError):
        return None
    if prev_f == 0:
        return None
    return (last_f / prev_f - 1.0) * 100.0


def series_change_pct(intraday, daily) -> Optional[float]:
    try:
        if intraday is None or daily is None or len(intraday) == 0 or len(daily) == 0:
            return None
        return day_change_pct(intraday["close"].iloc[-1], daily["close"].iloc[-1])
    except (KeyError, IndexError, TypeError):
        return None


def nifty_change(snap: MarketSnapshot) -> Tuple[Optional[float], str]:
    """(nifty_chg_pct, basis label). Prefers an explicit Nifty 50 index quote on the snapshot."""
    meta = snap.meta or {}
    if meta.get("nifty_index_change_pct") is not None:
        try:
            return float(meta["nifty_index_change_pct"]), "Nifty 50 index"
        except (TypeError, ValueError):
            pass
    chg = series_change_pct(snap.nifty.intraday, snap.nifty.daily) if snap.nifty is not None else None
    return chg, "Nifty (futures series)"


def stock_change(detail: StockDetail, prefer_live: bool = True) -> Optional[float]:
    """Upstox live LTP / prev close when both are present; otherwise the closed-candle change_pct."""
    if prefer_live and detail.live:
        chg = day_change_pct(detail.live.get("ltp"), detail.live.get("cp"))
        if chg is not None:
            return chg
    return None if detail.change_pct is None else float(detail.change_pct)


def compute_rs(stock_chg: Optional[float], nifty_chg: Optional[float],
               threshold: float = 0.3, vs: str = "Nifty") -> RelStrength:
    rs = None if stock_chg is None or nifty_chg is None else round(stock_chg - nifty_chg, 2)
    return RelStrength(
        rs_pct=rs,
        stock_chg_pct=None if stock_chg is None else round(stock_chg, 2),
        nifty_chg_pct=None if nifty_chg is None else round(nifty_chg, 2),
        label=classify(rs, threshold),
        vs=vs,
    )


def attach_rs(results: dict, snap: MarketSnapshot, threshold: float = 0.3,
              enabled: bool = True, prefer_live: bool = True) -> None:
    """Mutates each StockDetail in place. No-op when disabled (rs stays None)."""
    if not enabled:
        return
    nchg, vs = nifty_change(snap)
    for d in results.values():
        d.rs = compute_rs(stock_change(d, prefer_live=prefer_live), nchg, threshold, vs)
