"""On-disk bar cache. Reruns with a complete cache make zero API calls.

A cache is complete only when its stored window covers the request and each
required series has bars on most replay weekdays. A frame with a single row is
not enough. Series that were tried and failed are recorded and do not by
themselves keep the cache incomplete.
"""
from __future__ import annotations

import json
import pickle
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from ..market_calendar import BARS_PER_SESSION

# More than half the requested weekdays. One holiday does not fail a month;
# a series that only has a single session does.
MOST_SESSION_FRACTION = 0.5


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


def weekdays_between(start: date, end: date) -> List[date]:
    if end < start:
        return []
    out: List[date] = []
    d = start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _parse_iso(value) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def frame_dates(df) -> set:
    """Calendar dates present on a 5m frame."""
    if not frame_ok(df) or "ts" not in getattr(df, "columns", []):
        return set()
    return set(pd.to_datetime(df["ts"]).dt.date.unique())


def covers_most(df, sessions: Sequence[date], fraction: float = MOST_SESSION_FRACTION) -> bool:
    """True when ``df`` has at least one bar on more than ``fraction`` of ``sessions``."""
    if not sessions:
        return frame_ok(df)
    have = frame_dates(df)
    hit = sum(1 for d in sessions if d in have)
    return hit > fraction * len(sessions)


def daily_row_count(df) -> int:
    if not frame_ok(df):
        return 0
    return int(len(df))


def min_daily_rows(n_weekdays: int) -> int:
    """How many daily rows count as a real history for this replay length."""
    if n_weekdays >= 15:
        return 30
    return max(5, n_weekdays)


@dataclass(frozen=True)
class SeriesGap:
    """One series the cache does not have, and the strategies that feel it."""

    kind: str
    name: str
    strategies: tuple
    note: str
    failed_reason: str = ""

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"


