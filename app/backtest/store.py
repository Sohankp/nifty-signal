"""On-disk bar cache. Reruns with a complete cache make zero API calls."""
from __future__ import annotations

import json
import pickle
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd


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

    def is_complete(self, start: date, end: date, symbols: Optional[List[str]] = None) -> bool:
        want = symbols or [c["symbol"] for c in self.constituents]
        if not want or not self.equity_5m:
            return False
        sess = self.sessions_in(start, end)
        if len(sess) < 1:
            return False
        for sym in want:
            df = self.equity_5m.get(sym)
            if df is None or df.empty:
                return False
        if self.fut_5m.get("NIFTY") is None or self.fut_5m["NIFTY"].empty:
            # Index fallback is recorded in meta; still require some Nifty series.
            if self.meta.get("nifty_source") not in {"future", "index", "mock"}:
                return False
        return True
