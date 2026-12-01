"""Grade signals on the underlying price. No option P&L (no historical premiums)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Iterable, List, Optional

import pandas as pd

from ..engine.indicators import atr as atr_fn
from ..market_calendar import IST
from .config import BacktestConfig


def _aware(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=IST)
    return ts.astimezone(IST)


def session_cutoff(session_date: date, hhmm: time) -> datetime:
    return datetime.combine(session_date, hhmm, tzinfo=IST)


def signed_move(direction: str, entry: float, later: float) -> Optional[float]:
    """Positive = favorable for the signal direction (CALL/Bullish up, PUT/Bearish down)."""
    if entry is None or later is None or entry == 0:
        return None
    raw = later - entry
    if direction in ("PUT", "Bearish"):
        raw = -raw
    return raw


def _atr_at(bars: pd.DataFrame, as_of: datetime, period: int) -> Optional[float]:
    cut = bars[(bars["ts"] + pd.Timedelta(minutes=5)) <= as_of].copy()
    if len(cut) < period + 1:
        return None
    cut = cut.reset_index(drop=True)
    series = atr_fn(cut, period)
    v = series.iloc[-1]
    if pd.isna(v) or v <= 0:
        return None
    return float(v)


@dataclass
class TradeGrade:
    date: str
    time: str
    symbol: str
    kind: str                  # "entry_possible" or "strategy:<id>"
    direction: str             # CALL/PUT or Bullish/Bearish
    entry_as_of: str
    entry_close: Optional[float]
    entry_next_open: Optional[float]
    strategies_agreeing: str
    color: str = ""
    bias_bullish: int = 0
    bias_bearish: int = 0
    bias_neutral: int = 0
    bias_na: int = 0
    atr14_5m: Optional[float] = None
    # ATR race (from entry close)
    outcome_atr: str = "scratch"          # target / stop / scratch
    hit_time_atr: str = ""
    # Percent race
    outcome_pct: str = "scratch"
    hit_time_pct: str = ""
    # Same races from next-bar open (sensitivity)
    outcome_atr_next_open: str = ""
    outcome_pct_next_open: str = ""
    # Forward moves from entry close, favorable = positive, as a fraction of entry
    move_15m_pct: Optional[float] = None
    move_30m_pct: Optional[float] = None
    move_60m_pct: Optional[float] = None
    move_1515_pct: Optional[float] = None
    mfe_pct: Optional[float] = None        # max favorable excursion until 15:15
    mae_pct: Optional[float] = None        # max adverse excursion until 15:15
    # "skipped" on backtest entries (no historical chain). Blank for strategy fires.
    contract_check: str = ""
    notes: str = ""


def _path_until(bars: pd.DataFrame, start_exclusive: datetime, until: datetime) -> pd.DataFrame:
    """Subsequent 5m bars: close after start_exclusive, close at or before until."""
    ct = bars["ts"] + pd.Timedelta(minutes=5)
    return bars[(ct > start_exclusive) & (ct <= until)].reset_index(drop=True)


def _race(path: pd.DataFrame, entry: float, direction: str,
          target_pts: float, stop_pts: float, same_bar: str) -> tuple[str, str]:
    """Walk highs/lows. Returns (outcome, hit_time_iso)."""
    if entry is None or target_pts is None or stop_pts is None:
        return "scratch", ""
    if direction in ("CALL", "Bullish"):
        target_px, stop_px = entry + target_pts, entry - stop_pts
    else:
        target_px, stop_px = entry - target_pts, entry + stop_pts
    for _, r in path.iterrows():
        hi, lo = float(r["high"]), float(r["low"])
        hit_t = False
        hit_s = False
        if direction in ("CALL", "Bullish"):
            hit_t = hi >= target_px
            hit_s = lo <= stop_px
        else:
            hit_t = lo <= target_px
            hit_s = hi >= stop_px
        if hit_t and hit_s:
            out = "stop" if same_bar == "stop" else "target"
            ct = (r["ts"] + pd.Timedelta(minutes=5)).isoformat()
            return out, ct
        if hit_t:
            return "target", (r["ts"] + pd.Timedelta(minutes=5)).isoformat()
        if hit_s:
            return "stop", (r["ts"] + pd.Timedelta(minutes=5)).isoformat()
    return "scratch", ""


def _price_at(bars: pd.DataFrame, when: datetime, field: str = "close") -> Optional[float]:
    ct = bars["ts"] + pd.Timedelta(minutes=5)
    hit = bars[ct == when]
    if not hit.empty:
        return float(hit.iloc[0][field])
    # nearest close at or before when, but after the session open
    prior = bars[ct <= when]
    if prior.empty:
        return None
    return float(prior.iloc[-1][field])


def _mfe_mae(path: pd.DataFrame, entry: float, direction: str) -> tuple[Optional[float], Optional[float]]:
    if path.empty or not entry:
        return None, None
    if direction in ("CALL", "Bullish"):
        mfe = (path["high"].max() - entry) / entry * 100
        mae = (path["low"].min() - entry) / entry * 100
        return float(mfe), float(mae)  # mae is negative if price dipped
    mfe = (entry - path["low"].min()) / entry * 100
    mae = (entry - path["high"].max()) / entry * 100
    return float(mfe), float(mae)  # mae negative if price rallied against a short


def next_open(bars: pd.DataFrame, as_of: datetime, until: datetime) -> Optional[float]:
    path = _path_until(bars, as_of, until)
    if path.empty:
        return None
    return float(path.iloc[0]["open"])


def grade_trade(*, symbol: str, kind: str, direction: str, session_date: date, as_of: datetime,
                bars: pd.DataFrame, cfg: BacktestConfig, strategies_agreeing: Iterable[str] = (),
                color: str = "", bias=None, notes: str = "", contract_check: str = "") -> TradeGrade:
    as_of = _aware(as_of)
    until = session_cutoff(session_date, cfg.exit_time)
    atr = _atr_at(bars, as_of, cfg.atr_period)
    # entry is the close of the signal bar (bar whose close == as_of)
    sig = bars[(bars["ts"] + pd.Timedelta(minutes=5)) == as_of]
    entry_close = float(sig.iloc[0]["close"]) if not sig.empty else _price_at(bars, as_of, "close")
    nxt = next_open(bars, as_of, until)
    path = _path_until(bars, as_of, until)

    def pts_atr(mult: float) -> Optional[float]:
        return None if atr is None else atr * mult

    def pts_pct(pct: float) -> Optional[float]:
        return None if entry_close is None else entry_close * (pct / 100.0)

    out_atr, t_atr = "scratch", ""
    out_pct, t_pct = "scratch", ""
    out_atr_n = out_pct_n = ""
    if entry_close is not None:
        out_atr, t_atr = _race(path, entry_close, direction,
                               pts_atr(cfg.atr_target), pts_atr(cfg.atr_stop), cfg.same_bar_policy)
        out_pct, t_pct = _race(path, entry_close, direction,
                               pts_pct(cfg.pct_target), pts_pct(cfg.pct_stop), cfg.same_bar_policy)
        if nxt is not None:
            # path after the next bar's open: use the same subsequent bars (includes the next bar)
            out_atr_n, _ = _race(path, nxt, direction,
                                 pts_atr(cfg.atr_target), pts_atr(cfg.atr_stop), cfg.same_bar_policy)
            out_pct_n, _ = _race(path, nxt, direction,
                                 pts_pct(cfg.pct_target), pts_pct(cfg.pct_stop), cfg.same_bar_policy)

    moves = {}
    for mins in cfg.horizons_minutes:
        later = as_of + timedelta(minutes=mins)
        if later.timetz() > until.timetz() and later.date() == session_date:
            # still compute if later is the same session but after 15:15? No — cap at 15:15.
            px = _price_at(bars, min(later, until), "close")
        else:
            px = _price_at(bars, min(later, until), "close") if later.date() == session_date else None
        mv = signed_move(direction, entry_close, px)
        moves[mins] = None if mv is None or entry_close is None else mv / entry_close * 100
    px_eod = _price_at(bars, until, "close")
    mv_eod = signed_move(direction, entry_close, px_eod)
    move_1515 = None if mv_eod is None or entry_close is None else mv_eod / entry_close * 100
    mfe, mae = _mfe_mae(path, entry_close, direction) if entry_close else (None, None)

    b = bias or {}
    return TradeGrade(
        date=session_date.isoformat(),
        time=as_of.strftime("%H:%M"),
        symbol=symbol,
        kind=kind,
        direction=direction,
        entry_as_of=as_of.isoformat(),
        entry_close=None if entry_close is None else round(entry_close, 4),
        entry_next_open=None if nxt is None else round(nxt, 4),
        strategies_agreeing=",".join(strategies_agreeing),
        color=color,
        bias_bullish=int(b.get("bullish", 0)),
        bias_bearish=int(b.get("bearish", 0)),
        bias_neutral=int(b.get("neutral", 0)),
        bias_na=int(b.get("na", 0)),
        atr14_5m=None if atr is None else round(atr, 4),
        outcome_atr=out_atr,
        hit_time_atr=t_atr,
        outcome_pct=out_pct,
        hit_time_pct=t_pct,
        outcome_atr_next_open=out_atr_n,
        outcome_pct_next_open=out_pct_n,
        move_15m_pct=_rnd(moves.get(15)),
        move_30m_pct=_rnd(moves.get(30)),
        move_60m_pct=_rnd(moves.get(60)),
        move_1515_pct=_rnd(move_1515),
        mfe_pct=_rnd(mfe),
        mae_pct=_rnd(mae),
        contract_check=contract_check,
        notes=notes,
    )


def _rnd(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v), 4)


def win_rate(outcomes: List[str], include_scratch: bool = False) -> Optional[float]:
    """Wins / (wins+losses), or wins / all if include_scratch. None if denominator is 0."""
    wins = sum(1 for o in outcomes if o == "target")
    losses = sum(1 for o in outcomes if o == "stop")
    scratches = sum(1 for o in outcomes if o == "scratch")
    if include_scratch:
        n = wins + losses + scratches
        return None if n == 0 else wins / n
    n = wins + losses
    return None if n == 0 else wins / n


def dedupe_runs(flags: List[bool], cooldown: int = 0) -> List[int]:
    """Indices where a run of True starts. After a run ends, skip ``cooldown`` items."""
    starts: List[int] = []
    i, n = 0, len(flags)
    while i < n:
        if flags[i]:
            starts.append(i)
            while i < n and flags[i]:
                i += 1
            i += cooldown
        else:
            i += 1
    return starts