@dataclass(frozen=True)
class CoverageRow:
    """Session (or daily-row) coverage for one cached series."""

    kind: str
    name: str
    hit: int
    total: int
    adequate: bool
    note: str
    strategies: tuple = ()
    failed_reason: str = ""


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

    def failed_map(self) -> Dict[str, Any]:
        raw = self.meta.get("failed_series") or {}
        return raw if isinstance(raw, dict) else {}

    def covered_bounds(self) -> Tuple[Optional[date], Optional[date]]:
        """5m window this cache claims to hold.

        Stored warmup_start/replay_end win when both are present. Otherwise the
        span is inferred from equity 5m dates.
        """
        warm = _parse_iso(self.meta.get("warmup_start"))
        end = _parse_iso(self.meta.get("replay_end") or self.meta.get("covered_5m_end"))
        if warm is not None and end is not None:
            return warm, end
        dates: set = set()
        for df in self.equity_5m.values():
            dates |= frame_dates(df)
        if not dates:
            return None, None
        return min(dates), max(dates)

    def replay_window_covered(self, start: date, end: date) -> bool:
        c0, c1 = self.covered_bounds()
        if c0 is None or c1 is None:
            return False
        return c0 <= start and c1 >= end

    def missing_ranges(self, warmup: date, replay_end: date) -> List[Tuple[date, date]]:
        """Date spans the cache does not yet claim, so a later end date can be extended."""
        c0, c1 = self.covered_bounds()
        if c0 is None or c1 is None:
            return [(warmup, replay_end)]
        out: List[Tuple[date, date]] = []
        if warmup < c0:
            out.append((warmup, c0 - timedelta(days=1)))
        if replay_end > c1:
            out.append((c1 + timedelta(days=1), replay_end))
        return out

    def _session_row(self, kind: str, name: str, df, sessions: Sequence[date],
                     strategies: tuple, note: str) -> CoverageRow:
        have = frame_dates(df)
        hit = sum(1 for d in sessions if d in have) if sessions else (1 if frame_ok(df) else 0)
        total = len(sessions) if sessions else (1 if frame_ok(df) else 0)
        ident = f"{kind}:{name}"
        failed = self.failed_map().get(ident) or {}
        reason = ""
        if isinstance(failed, dict):
            reason = str(failed.get("reason") or "")
        elif failed:
            reason = str(failed)
        adequate = covers_most(df, sessions) if sessions else frame_ok(df)
        if not adequate and not note:
            note = f"{hit}/{total} replay weekdays have bars"
        return CoverageRow(kind, name, hit, total, adequate, note, strategies, reason)

    def _daily_row(self, kind: str, name: str, df, n_weekdays: int,
                   strategies: tuple, note: str) -> CoverageRow:
        hit = daily_row_count(df)
        total = min_daily_rows(n_weekdays)
        ident = f"{kind}:{name}"
        failed = self.failed_map().get(ident) or {}
        reason = str(failed.get("reason") or "") if isinstance(failed, dict) else (str(failed) if failed else "")
        adequate = hit >= total
        if not adequate:
            note = f"{hit} daily rows (need {total}); {note}" if note else f"{hit} daily rows (need {total})"
        return CoverageRow(kind, name, hit, total, adequate, note, strategies, reason)

    def coverage_rows(self, symbols: Optional[Sequence[str]] = None, replay_start: Optional[date] = None,
                      replay_end: Optional[date] = None, *, include_futures: bool = True) -> List[CoverageRow]:
        """Per-series coverage for the replay weekdays in ``[replay_start, replay_end]``."""
        want = self._want(symbols)
        sessions = weekdays_between(replay_start, replay_end) if replay_start and replay_end else []
        n = len(sessions)
        rows: List[CoverageRow] = []
        for sym in want:
            rows.append(self._session_row(
                "equity_5m", sym, self.equity_5m.get(sym), sessions, (),
                f"no 5m bars; every strategy is skipped for {sym}",
            ))
            rows.append(self._daily_row(
                "equity_daily", sym, self.equity_daily.get(sym), n,
                ("orb30_filtered", "cpr_pivot", "pdh_pdl_breakout", "rel_strength",
                 "gap_first_candle", "mtf_structure"),
                f"daily-history strategies are degraded for {sym}",
            ))
            if include_futures:
                rows.append(self._session_row(
                    "fut_5m", sym, self.fut_5m.get(sym), sessions, ("oi_buildup_futures",),
                    f"oi_buildup_futures is NA for {sym} on sessions without futures bars",
                ))
        rows.append(self._session_row(
            "nifty_5m", "NIFTY", self.fut_5m.get("NIFTY"), sessions,
            ("rel_strength", "orb30_filtered"),
            "rel_strength returns NA and orb30_filtered cannot pass Nifty vs VWAP without Nifty 5m bars",
        ))
        rows.append(self._daily_row(
            "nifty_daily", "NIFTY", self.nifty_daily, n, ("rel_strength",),
            "rel_strength cannot compute the Nifty day change",
        ))
        rows.append(self._session_row(
            "vix_5m", "INDIA VIX", self.vix_5m, sessions, (),
            "India VIX is missing, so the Entry Possible 'no VIX spike' gate is skipped (it passes)",
        ))
        for name in self._sectors_for(want):
            held = self._symbols_in_sector(name, want)
            shown = ", ".join(held[:8]) + (f" (+{len(held) - 8} more)" if len(held) > 8 else "")
            rows.append(self._session_row(
                "sector_5m", name, self.sector_5m.get(name), sessions, ("rel_strength",),
                f"rel_strength drops its sector filter for {shown or name}",
            ))
            rows.append(self._daily_row(
                "sector_daily", name, self.sector_daily.get(name), n, ("rel_strength",),
                f"rel_strength drops its sector filter for {shown or name}",
            ))
        return rows

    def series_gaps(self, symbols: Optional[Sequence[str]] = None, *,
                    include_futures: bool = False, replay_start: Optional[date] = None,
                    replay_end: Optional[date] = None, include_failed: bool = False) -> List[SeriesGap]:
        """Series that are absent or too thin to cover the replay weekdays.

        Stock futures are optional: they only feed ``oi_buildup_futures``. Pass
        ``include_futures=True`` to list them (the ``--refetch-missing`` path does).
        Keys in ``meta['failed_series']`` are omitted unless ``include_failed``.
        """
        if replay_start is not None and replay_end is not None:
            gaps: List[SeriesGap] = []
            for row in self.coverage_rows(symbols, replay_start, replay_end, include_futures=include_futures):
                if row.adequate and not row.failed_reason:
                    continue
                if row.failed_reason and not include_failed:
                    continue
                if row.adequate and row.failed_reason and not include_failed:
                    continue
                # A failed fetch that left the series inadequate is not a blocking gap
                # unless the caller asked to see failures.
                if row.failed_reason and not row.adequate and not include_failed:
                    continue
                if row.adequate:
                    continue
                # Mock VIX and stock futures only exist for the simulated session.
                # They stay visible in the coverage report and are not fetchable holes.
                if self.meta.get("source") == "mock" and row.kind in ("vix_5m", "fut_5m"):
                    continue
                gaps.append(SeriesGap(row.kind, row.name, row.strategies, row.note, row.failed_reason))
            return gaps
        want = self._want(symbols)
        gaps = []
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
        if not include_failed:
            failed = set(self.failed_map())
            gaps = [g for g in gaps if g.key not in failed]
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
        """True when the stored window covers ``[start, end]`` and required series do too.

        Tried-and-failed series (``meta['failed_series']``) are reported elsewhere
        and do not keep the cache incomplete. Stock futures are not required.
        """
        want = symbols or [c["symbol"] for c in self.constituents]
        if not want or not self.equity_5m:
            return False
        if not self.replay_window_covered(start, end):
            return False
        if self.series_gaps(want, include_futures=False, replay_start=start, replay_end=end,
                            include_failed=False):
            return False
        return True
