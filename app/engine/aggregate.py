"""Bias colour and the Entry Possible gate, implementing the spec's pseudo-code.

Clarification vs the pseudo-code: ENTRY_WINDOWS excludes 11:30-13:30, yet the spec also says midday
entries are allowed when rvol5 >= 2.0. Implemented as: allowed if inside an entry window, OR inside the
midday block with rvol5 >= midday_requires. Everything before 09:45 and after 14:30 is blocked.
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Dict, List, Optional

import pandas as pd

from ..market_calendar import monthly_expiries, next_weekday, parse_hhmm, prev_weekday
from ..models import BiasSummary, ContractPick, EntryDecision, GateCheck, StrategySignal
from .color_rule import STRICT_RULE, ColorRule, apply_color
from .context import InstrumentCtx
from .spec import Spec


def bias_summary(signals: List[StrategySignal], rule: ColorRule = STRICT_RULE) -> BiasSummary:
    """Colour a stock with `rule` (dashboard colour). NA is always excluded from the counts.
    The JSON spec still documents the original 70%/all_active numbers; live thresholds come from
    the ColorRule passed in (resolved from COLOR_* settings)."""
    states = [s.state for s in signals]
    bull, bear = states.count("Bullish"), states.count("Bearish")
    neu, n_na = states.count("Neutral"), states.count("NA")
    active = bull + bear + neu
    fired = bull + bear
    color = apply_color(bull, bear, neu, rule)
    return BiasSummary(color=color, bullish=bull, bearish=bear, neutral=neu, na=n_na, active=active,
                       fired=fired, label=f"{bull}/{active} bull, {bear} bear")


class PaperLedger:
    """Counts paper entries / losses for the daily-limit gates. The engine never places orders; record
    entries via record_entry()/record_loss() if you build paper-trade tracking on top."""

    def __init__(self):
        self.day: Optional[date] = None
        self.entries: Dict[str, int] = {}
        self.losses_in_row = 0

    def roll(self, d: date):
        if self.day != d:
            self.day, self.entries, self.losses_in_row = d, {}, 0

    def total(self) -> int:
        return sum(self.entries.values())


def _results_block(sym: str, results: Dict[str, date], d: date) -> Optional[str]:
    rd = results.get(sym)
    if rd is None:
        return None
    if rd in (d, next_weekday(d), prev_weekday(d)):
        return f"results on {rd.isoformat()}"
    return None


def pick_contract(sym_data, spot: float, side: str, structure: str, d: date, ep: dict, atr_d: float,
                  walls: Optional[dict]) -> tuple[Optional[ContractPick], str]:
    if not sym_data.chains:
        return None, "option chain missing"
    exps = sorted(sym_data.chains)
    cands = [e for e in exps if (e - d).days >= ep["min_dte"]] or []
    if not cands:
        return None, f"no expiry with DTE >= {ep['min_dte']}"
    opt = ep["option"]
    reasons = []
    for exp in cands:
        t = sym_data.chains[exp].table.sort_values("strike").reset_index(drop=True)
        atm_i = int((t["strike"] - spot).abs().idxmin())
        itm_i = atm_i - 1 if side == "CALL" else atm_i + 1
        for idx in (atm_i, itm_i):
            if idx < 0 or idx >= len(t):
                continue
            row = t.iloc[idx]
            pre = "call" if side == "CALL" else "put"
            bid, ask, ltp = float(row[f"{pre}_bid"]), float(row[f"{pre}_ask"]), float(row[f"{pre}_ltp"])
            mid = (bid + ask) / 2 if ask > 0 else ltp
            spr = (ask - bid) / mid * 100 if mid > 0 else float("inf")
            oi, vol = int(row[f"{pre}_oi"]), int(row[f"{pre}_volume"])
            if spr <= opt["max_spread_pct_of_mid"] and oi >= opt["min_oi_contracts"] and vol >= opt["min_volume_today"]:
                sell = None
                if structure == "SPREAD":
                    target = (walls or {}).get("resistance_wall" if side == "CALL" else "support_wall")
                    if target is None or (side == "CALL" and target <= row["strike"]) or (side == "PUT" and target >= row["strike"]):
                        target = spot + 1.25 * atr_d if side == "CALL" else spot - 1.25 * atr_d
                    sell = float(t.iloc[int((t["strike"] - target).abs().idxmin())]["strike"])
                return ContractPick(side=side, structure=structure, expiry=exp, dte=(exp - d).days,
                                    buy_strike=float(row["strike"]), sell_strike=sell, premium=round(mid, 2),
                                    spread_pct=round(spr, 2), oi=oi, volume=vol), "ok"
            reasons.append(f"{exp} {row['strike']:.0f}: spread {spr:.1f}% oi {oi} vol {vol}")
    return None, "illiquid: " + "; ".join(reasons[:2])


def entry_decision(sym: str, signals: List[StrategySignal], bias: BiasSummary, c: InstrumentCtx, snap,
                   spec: Spec, nifty_state: str, ledger: PaperLedger, walls: Optional[dict],
                   entry_rule: ColorRule = STRICT_RULE, *,
                   require_liquid_contract: bool = True) -> EntryDecision:
    ep = spec.entry
    checks: List[GateCheck] = []

    def chk(name, ok, detail):
        checks.append(GateCheck(name=name, passed=bool(ok), detail=detail))

    d = snap.session_date
    # Decisive bias is independent of the dashboard colour unless entry_rule.follows_color.
    if entry_rule.follows_color:
        entry_color = bias.color
        bias_detail = f"colour {bias.color} ({bias.label}); follows dashboard rule"
    else:
        entry_color = apply_color(bias.bullish, bias.bearish, bias.neutral, entry_rule)
        bias_detail = (
            f"dashboard {bias.color} ({bias.label}); "
            f"entry bias {entry_color} ({entry_rule.label})"
        )
    side = "CALL" if entry_color == "GREEN" else ("PUT" if entry_color == "RED" else None)
    direction = "Bullish" if side == "CALL" else "Bearish"
    chk("decisive bias", side is not None, bias_detail)
    chk("not in F&O ban", sym not in snap.ban_list, "in ban list" if sym in snap.ban_list else "ok")
    rb = _results_block(sym, snap.results_calendar, d)
    chk("no results today/tomorrow/after", rb is None, rb or "ok")
    ledger.roll(d)
    chk("daily limits", ledger.total() < ep["max_entries_per_day"] and ledger.entries.get(sym, 0) < ep["max_entries_per_symbol_per_day"],
        f"{ledger.total()} entries today, {ledger.entries.get(sym, 0)} on {sym}")
    chk("loss limit", ledger.losses_in_row < ep["stop_after_losses"], f"{ledger.losses_in_row} consecutive losses")
    t = c.tod()
    last = c.last
    rvol = float(last["rvol"]) if not math.isnan(last["rvol"]) else 0.0
    in_win = any(parse_hhmm(a) <= t <= parse_hhmm(b) for a, b in ep["entry_windows"])
    mb = ep["midday_block"]
    midday_ok = parse_hhmm(mb[0]) <= t <= parse_hhmm(mb[1]) and rvol >= float(ep["midday_requires"].split(">=")[1])
    chk("time window", in_win or midday_ok, f"{t.strftime('%H:%M')} IST; windows {ep['entry_windows']}, midday needs {ep['midday_requires']} (rvol5 {rvol:.2f})")
    opp = "Bearish" if direction == "Bullish" else "Bullish"
    chk("Nifty not against", side is None or nifty_state != opp, f"Nifty {nifty_state}")
    vix_ok, vix_detail = True, "VIX data missing (gate skipped)"
    if snap.vix is not None and len(snap.vix) > 1:
        chg = (snap.vix["close"].iloc[-1] / snap.vix["close"].iloc[0] - 1) * 100
        vix_ok = chg < ep["vix_spike_pct"]
        vix_detail = f"India VIX {snap.vix['close'].iloc[-1]:.2f} ({chg:+.1f}% vs open)"
    chk("no VIX spike", vix_ok, vix_detail)
    fired = [s for s in signals if s.id in spec.entry_triggers and s.trigger == direction
             and s.trigger_bars_ago is not None and s.trigger_bars_ago < ep["trigger_lookback_bars_5m"]]
    chk(f">= {ep['min_triggers_same_direction']} entry triggers", side is not None and len(fired) >= ep["min_triggers_same_direction"],
        f"{len(fired)} fired: {', '.join(s.id for s in fired) or 'none'}")
    tb = ep["trigger_bar"]
    on_bar = any(s.trigger_bars_ago == 0 for s in fired)
    chk("trigger candle strength", rvol >= tb["rvol5_min"] and last["body"] >= tb["body_pct_min"] and on_bar,
        f"last bar rvol5 {rvol:.2f}, body {last['body']:.2f}, trigger on this bar: {on_bar}")
    iv = ep["iv"]
    ivr = snap.symbols[sym].iv_rank
    chk("IV Rank not too rich", ivr is None or ivr <= iv["block_if_iv_rank_above"],
        f"IV Rank {ivr:.0f}" if ivr is not None else "IV Rank missing (gate skipped)")
    structure = "SPREAD" if (ivr is not None and ivr > iv["spread_if_iv_rank_above"]) else "SINGLE_LEG"
    contract = None
    pre_ok = all(cg.passed for cg in checks)
    # Default True is the live app: a liquid contract is required. The backtest passes False
    # because historical option chains are not available. No other gate changes.
    if not require_liquid_contract:
        chk("liquid contract", True,
            "skipped (backtest: no historical option chain; live Entry Possible still requires a liquid contract)")
    elif side is not None and pre_ok:
        atr_d = float(c.ind("D", "atr", 14).iloc[-1])
        contract, why = pick_contract(snap.symbols[sym], float(last["close"]), side, structure, d, ep, atr_d, walls)
        chk("liquid contract", contract is not None, why)
    else:
        chk("liquid contract", False, "not evaluated (earlier gates failed)")
    blocked = [f"{cg.name}: {cg.detail}" for cg in checks if not cg.passed]
    possible = not blocked
    return EntryDecision(possible=possible, side=side if possible else side, structure=structure if side else None,
                         fired_triggers=[s.id for s in fired], blocked_by=blocked, checks=checks,
                         contract=contract if possible else None)
