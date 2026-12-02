"""Backtest knobs. Strategy / colour / entry-bias thresholds stay in app Settings."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path
from typing import Literal, Optional, Sequence

from ..config import PROJECT_DIR
from ..market_calendar import IST, prev_weekday


def default_end_date(today: Optional[date] = None) -> date:
    """Last weekday strictly before ``today`` (the last completed session before today)."""
    from datetime import datetime
    today = today or datetime.now(IST).date()
    return prev_weekday(today)


@dataclass
class BacktestConfig:
    """Replay and grading parameters. None of these alter the live engine rules."""

    days: int = 22
    end_date: date = field(default_factory=default_end_date)
    warmup_sessions: int = 22          # extra 5m sessions before the replay window
    daily_lookback_days: int = 400     # calendar days of daily bars (same order as live Upstox)
    cache_dir: Path = field(default_factory=lambda: PROJECT_DIR / "var" / "backtest_cache")
    out_dir: Path = field(default_factory=lambda: PROJECT_DIR / "var" / "backtest_out")
    source: Literal["auto", "upstox", "mock"] = "auto"

    # Bars to evaluate, as *close* times (as_of). 09:20 = first 5m bar (09:15-09:20).
    bar_from: time = time(9, 20)
    bar_to: time = time(15, 25)
    exit_time: time = time(15, 15)     # flat by this close; no overnight holds

    # Target/stop race on the underlying (configurable).
    atr_period: int = 14
    atr_target: float = 1.0
    atr_stop: float = 1.0
    pct_target: float = 0.5            # +0.5% in the signal direction
    pct_stop: float = 0.3              # -0.3% against
    horizons_minutes: tuple[int, ...] = (15, 30, 60)

    # A symbol that stays Entry Possible on consecutive bars is one trade until it turns off.
    cooldown_bars: int = 0
    # If target and stop print in the same 5m bar, count as a stop (conservative).
    same_bar_policy: Literal["stop", "target"] = "stop"

    symbols: Optional[Sequence[str]] = None   # None = all constituents
    force_fetch: bool = False                 # ignore cache and hit the API again
    # Download series the cache does not have, and leave series that are already there.
    refetch_missing: bool = False
    # Drop sessions shorter than this. A normal cash session is 75 five-minute bars.
    min_session_bars: int = 60
    # Extra process-local download cap. 0 leaves the client's own limiter alone.
    # The live app's limiter does not span processes, so a backtest can still
    # share the Upstox budget with a running app unless these are set.
    max_rps: float = 0.0
    concurrency: int = 0

    @property
    def start_date(self) -> date:
        """First replay session, walking weekdays back from end_date (holidays dropped later)."""
        from datetime import timedelta
        d, left = self.end_date, self.days
        first = d
        while left > 0:
            first = d
            left -= 1
            d = d - timedelta(days=1)
            while d.weekday() >= 5:
                d = d - timedelta(days=1)
        return first
