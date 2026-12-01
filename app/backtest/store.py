"""On-disk bar cache. Reruns with a complete cache make zero API calls.

A cache that is missing sector, VIX, Nifty, or equity series is not complete.
``series_gaps`` names what is still absent so a rerun can fetch only those series.
"""
from __future__ import annotations

import json
import pickle
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd

from ..market_calendar import BARS_PER_SESSION


def _empty_5m() -> pd.DataFrame:
    return pd.DataFrame({
        "ts": pd.Series(dtype="datetime64[ns, Asia/Kolkata]"),
        "open": pd.Series(dtype="float64"),
        "high": pd.Series(dtype="float64"),
        "low": pd.Series(dtype="float64"),
        "close": pd.Series(dtype="float64"),
        "volume": pd.Series(dtype="float64"),
        "oi": pd.Series(dtype="float64"),
    })


def _empty_daily() -> pd.DataFrame:
    return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "oi"])


def frame_ok(df) -> bool:
    """True when a cached frame exists and has at least one row."""
    return df is not None and not getattr(df, "empty", True)


@dataclass(frozen=True)
class SeriesGap:
    """One series the cache does not have, and the strategies that feel it."""

    kind: str
    name: str
    strategies: tuple
    note: str

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"


@dataclass
class BarStore:
    """All series needed to rebuild a point-in-time MarketSnapshot."""

    equity_5m: Dict[str, pd.DataFrame] = field(default_factory=dict)
    equity_daily: Dict[str, pd.DataFrame] = field(default_factory=dict)
    # Stitched near-month futures (including "NIFTY"), one row per 5m bar of each session.
    fut_5m: Dict[str, pd.DataFrame] = field(default_factory=dict)
    sector_5m: Dict[str, pd.DataFrame] = field(default_factory=dict)
    sector_daily: Dict[str, pd.DataFrame] = field(default_factory=dict)
    vix_5m: pd.DataFrame = field(default_factory=_empty_5m)
    nifty_daily: pd.DataFrame = field(default_factory=_empty_daily)
    constituents: List[dict] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)

    def sessions_in(self, start: date, end: date) -> List[date]:
        """Trading days that actually have equity 5m bars in [start, end]."""
        found: set[date] = set()
        for df in self.equity_5m.values():
            if df is None or df.empty:
                continue
            days = pd.to_datetime(df["ts"]).dt.date
            found.update(d for d in days.unique() if start <= d <= end)
        return sorted(found)

    def save(self, cache_dir: Path) -> None:
        cache_dir = Path(cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "equity_5m": self.equity_5m,
            "equity_daily": self.equity_daily,
            "fut_5m": self.fut_5m,
            "sector_5m": self.sector_5m,
            "sector_daily": self.sector_daily,
            "vix_5m": self.vix_5m,
            "nifty_daily": self.nifty_daily,
            "constituents": self.constituents,
            "meta": self.meta,
        }
        tmp = cache_dir / "store.pkl.tmp"
        dest = cache_dir / "store.pkl"
        tmp.write_bytes(pickle.dumps(payload, protocol=5))
        tmp.replace(dest)
        (cache_dir / "meta.json").write_text(json.dumps(self.meta, indent=2, default=str) + "\n")

    @classmethod
    def load(cls, cache_dir: Path) -> Optional["BarStore"]:
        dest = Path(cache_dir) / "store.pkl"
        if not dest.exists():
            return None
        payload = pickle.loads(dest.read_bytes())
        return cls(**payload)

    def _want(self, symbols: Optional[Sequence[str]]) -> List[str]:
        if symbols:
            return list(symbols)
        return [c["symbol"] for c in self.constituents]

    def _sectors_for(self, symbols: Sequence[str]) -> List[str]:
        want = set(symbols)
        names = []
        for c in self.constituents:
            if c.get("symbol") in want and c.get("sector_index"):
                names.append(c["sector_index"])
        return sorted(set(names))

    def _symbols_in_sector(self, name: str, symbols: Sequence[str]) -> List[str]:
        want = set(symbols)
        return [c["symbol"] for c in self.constituents
                if c.get("sector_index") == name and c.get("symbol") in want]

    def series_gaps(self, symbols: Optional[Sequence[str]] = None, *,
                    include_futures: bool = False) -> List[SeriesGap]:
        """Series that are absent. Required inputs are always listed.

        Stock futures are optional: they only feed ``oi_buildup_futures``. Pass
        ``include_futures=True`` to list them (the ``--refetch-missing`` path does).
        """
        want = self._want(symbols)
        gaps: List[SeriesGap] = []
        for sym in want:
            if not frame_ok(self.equity_5m.get(sym)):
                gaps.append(SeriesGap(
                    "equity_5m", sym, (),
                    f"no 5m bars; every strategy is skipped for {sym}",
                ))
            if not frame_ok(self.equity_daily.get(sym)):
                gaps.append(SeriesGap(
                    "equity_daily", sym, ("orb30_filtered", "cpr_pivot", "pdh_pdl_breakout",
                                          "rel_strength", "gap_first_candle", "mtf_structure"),
                    f"no daily bars; daily-history strategies are degraded for {sym}",
                ))
            if include_futures and not frame_ok(self.fut_5m.get(sym)):
                gaps.append(SeriesGap(
                    "fut_5m", sym, ("oi_buildup_futures",),
                    f"no futures price/OI; oi_buildup_futures is NA for {sym}",
                ))
        if not frame_ok(self.fut_5m.get("NIFTY")):
            gaps.append(SeriesGap(
                "nifty_5m", "NIFTY", ("rel_strength", "orb30_filtered"),
                "no Nifty 5m series; rel_strength returns NA and orb30_filtered cannot pass Nifty vs VWAP",
            ))
        if not frame_ok(self.nifty_daily):
            gaps.append(SeriesGap(
                "nifty_daily", "NIFTY", ("rel_strength",),
                "no Nifty daily series; rel_strength cannot compute the Nifty day change",
            ))
        if not frame_ok(self.vix_5m):
            gaps.append(SeriesGap(
                "vix_5m", "INDIA VIX", (),
                "India VIX is missing, so the Entry Possible 'no VIX spike' gate is skipped (it passes)",
            ))
        for name in self._sectors_for(want):
            held = self._symbols_in_sector(name, want)
            shown = ", ".join(held[:8]) + (f" (+{len(held) - 8} more)" if len(held) > 8 else "")
            if not frame_ok(self.sector_5m.get(name)):
                gaps.append(SeriesGap(
                    "sector_5m", name, ("rel_strength",),
                    f"sector 5m missing; rel_strength drops its sector filter for {shown or name}",
                ))
            if not frame_ok(self.sector_daily.get(name)):
                gaps.append(SeriesGap(
                    "sector_daily", name, ("rel_strength",),
                    f"sector daily missing; rel_strength drops its sector filter for {shown or name}",
                ))
        return gaps

    def session_bar_count(self, session_date: date) -> int:
        """Most 5m bars any equity or the Nifty series has on this date."""
        best = 0
        frames = list(self.equity_5m.values())
        nifty = self.fut_5m.get("NIFTY")
        if nifty is not None:
            frames.append(nifty)
        for df in frames:
            if not frame_ok(df) or "ts" not in getattr(df, "columns", []):
                continue
            n = int((pd.to_datetime(df["ts"]).dt.date == session_date).sum())
            if n > best:
                best = n
        return best

    def partition_sessions(self, sessions: Sequence[date], min_bars: int):
        """Split dates into (kept, excluded).

        A weekend date is never a normal session (Diwali Muhurat 2026 fell on
        Sunday 8 Nov). A session with fewer than ``min_bars`` five-minute bars
        is not a full day (a normal session has 75).
        """
        kept: List[date] = []
        excluded: List[tuple] = []
        for d in sessions:
            reasons = []
            if d.weekday() >= 5:
                reasons.append(f"weekend ({d.strftime('%A')})")
            n = self.session_bar_count(d)
            if n < min_bars:
                reasons.append(
                    f"short session ({n} five-minute bars < {min_bars}; "
                    f"a normal session has {BARS_PER_SESSION})"
                )
            if reasons:
                excluded.append((d, "; ".join(reasons)))
            else:
                kept.append(d)
        return kept, excluded

    def is_complete(self, start: date, end: date, symbols: Optional[List[str]] = None) -> bool:
        want = symbols or [c["symbol"] for c in self.constituents]
        if not want or not self.equity_5m:
            return False
        sess = self.sessions_in(start, end)
        if len(sess) < 1:
            return False
        for sym in want:
            df = self.equity_5m.get(sym)
            if not frame_ok(df):
                return False
        if not frame_ok(self.fut_5m.get("NIFTY")):
            # Index fallback is recorded in meta; still require some Nifty series.
            if self.meta.get("nifty_source") not in {"future", "index", "mock"}:
                return False
        # Sector, VIX, daily, and Nifty frames. A partial cache is not complete.
        # Stock futures are reported separately and do not fail this check.
        if self.series_gaps(want, include_futures=False):
            return False
        return True
