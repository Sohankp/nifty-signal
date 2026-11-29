"""MockProvider: seeded, realistic-looking synthetic market data. Needs no API key.

Model: per-bar log returns = beta * market factor + sector factor + idiosyncratic noise, with an
AR(1) term and a per-session drift so that trend days and chop days both occur. Volume follows the
usual intraday U-shape and rises with absolute returns. Futures OI, an option chain (two monthly
expiries, Black-Scholes premiums, 09:30 OI baseline), IV / IV Rank, India VIX and sector indices
are generated consistently with the price path. Same seed + same date => same data.
NOTHING here is real market data.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from ..market_calendar import (BARS_PER_SESSION, IST, SESSION_CLOSE, SESSION_OPEN, monthly_expiries,
                               next_weekday, parse_hhmm, prev_weekday, session_bar_starts)
from .base import DataProvider, IndexData, MarketSnapshot, OptionChain, SymbolData


def _seed(*parts) -> int:
    h = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return int(h[:12], 16)


def strike_step_for(price: float) -> float:
    for lim, step in [(250, 2.5), (500, 5), (1000, 10), (2000, 20), (5000, 50), (10000, 100)]:
        if price < lim:
            return step
    return 250.0


def _norm_cdf(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + np.vectorize(math.erf)(x / math.sqrt(2.0)))


def bs_price(S, K, T, sigma, r=0.065, call=True):
    K = np.asarray(K, dtype=float)
    sigma = np.asarray(sigma, dtype=float)
    T = max(T, 1e-4)
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if call:
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


class MockProvider(DataProvider):
    name = "mock"

    def __init__(self, settings):
        self.s = settings
        cfg = json.loads(open(settings.CONSTITUENTS_PATH).read())
        self.constituents = cfg["constituents"]
        self.index_cfg = cfg["index"]

    # ------------------------------------------------------------------ clock
    def _resolve_clock(self, now: datetime | None = None) -> tuple[date, int]:
        """Return (session_date, number of closed 5m bars in that session)."""
        now = now or datetime.now(IST)
        sim = self.s.MOCK_SIM_TIME
        open_dt = datetime.combine(now.date(), SESSION_OPEN, tzinfo=IST)
        if sim == "auto":
            if now.weekday() < 5 and open_dt + timedelta(minutes=5) <= now <= datetime.combine(now.date(), SESSION_CLOSE, tzinfo=IST):
                n = int((now - open_dt).total_seconds() // 300)
                return now.date(), max(1, min(BARS_PER_SESSION, n))
            sim = self.s.MOCK_FALLBACK_TIME
        d = now.date() if now.weekday() < 5 else prev_weekday(now.date())
        t = parse_hhmm(sim)
        n = int(((t.hour * 60 + t.minute) - (9 * 60 + 15)) // 5)
        return d, max(1, min(BARS_PER_SESSION, n))

    # ------------------------------------------------------------------ factors
    def _sessions(self, d: date) -> list[date]:
        out = [d]
        for _ in range(self.s.MOCK_PRIOR_SESSIONS):
            out.insert(0, prev_weekday(out[0]))
        return out

    def _factor(self, key: str, d: date, drift_sd: float, bar_sd: float, gap_sd: float):
        rng = np.random.default_rng(_seed(self.s.MOCK_SEED, key, d.isoformat()))
        drift = rng.normal(0, drift_sd)
        k = np.arange(BARS_PER_SESSION)
        vol_mult = 1 + 1.2 * np.exp(-k / 5) + 0.3 * np.exp(-(BARS_PER_SESSION - 1 - k) / 8)   # busier open/close
        eps = rng.normal(0, bar_sd, BARS_PER_SESSION) * vol_mult
        r = np.empty(BARS_PER_SESSION)
        prev = 0.0
        for k in range(BARS_PER_SESSION):
            prev = 0.15 * prev + eps[k]
            r[k] = drift / BARS_PER_SESSION + prev
        return rng.normal(0, gap_sd), r

    @staticmethod
    def _vol_profile() -> np.ndarray:
        k = np.arange(BARS_PER_SESSION)
        return 1 + 1.6 * np.exp(-k / 6) + 0.9 * np.exp(-(BARS_PER_SESSION - 1 - k) / 8)

    def _daily_history(self, key: str, end_close: float, n: int, first_session: date, vol: float, base_volume: float):
        rng = np.random.default_rng(_seed(self.s.MOCK_SEED, key, "daily"))
        trend = rng.normal(0.0003, 0.0008)
        rets = rng.normal(trend, vol, n)
        closes = end_close / np.exp(np.cumsum(rets[::-1]))[::-1]
        closes = np.append(closes[1:], end_close)
        opens = np.append(closes[0] * (1 - rets[0]), closes[:-1]) * (1 + rng.normal(0, vol * 0.3, n))
        hi = np.maximum(opens, closes) * (1 + np.abs(rng.normal(0, vol * 0.5, n)))
        lo = np.minimum(opens, closes) * (1 - np.abs(rng.normal(0, vol * 0.5, n)))
        days, d = [], first_session
        for _ in range(n):
            d = prev_weekday(d)
            days.append(d)
        days = days[::-1]
        return pd.DataFrame({"date": days, "open": opens, "high": hi, "low": lo, "close": closes,
                             "volume": base_volume * BARS_PER_SESSION * rng.lognormal(0, 0.3, n)})

    def _build_path(self, key, sessions, n_today, start_price, beta, legs, idio_drift_sd, idio_bar_sd,
                    base_volume, has_volume=True):
        """Return (intraday df incl. today partial, list of per-session full returns)."""
        rows, price = [], start_price
        prof = self._vol_profile()
        for si, d in enumerate(sessions):
            gap = 0.0
            r = np.zeros(BARS_PER_SESSION)
            for (fkey, w) in legs:
                g, fr = fkey(d)
                gap += w * g
                r += w * fr
            r *= beta
            gi, ir = self._factor(key, d, idio_drift_sd, idio_bar_sd, 0.003)
            gap += gi
            r += ir
            # "story" sessions: ~20% of stock-days trend hard (news/flows) with heavier volume
            srng = np.random.default_rng(_seed(self.s.MOCK_SEED, key, "story", d.isoformat()))
            story = has_volume and idio_drift_sd > 0 and srng.random() < self.s.MOCK_TREND_DAY_PROB
            if story:
                sign = 1.0 if srng.random() < 0.5 else -1.0
                start_k = int(srng.integers(4, 30))
                ramp = np.zeros(BARS_PER_SESSION)
                ramp[start_k:] = sign * srng.uniform(0.02, 0.035) / (BARS_PER_SESSION - start_k)
                r += ramp
            rng = np.random.default_rng(_seed(self.s.MOCK_SEED, key, "bars", d.isoformat()))
            n = n_today if si == len(sessions) - 1 else BARS_PER_SESSION
            starts = session_bar_starts(d)
            o = price * math.exp(gap)
            for k in range(n):
                c = o * math.exp(r[k])
                wig = abs(idio_bar_sd) * 0.8
                h = max(o, c) * (1 + abs(rng.normal(0, wig)))
                lo = min(o, c) * (1 - abs(rng.normal(0, wig)))
                z = abs(r[k]) / max(idio_bar_sd, 1e-6)
                v = base_volume * prof[k] * rng.lognormal(0, 0.35) * (1 + 0.45 * z) if has_volume else 0.0
                if has_volume and story and k >= start_k:
                    v *= 1.6
                rows.append((starts[k], o, h, lo, c, float(round(v))))
                o = c
            price = o
            if si < len(sessions) - 1:
                price = o  # carry close
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        return df

    @staticmethod
    def _daily_from_intraday(df: pd.DataFrame, exclude: date) -> pd.DataFrame:
        x = df.assign(date=df["ts"].dt.date)
        x = x[x["date"] != exclude]
        g = x.groupby("date")
        return pd.DataFrame({"open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
                             "close": g["close"].last(), "volume": g["volume"].sum()}).reset_index()

    # ------------------------------------------------------------------ main
    def get_snapshot(self, now: datetime | None = None) -> MarketSnapshot:
        d, n_today = self._resolve_clock(now)
        sessions = self._sessions(d)
        as_of = session_bar_starts(d)[n_today - 1] + timedelta(minutes=5)
        mkt = lambda day: self._factor("MKT", day, 0.006, 0.0009, 0.004)   # noqa: E731
        sector_names = sorted({c["sector_index"] for c in self.constituents})
        sec_fn = {s: (lambda day, s=s: self._factor("SEC:" + s, day, 0.005, 0.0006, 0.002)) for s in sector_names}

        def full(key, start_price, beta, legs, dsd, bsd, base_vol, vol_daily, has_volume=True):
            intr = self._build_path(key, sessions, n_today, start_price, beta, legs, dsd, bsd, base_vol, has_volume)
            hist = self._daily_history(key, start_price, self.s.MOCK_DAILY_HISTORY, sessions[0], vol_daily, base_vol)
            recent = self._daily_from_intraday(intr, d)
            daily = pd.concat([hist, recent], ignore_index=True)
            return intr, daily

        # NIFTY near-month future (has volume)
        npx = float(self.index_cfg["approx_price"])
        n_intr, n_daily = full("NIFTY", npx, 1.0, [(mkt, 1.0)], 0.0, 0.0002, 9000, 0.009)
        nifty = IndexData("NIFTY", n_intr, n_daily, True)

        sectors = {}
        for s in sector_names:
            si, sd = full("SECIDX:" + s, 20000.0, 1.0, [(mkt, 1.0), (sec_fn[s], 1.0)], 0.0, 0.0002, 0, 0.011, False)
            sectors[s] = IndexData(s, si, sd, False)

        rng_v = np.random.default_rng(_seed(self.s.MOCK_SEED, "VIX", d.isoformat()))
        vix_open = rng_v.uniform(11.5, 17.0)
        vix = pd.DataFrame({"ts": session_bar_starts(d)[:n_today],
                            "close": vix_open * np.exp(np.cumsum(rng_v.normal(0, 0.006, n_today)))})
        vix.loc[0, "close"] = vix_open

        symbols, results = {}, {}
        for c in self.constituents:
            sym = c["symbol"]
            rng = np.random.default_rng(_seed(self.s.MOCK_SEED, sym, "static"))
            px = float(c["approx_price"]) * rng.uniform(0.9, 1.1)
            beta = rng.uniform(0.7, 1.3)
            base_vol = 3.0e7 / px / BARS_PER_SESSION * rng.uniform(0.5, 2.0) * 10
            intr, daily = full(sym, px, beta, [(mkt, 1.0), (sec_fn[c["sector_index"]], 1.0)], 0.008, 0.0016, base_vol, 0.015)
            symbols[sym] = self._derivatives(sym, c, intr, daily, d, n_today)
            rr = np.random.default_rng(_seed(self.s.MOCK_SEED, sym, "results", d.isoformat()))
            if rr.random() < 0.06:
                results[sym] = [prev_weekday(d), d, next_weekday(d)][int(rr.integers(0, 3))]
        return MarketSnapshot(as_of=as_of, session_date=d, symbols=symbols, nifty=nifty, sectors=sectors, vix=vix,
                              ban_list=set(), results_calendar=results, source="mock",
                              meta={"market_status": "simulated", "session_date": d.isoformat(),
                                    "data_label": "Mock (synthetic data)"})

    def _derivatives(self, sym, c, intr, daily, d, n_today) -> SymbolData:
        rng = np.random.default_rng(_seed(self.s.MOCK_SEED, sym, "deriv", d.isoformat()))
        today = intr[intr["ts"].dt.date == d].reset_index(drop=True)
        prev_close = float(daily["close"].iloc[-1])
        premium = 1.0 + rng.uniform(0.001, 0.006)
        # futures price + OI (regime +1 = positions being added, -1 = positions closing)
        regime = 1 if rng.random() < 0.6 else -1
        r = np.log(today["close"]).diff().fillna(np.log(today["close"].iloc[0] / prev_close)).to_numpy()
        prev_oi = float(rng.uniform(3e4, 1.5e5))
        doi = regime * np.abs(r) * 2.5 + rng.normal(0, 0.0015, len(r))
        oi = prev_oi * np.exp(np.cumsum(doi))
        fut = pd.DataFrame({"ts": today["ts"], "close": today["close"] * premium, "oi": oi.round()})

        spot = float(today["close"].iloc[-1])
        step = strike_step_for(spot)
        atm = round(spot / step) * step
        strikes = atm + step * np.arange(-12, 13)
        day_ret = spot / prev_close - 1
        tilt = np.clip(1.0 + 25 * day_ret + rng.normal(0, 0.15), 0.55, 1.5)       # >1 => put writing
        iv_atm = rng.uniform(18, 34)
        chains = {}
        for j, exp in enumerate(monthly_expiries(d, 2)):
            T = max((exp - d).days, 0.5) / 365.0
            m = (strikes - spot) / spot
            iv = iv_atm * (1 + 2.0 * m ** 2 - 0.3 * m) * (1 + 0.04 * j)
            liq = (0.35 if j else 1.0)
            base = rng.uniform(800, 4000) * liq
            call_oi = base * (np.exp(-((strikes - (spot + 3 * step)) / (5 * step)) ** 2) + 0.25) * rng.lognormal(0, 0.25, len(strikes))
            put_oi = base * tilt * (np.exp(-((strikes - (spot - 3 * step)) / (5 * step)) ** 2) + 0.25) * rng.lognormal(0, 0.25, len(strikes))
            frac_new = n_today / BARS_PER_SESSION * 0.25
            call_base = call_oi * (1 - frac_new * rng.uniform(0.2, 1.0, len(strikes)) / max(tilt, 0.6))
            put_base = put_oi * (1 - frac_new * rng.uniform(0.2, 1.0, len(strikes)) * tilt)
            cl = bs_price(spot, strikes, T, iv / 100, call=True)
            pl = bs_price(spot, strikes, T, iv / 100, call=False)
            far = np.abs(strikes - atm) / step
            spr = (0.004 + 0.002 * far) / liq * rng.uniform(0.6, 1.6, len(strikes))
            vol = (base * 3 * np.exp(-far / 4) * rng.lognormal(0, 0.3, len(strikes)))
            tab = pd.DataFrame({
                "strike": strikes, "call_oi": call_oi.round(), "put_oi": put_oi.round(),
                "call_oi_base": call_base.round(), "put_oi_base": put_base.round(),
                "call_ltp": np.maximum(cl, 0.05), "put_ltp": np.maximum(pl, 0.05), "iv": iv,
                "call_volume": vol.round(), "put_volume": (vol * tilt).round()})
            for side in ("call", "put"):
                mid = tab[f"{side}_ltp"]
                half = np.maximum(mid * spr / 2, 0.025)
                tab[f"{side}_bid"] = (mid - half).clip(lower=0.05)
                tab[f"{side}_ask"] = mid + half
            chains[exp] = OptionChain(exp, tab)
        return SymbolData(symbol=sym, sector=c["sector"], sector_index=c["sector_index"], intraday=intr, daily=daily,
                          fut=fut, fut_prev_close=prev_close * premium, fut_prev_oi=prev_oi, chains=chains,
                          iv_now=iv_atm, iv_rank=float(rng.uniform(5, 95)), iv_rank_is_proxy=False, strike_step=step)
