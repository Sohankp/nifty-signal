"""Provider abstraction. A provider returns one MarketSnapshot per refresh.

Conventions (all providers must follow them):
- Times are tz-aware Asia/Kolkata. Intraday frames hold CLOSED 5-minute candles only, indexed 0..n-1,
  with a `ts` column = candle START time, and columns open, high, low, close, volume.
- `intraday` contains several prior sessions plus today's session up to `as_of` (needed for RVOL,
  15m EMA200 warm-up, etc.).
- `daily` contains COMPLETED daily candles strictly before the current session.
- Optional data (futures OI, option chain, IV) may be None; strategies needing it return NA with a
  "data missing" reason.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Set

import pandas as pd


@dataclass
class OptionChain:
    """One expiry. `table` columns: strike, call_oi, put_oi, call_oi_base, put_oi_base (OI at the
    09:30 baseline snapshot), call_ltp, call_bid, call_ask, call_volume, put_ltp, put_bid, put_ask,
    put_volume, iv (percent). OI is in contracts."""
    expiry: date
    table: pd.DataFrame
    baseline_note: Optional[str] = None          # how call_oi_base/put_oi_base were obtained (live providers)


@dataclass
class SymbolData:
    symbol: str
    sector: str
    sector_index: Optional[str]
    intraday: pd.DataFrame
    daily: pd.DataFrame
    fut: Optional[pd.DataFrame] = None          # today's 5m: ts, close, oi (near+next month combined near rollover)
    fut_prev_close: Optional[float] = None
    fut_prev_oi: Optional[float] = None
    chains: Dict[date, OptionChain] = field(default_factory=dict)   # current and next expiry
    iv_now: Optional[float] = None
    iv_rank: Optional[float] = None
    iv_rank_is_proxy: bool = False
    strike_step: Optional[float] = None
    live: Optional[Dict[str, Any]] = None        # optional streaming tick (ltp, cp, oi, ...) for display only


@dataclass
class IndexData:
    """Index-like series. For NIFTY pass the near-month future (it has volume and OI)."""
    name: str
    intraday: pd.DataFrame                       # same layout as SymbolData.intraday; volume may be 0
    daily: pd.DataFrame
    has_volume: bool = True


@dataclass
class MarketSnapshot:
    as_of: datetime                              # close time of the last closed 5m candle
    session_date: date
    symbols: Dict[str, SymbolData]
    nifty: IndexData
    sectors: Dict[str, IndexData]
    vix: Optional[pd.DataFrame] = None           # today's 5m: ts, close
    ban_list: Set[str] = field(default_factory=set)
    results_calendar: Dict[str, date] = field(default_factory=dict)
    source: str = "mock"                         # mock | upstox | mock_fallback
    errors: Dict[str, str] = field(default_factory=dict)          # symbol -> why it was skipped
    warnings: Dict[str, List[str]] = field(default_factory=dict)  # symbol -> partial-data notes
    meta: Dict[str, Any] = field(default_factory=dict)            # market_status, session label, ...


class DataProvider(ABC):
    name: str = "base"

    @abstractmethod
    def get_snapshot(self) -> MarketSnapshot:
        """Fetch everything needed for one refresh of all Nifty 50 symbols."""

    def status(self) -> Dict[str, Any]:
        """Provider health details for /health (must never include secrets)."""
        return {"provider": self.name}

    def close(self) -> None:
        """Release network resources (optional)."""
