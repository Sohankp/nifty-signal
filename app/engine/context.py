"""Per-instrument computation context: 5m frame with session fields, closed 15m/60m frames, the
5m->15m/60m mapping, daily frame, and cached indicators keyed by (frame, name, params)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from ..market_calendar import BARS_PER_SESSION
from . import indicators as ind


def _resample(df5: pd.DataFrame, bars: int, session_date: date, as_of: datetime) -> pd.DataFrame:
    x = df5.assign(bucket=df5["slot"] // bars)
    g = x.groupby(["date", "bucket"], sort=True)
    out = pd.DataFrame({
        "ts": g["ts"].first(), "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
        "close": g["close"].last(), "volume": g["volume"].sum(), "n": g["slot"].count(),
        "last_ct": g["ct"].last(),
    }).reset_index()
    last_bucket = (BARS_PER_SESSION - 1) // bars
    full = out["n"] == bars
    # the last bucket of a past (complete) session may hold fewer bars (e.g. 15:15-15:30 hour)
    tail_ok = (out["bucket"] == last_bucket) & (out["date"] != session_date)
    out = out[full | tail_ok].reset_index(drop=True)
    out["ct"] = out["last_ct"]
    return out.drop(columns=["last_ct"])


class InstrumentCtx:
    def __init__(self, intraday: pd.DataFrame, daily: pd.DataFrame, session_date: date, as_of: datetime,
                 has_volume: bool = True):
        df = intraday.copy().reset_index(drop=True)
        df["date"] = df["ts"].dt.date
        df["ct"] = df["ts"] + timedelta(minutes=5)
        open_min = 9 * 60 + 15
        df["slot"] = ((df["ts"].dt.hour * 60 + df["ts"].dt.minute) - open_min) // 5
        self.has_volume = has_volume
        if has_volume:
            df["vwap"] = ind.session_vwap(df)
        else:
            df["vwap"] = np.nan
        df["atr14"] = ind.atr(df, 14)
        rng = (df["high"] - df["low"]).replace(0, np.nan)
        df["body"] = ((df["close"] - df["open"]).abs() / rng).fillna(0.0)
        # RVOL: same time slot, mean of the previous 10 sessions
        if has_volume:
            slot_mean = df.groupby("slot")["volume"].transform(lambda s: s.shift(1).rolling(10, min_periods=3).mean())
            fallback = df["volume"].shift(1).rolling(20, min_periods=5).mean()
            df["rvol"] = df["volume"] / slot_mean.fillna(fallback).replace(0, np.nan)
        else:
            df["rvol"] = np.nan
        self.df5 = df
        self.session_date = session_date
        self.as_of = as_of
        self.i = len(df) - 1
        today = np.flatnonzero(df["date"].to_numpy() == session_date)
        self.t0 = int(today[0]) if len(today) else self.i
        self.df15 = _resample(df, 3, session_date, as_of)
        self.df60 = _resample(df, 12, session_date, as_of)
        ct5 = df["ct"].to_numpy()
        self.map15 = np.searchsorted(self.df15["ct"].to_numpy(), ct5, side="right") - 1
        self.map60 = np.searchsorted(self.df60["ct"].to_numpy(), ct5, side="right") - 1
        d = daily.copy().reset_index(drop=True)
        d = d[pd.to_datetime(d["date"]).dt.date < session_date].reset_index(drop=True)
        self.daily = d
        self._cache: Dict[Tuple, pd.Series] = {}

    # ---------------------------------------------------------------- helpers
    def frame(self, tf: str) -> pd.DataFrame:
        return {"5": self.df5, "15": self.df15, "60": self.df60, "D": self.daily}[tf]

    def ind(self, tf: str, name: str, *args) -> pd.Series:
        key = (tf, name, args)
        if key not in self._cache:
            f = self.frame(tf)
            if name == "ema":
                v = ind.ema(f["close"], args[0])
            elif name == "atr":
                v = ind.atr(f, args[0])
            elif name == "adx":
                v = ind.adx(f, args[0])
            elif name == "st_dir":
                v = ind.supertrend(f, args[0], args[1])[1]
            elif name == "st_line":
                v = ind.supertrend(f, args[0], args[1])[0]
            elif name == "rsi":
                v = ind.rsi(f["close"], args[0])
            elif name in ("macd", "macd_sig", "macd_hist"):
                m, s, h = ind.macd(f["close"], *args)
                v = {"macd": m, "macd_sig": s, "macd_hist": h}[name]
            elif name in ("bb_mid", "bb_up", "bb_lo"):
                mid, up, lo = ind.bollinger(f["close"], args[0], args[1])
                v = {"bb_mid": mid, "bb_up": up, "bb_lo": lo}[name]
            elif name == "vol_sma":
                v = f["volume"].rolling(args[0]).mean()
            else:
                raise KeyError(name)
            self._cache[key] = v
        return self._cache[key]

    def k15(self, j: Optional[int] = None) -> int:
        return int(self.map15[self.i if j is None else j])

    def k60(self, j: Optional[int] = None) -> int:
        return int(self.map60[self.i if j is None else j])

    def tod(self, j: Optional[int] = None) -> time:
        return self.df5["ct"].iloc[self.i if j is None else j].time()

    def today_positions(self) -> range:
        return range(self.t0, self.i + 1)

    def bars_today(self) -> int:
        return self.i - self.t0 + 1

    @property
    def last(self) -> pd.Series:
        return self.df5.iloc[self.i]

    @property
    def day_open(self) -> float:
        return float(self.df5["open"].iloc[self.t0])

    @property
    def prev_day(self) -> Optional[pd.Series]:
        return self.daily.iloc[-1] if len(self.daily) else None

    def pos_at(self, ct) -> Optional[int]:
        """Position of this instrument's last 5m bar with close time <= ct (cross-instrument checks)."""
        p = int(self.df5["ct"].searchsorted(ct, side="right")) - 1
        return p if p >= 0 else None
