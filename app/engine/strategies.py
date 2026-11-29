"""The 14 strategy evaluators. Each reads its thresholds from the spec (`sp.params`) and returns an
Eval with state Bullish/Bearish/Neutral/NA, a reason built from the spec's reason template where
the template fits, and (Entry/Both layers) a trigger direction + bars-ago within the lookback."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from ..market_calendar import parse_hhmm
from ..providers.base import MarketSnapshot, SymbolData
from .context import InstrumentCtx
from .spec import StrategySpec

BULL, BEAR, NEU, NA = "Bullish", "Bearish", "Neutral", "NA"


@dataclass
class Eval:
    state: str
    reason: str
    values: Dict[str, Any] = field(default_factory=dict)
    trigger: Optional[str] = None
    trigger_bars_ago: Optional[int] = None


@dataclass
class MarketCtx:
    snap: MarketSnapshot
    sym: SymbolData
    nifty: InstrumentCtx
    sector: Optional[InstrumentCtx]
    lookback: int                      # entry trigger lookback (closed 5m bars)


class _Safe(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def _f(v):
    if isinstance(v, (bool, np.bool_)):
        return str(bool(v))
    if isinstance(v, (int, np.integer)):
        return str(int(v))
    if isinstance(v, (float, np.floating)):
        return "nan" if math.isnan(v) else f"{v:,.2f}"
    return str(v)


def fill(template: str, values: Dict[str, Any]) -> str:
    return template.format_map(_Safe({k: _f(v) for k, v in values.items()}))


def win(t: time, w) -> bool:
    return parse_hhmm(w[0]) <= t <= parse_hhmm(w[1])


def na_window(sp: StrategySpec, c: InstrumentCtx) -> Optional[Eval]:
    w = sp.params["window"]
    if not win(c.tod(), w):
        return Eval(NA, f"Outside active window {w[0]}-{w[1]} IST (last closed bar {c.tod().strftime('%H:%M')})")
    return None


def failed(conds: Dict[str, bool]) -> List[str]:
    return [k for k, v in conds.items() if not bool(v)]


def r2(x) -> float:
    return float(round(float(x), 2)) if x is not None and not (isinstance(x, float) and math.isnan(x)) else float("nan")


def scan_trigger(c: InstrumentCtx, lookback: int, fn: Callable[[int], Optional[str]]):
    """Check trigger at the last `lookback` closed 5m bars of today; return (dir, bars_ago) of most recent."""
    for ago in range(lookback):
        j = c.i - ago
        if j < c.t0:
            break
        d = fn(j)
        if d:
            return d, ago
    return None, None


def nifty_above_vwap(m: MarketCtx, c: InstrumentCtx, j: int) -> Optional[bool]:
    p = m.nifty.pos_at(c.df5["ct"].iloc[j])
    if p is None:
        return None
    r = m.nifty.df5.iloc[p]
    return bool(r["close"] > r["vwap"]) if not math.isnan(r["vwap"]) else None


# ============================================================ 1. ORB 30m
def orb30_filtered(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    if c.bars_today() < p["or_bars"]:
        return Eval(NA, "Opening range not complete")
    df = c.df5
    orb = df.iloc[c.t0:c.t0 + p["or_bars"]]
    orh, orl = float(orb["high"].max()), float(orb["low"].min())
    atrd = float(c.ind("D", "atr", 14).iloc[-1])
    width = orh - orl
    width_ok = p["or_width_atr_min"] * atrd <= width <= p["or_width_atr_max"] * atrd
    ef, es = c.ind("15", "ema", p["ema_fast"]), c.ind("15", "ema", p["ema_slow"])

    def conds(j, bull):
        r, k = df.iloc[j], c.k15(j)
        c15 = c.df15["close"].iloc[k]
        nv = nifty_above_vwap(m, c, j)
        if bull:
            return {"close>ORH": r["close"] > orh, f"body>={p['body_min']}": r["body"] >= p["body_min"],
                    f"rvol5>={p['rvol_min']}": r["rvol"] >= p["rvol_min"], "close>VWAP": r["close"] > r["vwap"],
                    "15m EMA50>EMA200 & close above": ef.iloc[k] > es.iloc[k] and c15 > max(ef.iloc[k], es.iloc[k]),
                    "OR width band": width_ok, "Nifty>VWAP": nv is True}
        return {"close<ORL": r["close"] < orl, f"body>={p['body_min']}": r["body"] >= p["body_min"],
                f"rvol5>={p['rvol_min']}": r["rvol"] >= p["rvol_min"], "close<VWAP": r["close"] < r["vwap"],
                "15m EMA50<EMA200 & close below": ef.iloc[k] < es.iloc[k] and c15 < min(ef.iloc[k], es.iloc[k]),
                "OR width band": width_ok, "Nifty<VWAP": nv is False}

    first = {BULL: None, BEAR: None}
    for j in range(c.t0 + p["or_bars"], c.i + 1):
        for d in (BULL, BEAR):
            if first[d] is None and all(conds(j, d == BULL).values()):
                first[d] = j
    last = df.iloc[c.i]
    v = {"close": r2(last["close"]), "orh30": r2(orh), "orl30": r2(orl), "vwap": r2(last["vwap"]),
         "rvol": r2(last["rvol"]), "or_width": r2(width), "atr_d": r2(atrd)}
    state = NEU
    if first[BULL] is not None and last["close"] > orh and last["close"] > last["vwap"]:
        state = BULL
    elif first[BEAR] is not None and last["close"] < orl and last["close"] < last["vwap"]:
        state = BEAR
    trig, ago = None, None
    for d in (BULL, BEAR):
        j = first[d]
        if j is not None and c.i - j < m.lookback and win(c.tod(j), p["trigger_window"]):
            trig, ago = d, c.i - j
            v["rvol"] = r2(df["rvol"].iloc[j])
    if state == BULL:
        reason = fill(sp.reason["bullish"], v)
    elif state == BEAR:
        reason = fill(sp.reason["bearish"], v)
    elif orl <= last["close"] <= orh:
        reason = fill(sp.reason["neutral"], v)
    else:
        f = failed(conds(c.i, last["close"] > orh))
        reason = f"Outside 30m range {v['orl30']}-{v['orh30']} but no qualified break; failed: {', '.join(f) or 'state lost'}"
    return Eval(state, reason, v, trig, ago)


# ============================================================ 2. VWAP pullback
def vwap_pullback(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    df = c.df5
    e1, e2 = c.ind("15", "ema", p["ema_fast"]), c.ind("15", "ema", p["ema_slow"])

    def stats(j):
        lo = max(c.t0, j - p["accept_bars"] + 1)
        w = df.iloc[lo:j + 1]
        n = len(w)
        above = int((w["close"] > w["vwap"]).sum())
        below = n - above
        need = math.ceil(p["accept_min"] / p["accept_bars"] * n)
        sgn = np.sign((w["close"] - w["vwap"]).to_numpy())
        crosses = int((np.diff(sgn) != 0).sum())
        ref = df["vwap"].iloc[max(c.t0, j - p["slope_bars"])]
        slope = df["vwap"].iloc[j] - ref
        return above, below, need, crosses, slope, n

    def state_at(j):
        r, k = df.iloc[j], c.k15(j)
        above, below, need, crosses, slope, n = stats(j)
        flat = abs(slope) / r["vwap"] * 100 < p["flat_slope_pct"]
        if crosses >= p["chop_crosses"] or flat:
            return NEU, (above, below, need, crosses, slope, n, flat)
        c15 = c.df15["close"].iloc[k]
        if e1.iloc[k] > e2.iloc[k] and c15 > e2.iloc[k] and r["close"] > r["vwap"] and slope > 0 and above >= need:
            return BULL, (above, below, need, crosses, slope, n, flat)
        if e1.iloc[k] < e2.iloc[k] and c15 < e2.iloc[k] and r["close"] < r["vwap"] and slope < 0 and below >= need:
            return BEAR, (above, below, need, crosses, slope, n, flat)
        return NEU, (above, below, need, crosses, slope, n, flat)

    def trig(j):
        st, _ = state_at(j)
        if st == NEU:
            return None
        r = df.iloc[j]
        rv_need = p["midday_rvol_min"] if win(c.tod(j), p["midday"]) else p["rvol_min"]
        if not (r["rvol"] >= rv_need):
            return None
        rng = range(max(c.t0, j - p["touch_lookback"] + 1), j + 1)
        if st == BULL:
            touch = any(df["low"].iloc[q] <= df["vwap"].iloc[q] + p["touch_atr"] * df["atr14"].iloc[q] for q in rng)
            return BULL if touch and r["close"] > r["vwap"] and r["close"] > r["open"] else None
        touch = any(df["high"].iloc[q] >= df["vwap"].iloc[q] - p["touch_atr"] * df["atr14"].iloc[q] for q in rng)
        return BEAR if touch and r["close"] < r["vwap"] and r["close"] < r["open"] else None

    st, (above, below, need, crosses, slope, n, flat) = state_at(c.i)
    last = df.iloc[c.i]
    v = {"vwap": r2(last["vwap"]), "close": r2(last["close"]), "crosses": crosses, "vwap_slope": r2(slope)}
    t, ago = scan_trigger(c, m.lookback, trig)
    if st == BULL:
        v["n"] = above
        return Eval(st, fill(sp.reason["bullish"], v), v, t, ago)
    if st == BEAR:
        v["n"] = below
        return Eval(st, fill(sp.reason["bearish"], v), v, t, ago)
    if crosses >= p["chop_crosses"]:
        reason = fill(sp.reason["neutral"], v)
    elif flat:
        reason = f"VWAP {v['vwap']} flat over {p['slope_bars']} bars"
    else:
        reason = f"15m trend, VWAP side, slope or acceptance ({above}/{n} above, need {need}) disagree"
    return Eval(NEU, reason, v, t, ago)


# ============================================================ 3. Supertrend MTF
def supertrend_mtf(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    k = c.k15()
    d15 = c.ind("15", "st_dir", p["period"], p["multiplier"]).iloc[k]
    d5 = c.ind("5", "st_dir", p["period"], p["multiplier"]).iloc[c.i]
    adxv = c.ind("15", "adx", p["adx_period"]).iloc[k]
    v = {"st15": r2(c.ind("15", "st_line", p["period"], p["multiplier"]).iloc[k]),
         "st5": r2(c.ind("5", "st_line", p["period"], p["multiplier"]).iloc[c.i]), "adx": r2(adxv),
         "dir15": "up" if d15 > 0 else "down", "dir5": "up" if d5 > 0 else "down"}
    if adxv >= p["adx_min"] and d15 > 0 and d5 > 0:
        return Eval(BULL, fill(sp.reason["bullish"], v), v)
    if adxv >= p["adx_min"] and d15 < 0 and d5 < 0:
        return Eval(BEAR, fill(sp.reason["bearish"], v), v)
    return Eval(NEU, fill(sp.reason["neutral"], v), v)


# ============================================================ 4. EMA cross filtered
def ema_cross_filtered(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    f15 = c.df15
    ef, es, et = c.ind("15", "ema", p["fast"]), c.ind("15", "ema", p["slow"]), c.ind("15", "ema", p["trend"])
    adxs = c.ind("15", "adx", p["adx_period"])
    vs = c.ind("15", "vol_sma", 20)

    def state_k(k):
        cl = f15["close"].iloc[k]
        sep = (ef.iloc[k] - es.iloc[k]) / cl * 100
        if adxs.iloc[k] < p["adx_min"] or abs(sep) < p["min_sep_pct"]:
            return NEU
        if sep > 0 and cl > et.iloc[k]:
            return BULL
        if sep < 0 and cl < et.iloc[k]:
            return BEAR
        return NEU

    def trig(j):
        k = c.k15(j)
        st = state_k(k)
        if st == NEU:
            return None
        sgn = np.sign((ef - es).to_numpy())
        for q in range(max(1, k - p["cross_lookback"] + 1), k + 1):
            crossed = sgn[q] != sgn[q - 1] and ((sgn[q] > 0) == (st == BULL))
            if crossed and f15["volume"].iloc[q] / vs.iloc[q] >= p["cross_rvol_min"]:
                r = c.df5.iloc[j]
                if (st == BULL and r["close"] > r["vwap"]) or (st == BEAR and r["close"] < r["vwap"]):
                    return st
        return None

    k = c.k15()
    st = state_k(k)
    v = {"e9": r2(ef.iloc[k]), "e21": r2(es.iloc[k]), "ema200": r2(et.iloc[k]), "adx": r2(adxs.iloc[k])}
    t, ago = scan_trigger(c, m.lookback, trig)
    if st == BULL:
        txt = fill(sp.reason["bullish"], v)
        return Eval(st, txt if t == BULL else txt.replace("crossed above", "above"), v, t, ago)
    if st == BEAR:
        txt = fill(sp.reason["bearish"], v)
        return Eval(st, txt if t == BEAR else txt.replace("crossed below", "below"), v, t, ago)
    reason = fill(sp.reason["neutral"], v)
    if adxs.iloc[k] >= p["adx_min"]:
        reason = f"EMA9/21 side conflicts with EMA200 {v['ema200']} or EMAs too close"
    return Eval(NEU, reason, v, t, ago)


# ============================================================ 5. CPR
def _cpr(row):
    H, L, C = row["high"], row["low"], row["close"]
    P = (H + L + C) / 3
    bc0 = (H + L) / 2
    tc0 = 2 * P - bc0
    return P, max(tc0, bc0), min(tc0, bc0), 2 * P - L, 2 * P - H


def cpr_pivot(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    d = c.daily
    if len(d) < 2:
        return Eval(NA, "Data missing: daily history")
    P, TC, BC, R1, S1 = _cpr(d.iloc[-1])
    widths = []
    for _, row in d.iloc[-(p["pct_lookback"] + 1):-1].iterrows():
        pp, tc, bc, _, _ = _cpr(row)
        widths.append((tc - bc) / pp * 100)
    wpct = (TC - BC) / P * 100
    p_lo, p_hi = np.percentile(widths, p["narrow_pct"]), np.percentile(widths, p["wide_pct"])
    narrow, wide = wpct <= p_lo, wpct >= p_hi
    o = c.day_open
    df = c.df5

    def state_at(j):
        cl = df["close"].iloc[j]
        if wide:
            return NEU
        if o > TC and cl > TC and cl > P:
            return BULL
        if o < BC and cl < BC and cl < P:
            return BEAR
        return NEU

    def trig(j):
        st = state_at(j)
        r = df.iloc[j]
        if st == BULL and ((r["low"] <= TC * (1 + p["touch_tol"]) and r["close"] > TC and r["close"] > r["open"])
                           or (r["close"] > R1 and r["rvol"] >= p["rvol_min"])):
            return BULL
        if st == BEAR and ((r["high"] >= BC * (1 - p["touch_tol"]) and r["close"] < BC and r["close"] < r["open"])
                           or (r["close"] < S1 and r["rvol"] >= p["rvol_min"])):
            return BEAR
        return None

    st = state_at(c.i)
    cl = df["close"].iloc[c.i]
    v = {"close": r2(cl), "tc": r2(TC), "bc": r2(BC), "pivot": r2(P), "r1": r2(R1), "s1": r2(S1), "w": round(wpct, 3),
         "narrow_or_normal": "narrow, trend-day candidate" if narrow else ("wide" if wide else "normal")}
    t, ago = scan_trigger(c, m.lookback, trig)
    if st == BULL:
        return Eval(st, fill(sp.reason["bullish"], v), v, t, ago)
    if st == BEAR:
        return Eval(st, fill(sp.reason["bearish"], v), v, t, ago)
    if wide:
        reason = f"Wide CPR ({v['w']}% >= p{p['wide_pct']}): range day, no directional vote"
    elif BC <= cl <= TC:
        reason = fill(sp.reason["neutral"], v)
    else:
        reason = f"Price {v['close']} outside CPR but day opened on the other side/inside ({r2(o)})"
    return Eval(NEU, reason, v, t, ago)


# ============================================================ 6. PDH / PDL
def pdh_pdl_breakout(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    d = c.daily
    pdh, pdl = float(d["high"].iloc[-1]), float(d["low"].iloc[-1])
    dc = float(d["close"].iloc[-1])
    e20, e50 = c.ind("D", "ema", p["ema_fast"]).iloc[-1], c.ind("D", "ema", p["ema_slow"]).iloc[-1]
    up, dn = dc > e20 > e50, dc < e20 < e50
    atrd = float(c.ind("D", "atr", 14).iloc[-1])
    df, o = c.df5, c.day_open

    def retest_ok(j, bull):
        if bull and o <= pdh:
            return True
        if not bull and o >= pdl:
            return True
        lvl = pdh if bull else pdl
        for q in range(c.t0, j + 1):
            r = df.iloc[q]
            near = abs((r["low"] if bull else r["high"]) - lvl) <= p["retest_atr"] * r["atr14"]
            if near and ((r["close"] > lvl) if bull else (r["close"] < lvl)):
                return True
        return False

    def conds(j, bull):
        r = df.iloc[j]
        c15 = c.df15["close"].iloc[c.k15(j)]
        if bull:
            return {"15m close>PDH": c15 > pdh, "close>VWAP": r["close"] > r["vwap"], "daily trend up": up,
                    "move<1 ATR(D)": (r["close"] - o) < p["max_move_atr"] * atrd, "retest": retest_ok(j, True)}
        return {"15m close<PDL": c15 < pdl, "close<VWAP": r["close"] < r["vwap"], "daily trend down": dn,
                "move<1 ATR(D)": (o - r["close"]) < p["max_move_atr"] * atrd, "retest": retest_ok(j, False)}

    first = {BULL: None, BEAR: None}
    for j in c.today_positions():
        for dd in (BULL, BEAR):
            if first[dd] is None and all(conds(j, dd == BULL).values()) and df["rvol"].iloc[j] >= p["rvol_min"]:
                first[dd] = j
    last = df.iloc[c.i]
    c15 = c.df15["close"].iloc[c.k15()]
    v = {"close": r2(c15), "pdh": r2(pdh), "pdl": r2(pdl), "rvol": r2(last["rvol"])}
    t, ago = None, None
    for dd in (BULL, BEAR):
        if first[dd] is not None and c.i - first[dd] < m.lookback:
            t, ago = dd, c.i - first[dd]
            v["rvol"] = r2(df["rvol"].iloc[first[dd]])
    cb, cbe = conds(c.i, True), conds(c.i, False)
    if all(cb.values()):
        return Eval(BULL, fill(sp.reason["bullish"], v), v, t, ago)
    if all(cbe.values()):
        return Eval(BEAR, fill(sp.reason["bearish"], v), v, t, ago)
    if pdl <= c15 <= pdh:
        return Eval(NEU, fill(sp.reason["neutral"], v), v, t, ago)
    f = failed(cb if c15 > pdh else cbe)
    return Eval(NEU, f"Beyond prior-day range but failed: {', '.join(f)}", v, t, ago)


# ============================================================ 7. Futures OI buildup
def oi_buildup_futures(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    s = m.sym
    if s.fut is None or s.fut_prev_oi is None or s.fut_prev_close is None or s.fut["oi"].isna().all():
        return Eval(NA, "Data missing: stock futures price/OI not provided by the data source")
    f = s.fut[s.fut["ts"] <= c.df5["ts"].iloc[c.i]].reset_index(drop=True)
    if len(f) <= p["recent_bars"]:
        return Eval(NA, "Not enough futures bars today")
    pchg = (f["close"].iloc[-1] / s.fut_prev_close - 1) * 100
    oichg = (f["oi"].iloc[-1] / s.fut_prev_oi - 1) * 100
    rp = f["close"].iloc[-1] - f["close"].iloc[-1 - p["recent_bars"]]
    ro = f["oi"].iloc[-1] - f["oi"].iloc[-1 - p["recent_bars"]]
    v = {"pchg": round(pchg, 2), "oichg": round(oichg, 2), "recent_price_chg": r2(rp), "recent_oi_chg": int(ro)}
    if pchg >= p["price_chg_min_pct"] and oichg >= p["oi_chg_min_pct"] and rp > 0 and ro >= 0:
        return Eval(BULL, fill(sp.reason["bullish"], v), v)
    if pchg <= -p["price_chg_min_pct"] and oichg >= p["oi_chg_min_pct"] and rp < 0 and ro >= 0:
        return Eval(BEAR, fill(sp.reason["bearish"], v), v)
    if pchg > 0 and oichg < 0:
        v["label"] = "Short covering"
    elif pchg < 0 and oichg < 0:
        v["label"] = "Long unwinding"
    elif oichg > 0:
        v["label"] = "Buildup below thresholds or last 30m disagrees"
    else:
        v["label"] = "No clear buildup"
    return Eval(NEU, fill(sp.reason["neutral"], v), v)


# ============================================================ 8. Option chain walls + PCR
def option_chain_walls_pcr(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    s = m.sym
    if not s.chains:
        return Eval(NA, "Data missing: option chain not provided by the data source")
    exp = min(s.chains)
    if exp == m.snap.session_date:
        return Eval(NA, "Expiry day: PCR/OI walls unreliable")
    t = s.chains[exp].table.sort_values("strike").reset_index(drop=True)
    spot = float(c.last["close"])
    rng = p["wall_range_pct"] / 100
    near = t[(t["strike"] >= spot * (1 - rng)) & (t["strike"] <= spot * (1 + rng))]
    if near.empty:
        return Eval(NA, "Data missing: no strikes near spot")
    support = float(near.loc[near["put_oi"].idxmax(), "strike"])
    resist = float(near.loc[near["call_oi"].idxmax(), "strike"])
    atm_i = int((t["strike"] - spot).abs().idxmin())
    band = t.iloc[max(0, atm_i - p["atm_strikes"]):atm_i + p["atm_strikes"] + 1]
    dput = float((band["put_oi"] - band["put_oi_base"]).sum())
    dcall = float((band["call_oi"] - band["call_oi_base"]).sum())
    pcr = float(t["put_oi"].sum() / max(t["call_oi"].sum(), 1))
    pcr0 = float(t["put_oi_base"].sum() / max(t["call_oi_base"].sum(), 1))
    atrd = float(c.ind("D", "atr", 14).iloc[-1])
    v = {"spot": r2(spot), "support_wall": support, "resistance_wall": resist, "pcr": round(pcr, 2),
         "pcr_0930": round(pcr0, 2), "dp": int(dput), "dc": int(dcall), "expiry": exp.isoformat()}
    lo, hi = p["pcr_extreme"]
    if pcr > hi or pcr < lo:
        return Eval(NEU, fill(sp.reason["neutral"], v) + " (extreme PCR)", v)
    bull = (spot > support and resist - spot >= p["room_atr"] * atrd and dput >= p["doi_ratio"] * dcall and dput > 0
            and p["bull_pcr"][0] <= pcr <= p["bull_pcr"][1] and pcr > pcr0)
    bear = (spot < resist and spot - support >= p["room_atr"] * atrd and dcall >= p["doi_ratio"] * dput and dcall > 0
            and p["bear_pcr"][0] <= pcr <= p["bear_pcr"][1] and pcr < pcr0)
    if bull and not bear:
        return Eval(BULL, fill(sp.reason["bullish"], v) + f"; put OI adds {v['dp']} vs call {v['dc']}", v)
    if bear and not bull:
        return Eval(BEAR, fill(sp.reason["bearish"], v), v)
    if min(resist - spot, spot - support) < p["neutral_room_atr"] * atrd:
        return Eval(NEU, fill(sp.reason["neutral"], v) + " (little room to wall)", v)
    return Eval(NEU, f"Mixed OI change: put +{v['dp']} vs call +{v['dc']}, PCR {v['pcr']} (09:30 {v['pcr_0930']})", v)


# ============================================================ 9. MTF structure
def _swings(f: pd.DataFrame, k: int, n: int):
    h, l = f["high"].to_numpy()[:k + 1], f["low"].to_numpy()[:k + 1]
    hs, ls = [], []
    for q in range(n, len(h) - n):
        if h[q] == max(h[q - n:q + n + 1]) and h[q] > max(np.delete(h[q - n:q + n + 1], n)):
            hs.append(h[q])
        if l[q] == min(l[q - n:q + n + 1]) and l[q] < min(np.delete(l[q - n:q + n + 1], n)):
            ls.append(l[q])
    return hs, ls


def mtf_structure(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    d = c.daily
    dc = d["close"].iloc[-1]
    de1, de2 = c.ind("D", "ema", p["d_ema_fast"]).iloc[-1], c.ind("D", "ema", p["d_ema_slow"]).iloc[-1]
    dstate = BULL if dc > de1 > de2 else (BEAR if dc < de1 < de2 else NEU)
    k60 = c.k60()
    if k60 < p["fractal_n"] * 2 + 2:
        return Eval(NA, "Data missing: not enough 60m bars")
    hs, ls = _swings(c.df60, k60, p["fractal_n"])
    c60, he = c.df60["close"].iloc[k60], c.ind("60", "ema", p["h_ema"]).iloc[k60]
    hstate = NEU
    if len(hs) >= 2 and len(ls) >= 2:
        if c60 > he and hs[-1] > hs[-2] and ls[-1] > ls[-2]:
            hstate = BULL
        elif c60 < he and hs[-1] < hs[-2] and ls[-1] < ls[-2]:
            hstate = BEAR
    k = c.k15()
    c15 = c.df15["close"].iloc[k]
    m1, m2 = c.ind("15", "ema", p["m_ema_fast"]).iloc[k], c.ind("15", "ema", p["m_ema_slow"]).iloc[k]
    mstate = BULL if (c15 > m1 and c15 > m2) else (BEAR if (c15 < m1 and c15 < m2) else NEU)
    short = {BULL: "up", BEAR: "down", NEU: "mixed"}
    v = {"d": short[dstate], "h": short[hstate], "m": short[mstate]}
    if dstate == hstate == mstate == BULL:
        return Eval(BULL, fill(sp.reason["bullish"], v), v)
    if dstate == hstate == mstate == BEAR:
        return Eval(BEAR, fill(sp.reason["bearish"], v), v)
    return Eval(NEU, fill(sp.reason["neutral"], v), v)


# ============================================================ 10. Relative strength
def rel_strength(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    last = c.last
    chg = (last["close"] / c.daily["close"].iloc[-1] - 1) * 100
    pn = m.nifty.pos_at(last["ct"])
    if pn is None or not len(m.nifty.daily):
        return Eval(NA, "Data missing: Nifty future series")
    nr = m.nifty.df5.iloc[pn]
    nchg = (nr["close"] / m.nifty.daily["close"].iloc[-1] - 1) * 100
    n_above = bool(nr["close"] > nr["vwap"])
    rs = chg - nchg
    v = {"sym": m.sym.symbol, "chg": round(chg, 2), "nchg": round(nchg, 2), "rs": round(rs, 2),
         "sector": m.sym.sector_index or "n/a", "schg": "n/a"}
    sec_ok_bull = sec_ok_bear = True
    flag = ""
    if m.sector is not None and len(m.sector.daily):
        ps = m.sector.pos_at(last["ct"])
        sr = m.sector.df5.iloc[ps]
        schg = (sr["close"] / m.sector.daily["close"].iloc[-1] - 1) * 100
        v["schg"] = round(schg, 2)
        sec_ok_bull = schg > 0 and sr["close"] > m.sector.day_open
        sec_ok_bear = schg < 0
    else:
        flag = " (sector index missing: condition dropped)"
    if (chg > p["decouple_pct"] and nchg < -p["decouple_pct"]) or (chg < -p["decouple_pct"] and nchg > p["decouple_pct"]):
        return Eval(NEU, fill(sp.reason["neutral"], v) + " (decoupled from Nifty)" + flag, v)
    if rs >= p["rs_min_pct"] and last["close"] > last["vwap"] and n_above and sec_ok_bull:
        return Eval(BULL, fill(sp.reason["bullish"], v) + flag, v)
    if rs <= -p["rs_min_pct"] and last["close"] < last["vwap"] and not n_above and sec_ok_bear:
        return Eval(BEAR, fill(sp.reason["bearish"], v) + flag, v)
    return Eval(NEU, fill(sp.reason["neutral"], v) + f" (RS {v['rs']}%)" + flag, v)


# ============================================================ 11. FVG pullback
def fvg_pullback(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    df = c.df5
    e1, e2 = c.ind("15", "ema", p["ema_fast"]), c.ind("15", "ema", p["ema_slow"])

    def zones(j):
        """Most recent valid, unfilled bull and bear zones as of bar j (formation bar f <= j)."""
        out = {BULL: None, BEAR: None}
        for f in range(j, max(c.t0 + 2, j - p["lookback"] + 1) - 1, -1):
            a, mid, b = df.iloc[f - 2], df.iloc[f - 1], df.iloc[f]
            gap_ok = lambda g: g >= p["min_gap_atr"] * b["atr14"]   # noqa: E731
            disp = mid["body"] >= p["body_min"] and mid["rvol"] >= p["rvol_min"]
            if out[BULL] is None and b["low"] > a["high"] and gap_ok(b["low"] - a["high"]) and disp and mid["close"] > mid["open"]:
                bottom, top = a["high"], b["low"]
                if not (df["close"].iloc[f + 1:j + 1] < bottom).any():
                    out[BULL] = (f, bottom, top)
            if out[BEAR] is None and b["high"] < a["low"] and gap_ok(a["low"] - b["high"]) and disp and mid["close"] < mid["open"]:
                bottom, top = b["high"], a["low"]
                if not (df["close"].iloc[f + 1:j + 1] > top).any():
                    out[BEAR] = (f, bottom, top)
        return out

    def state_at(j):
        k = c.k15(j)
        c15 = c.df15["close"].iloc[k]
        z = zones(j)
        r = df.iloc[j]
        if z[BULL] and c15 > e1.iloc[k] > e2.iloc[k] and r["close"] > r["vwap"]:
            return BULL, z[BULL]
        if z[BEAR] and c15 < e1.iloc[k] < e2.iloc[k] and r["close"] < r["vwap"]:
            return BEAR, z[BEAR]
        return NEU, z[BULL] or z[BEAR]

    def trig(j):
        st, z = state_at(j)
        if st == NEU or z is None or j <= z[0]:
            return None
        f, bottom, top = z
        ce = (bottom + top) / 2
        r = df.iloc[j]
        if st == BULL and r["low"] <= top and r["close"] >= ce and r["close"] > r["open"]:
            return BULL
        if st == BEAR and r["high"] >= bottom and r["close"] <= ce and r["close"] < r["open"]:
            return BEAR
        return None

    st, z = state_at(c.i)
    v = {}
    if z:
        v = {"bottom": r2(z[1]), "top": r2(z[2]), "ce": r2((z[1] + z[2]) / 2), "formed_bars_ago": c.i - z[0]}
    t, ago = scan_trigger(c, m.lookback, trig)
    if st == BULL:
        return Eval(st, fill(sp.reason["bullish"], v), v, t, ago)
    if st == BEAR:
        return Eval(st, fill(sp.reason["bearish"], v), v, t, ago)
    if z:
        return Eval(NEU, f"Unfilled FVG {v['bottom']}-{v['top']} but 15m trend/VWAP disagree", v, t, ago)
    return Eval(NEU, fill(sp.reason["neutral"], v), v, t, ago)


# ============================================================ 12. Squeeze / NR7
def squeeze_expansion(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    d = c.daily
    rngs = (d["high"] - d["low"]).to_numpy()
    nr7 = len(rngs) >= p["nr"] and rngs[-1] == rngs[-p["nr"]:].min()
    inside = len(d) >= 2 and d["high"].iloc[-1] < d["high"].iloc[-2] and d["low"].iloc[-1] > d["low"].iloc[-2]
    f15 = c.df15
    mid = c.ind("15", "bb_mid", p["bb_period"], p["bb_std"])
    up = c.ind("15", "bb_up", p["bb_period"], p["bb_std"])
    lo = c.ind("15", "bb_lo", p["bb_period"], p["bb_std"])
    vs = c.ind("15", "vol_sma", p["vol_sma"])
    bw = (up - lo) / mid
    k = c.k15()

    def bb_squeeze(kk):
        hist = bw.iloc[max(0, kk - p["bw_lookback"] + 1):kk + 1].dropna()
        if len(hist) < 20:
            return False
        return bw.iloc[max(0, kk - 4):kk + 1].min() <= np.percentile(hist, p["bw_pct"])

    setups = [n for n, ok in (("NR7", nr7), ("inside day", inside), ("BB squeeze", bb_squeeze(k))) if ok]
    setup = "+".join(setups) if setups else None

    def brk(kk):
        cl = f15["close"].iloc[kk]
        vol_ok = f15["volume"].iloc[kk] >= p["vol_mult"] * vs.iloc[kk]
        if cl > up.iloc[kk] and vol_ok:
            return BULL
        if cl < lo.iloc[kk] and vol_ok:
            return BEAR
        return None

    def vwap_side(kk, dirn):
        j = c.pos_at(f15["ct"].iloc[kk])
        r = c.df5.iloc[j]
        return r["close"] > r["vwap"] if dirn == BULL else r["close"] < r["vwap"]

    today15 = [kk for kk in range(k + 1) if f15["date"].iloc[kk] == c.session_date]
    state, bk = NEU, None
    if setup:
        for kk in today15:
            b = brk(kk)
            if b and vwap_side(kk, b):
                state, bk = b, kk
            elif state != NEU:
                cl = f15["close"].iloc[kk]
                if (state == BULL and cl < mid.iloc[kk]) or (state == BEAR and cl > mid.iloc[kk]):
                    state, bk = NEU, None

    def trig(j):
        kk = c.k15(j)
        if not setup or kk < 0 or f15["ct"].iloc[kk] != c.df5["ct"].iloc[j] or f15["date"].iloc[kk] != c.session_date:
            return None
        b = brk(kk)
        return b if b and vwap_side(kk, b) else None

    t, ago = scan_trigger(c, m.lookback, trig)
    kb = bk if bk is not None else k          # report the break bar's values when a break is active
    v = {"setup": setup or "none", "close": r2(f15["close"].iloc[kb]), "ub": r2(up.iloc[kb]), "lb": r2(lo.iloc[kb]),
         "break_at": f15["ct"].iloc[kb].strftime("%H:%M") if bk is not None else None,
         "rvol": r2(f15["volume"].iloc[bk if bk is not None else k] / vs.iloc[bk if bk is not None else k])}
    if state == BULL:
        return Eval(BULL, fill(sp.reason["bullish"], v), v, t, ago)
    if state == BEAR:
        return Eval(BEAR, fill(sp.reason["bearish"], v), v, t, ago)
    if setup:
        v["volatile"] = True
        return Eval(NEU, fill(sp.reason["neutral"], v), v, t, ago)
    return Eval(NEU, "No squeeze setup (no NR7, inside day or BB squeeze)", v, t, ago)


# ============================================================ 13. Gap + first candle
def gap_first_candle(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    df = c.df5
    if c.bars_today() < 3:
        return Eval(NA, "First 15m candle not complete")
    pdc = float(c.daily["close"].iloc[-1])
    o = c.day_open
    gap = (o / pdc - 1) * 100
    f = df.iloc[c.t0:c.t0 + 3]
    fo, fc, fh, fl, fv = f["open"].iloc[0], f["close"].iloc[-1], f["high"].max(), f["low"].min(), f["volume"].sum()
    pos = (fc - fl) / (fh - fl) if fh > fl else 0.5
    prior = df[(df["date"] < c.session_date) & (df["slot"] < 3)].groupby("date")["volume"].sum().tail(p["vol_lookback"])
    avgv = float(prior.mean()) if len(prior) else float("nan")
    rv = fv / avgv if avgv and not math.isnan(avgv) else float("nan")
    last = c.last
    v = {"gap": round(gap, 2), "rvol": r2(rv), "first15_close_pos": round(pos, 2)}
    gap_mid = (o + pdc) / 2
    if abs(gap) <= p["small_gap_pct"]:
        return Eval(NEU, fill(sp.reason["neutral"], v) + " (small gap, fills most often)", v)
    if gap >= p["gap_min_pct"] and fc > fo and pos >= 1 - p["close_zone"] and fl > pdc and rv >= p["vol_mult"] and last["close"] > last["vwap"]:
        return Eval(BULL, fill(sp.reason["bullish"], v), v)
    if gap <= -p["gap_min_pct"] and fc < fo and pos <= p["close_zone"] and fh < pdc and rv >= p["vol_mult"] and last["close"] < last["vwap"]:
        return Eval(BEAR, fill(sp.reason["bearish"], v), v)
    if (gap > 0 and fc < gap_mid) or (gap < 0 and fc > gap_mid):
        return Eval(NEU, fill(sp.reason["neutral"], v) + " (failed gap)", v)
    return Eval(NEU, fill(sp.reason["neutral"], v) + " (first candle/volume/VWAP not confirming)", v)


# ============================================================ 14. Momentum
def momentum_rsi_macd(sp, c: InstrumentCtx, m: MarketCtx) -> Eval:
    p = sp.params
    if (e := na_window(sp, c)):
        return e
    k = c.k15()
    rs = c.ind("15", "rsi", p["rsi_period"])
    h = c.ind("15", "macd_hist", *p["macd"])
    mc, sg = c.ind("15", "macd", *p["macd"]), c.ind("15", "macd_sig", *p["macd"])
    e = c.ind("15", "ema", p["ema"])
    cl = c.df15["close"].iloc[k]
    rv, rv0 = rs.iloc[k], rs.iloc[k - p["rsi_lookback"]]
    v = {"rsi": round(float(rv), 1), "hist": round(float(h.iloc[k]), 3)}
    if p["bull_rsi"][0] <= rv <= p["bull_rsi"][1] and rv > rv0 and mc.iloc[k] > sg.iloc[k] and h.iloc[k] > 0 and h.iloc[k] > h.iloc[k - 1] and cl > e.iloc[k]:
        return Eval(BULL, fill(sp.reason["bullish"], v), v)
    if p["bear_rsi"][0] <= rv <= p["bear_rsi"][1] and rv < rv0 and mc.iloc[k] < sg.iloc[k] and h.iloc[k] < 0 and h.iloc[k] < h.iloc[k - 1] and cl < e.iloc[k]:
        return Eval(BEAR, fill(sp.reason["bearish"], v), v)
    return Eval(NEU, fill(sp.reason["neutral"], v), v)


REGISTRY: Dict[str, Callable[..., Eval]] = {f.__name__: f for f in [
    orb30_filtered, vwap_pullback, supertrend_mtf, ema_cross_filtered, cpr_pivot, pdh_pdl_breakout,
    oi_buildup_futures, option_chain_walls_pcr, mtf_structure, rel_strength, fvg_pullback,
    squeeze_expansion, gap_first_candle, momentum_rsi_macd]}
