"""Replay every closed 5m bar and record engine output + graded trades."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Dict, List, Optional

from ..engine.aggregate import PaperLedger
from ..engine.color_rule import resolve_rules
from ..engine.runner import evaluate_snapshot
from ..engine.spec import Spec
from ..market_calendar import IST, session_bar_starts
from ..models import StockDetail
from .config import BacktestConfig
from .grade import TradeGrade, dedupe_runs, grade_trade, session_cutoff
from .snapshot import CHAIN_NA_REASON, build_snapshot
from .store import BarStore


def _bar_closes(session_date, cfg: BacktestConfig) -> list[datetime]:
    """as_of times (bar close) in [bar_from, bar_to]."""
    out = []
    for start in session_bar_starts(session_date):
        close = start + timedelta(minutes=5)
        t = close.timetz().replace(tzinfo=None) if close.tzinfo else close.time()
        # compare as naive clock times
        ct = close.time()
        if cfg.bar_from <= ct <= cfg.bar_to:
            out.append(close)
    return out


def _force_chain_na(detail: StockDetail) -> None:
    for s in detail.strategies:
        if s.id == "option_chain_walls_pcr":
            s.state = "NA"
            s.reason = CHAIN_NA_REASON
            s.trigger = None
            s.trigger_bars_ago = None


@dataclass
class BarRecord:
    """One symbol at one bar: fire-rate + entry/strategy state."""
    session_date: str
    as_of: str
    symbol: str
    color: str
    entry_possible: bool
    entry_side: Optional[str]
    bias_bullish: int
    bias_bearish: int
    bias_neutral: int
    bias_na: int
    fired_triggers: List[str]
    states: Dict[str, str]          # strategy id -> state
    triggers: Dict[str, Optional[str]]
    reasons: Dict[str, str]


@dataclass
class ReplayResult:
    bars: List[BarRecord] = field(default_factory=list)
    entry_trades: List[TradeGrade] = field(default_factory=list)
    strategy_trades: List[TradeGrade] = field(default_factory=list)
    sessions: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def replay(store: BarStore, spec: Spec, cfg: BacktestConfig, settings=None) -> ReplayResult:
    color_rule, entry_rule = resolve_rules(settings)
    symbols = list(cfg.symbols) if cfg.symbols else [c["symbol"] for c in store.constituents]
    sessions = store.sessions_in(cfg.start_date, cfg.end_date)
    result = ReplayResult(sessions=[d.isoformat() for d in sessions])
    # ledger stays empty, matching the live app (it is never incremented from the journal).
    ledger = PaperLedger()

    for d in sessions:
        closes = _bar_closes(d, cfg)
        # per-symbol flags across the day for de-dupe
        ep_flags: Dict[str, List[bool]] = {s: [] for s in symbols}
        ep_meta: Dict[str, List[Optional[StockDetail]]] = {s: [] for s in symbols}
        strat_run: Dict[tuple, List[bool]] = {}  # (sym, sid, direction) later
        # collect first, grade after the day's bars are known (path needs the full session)
        day_records: List[BarRecord] = []

        for as_of in closes:
            try:
                snap = build_snapshot(store, d, as_of, symbols)
                ev = evaluate_snapshot(snap, spec, ledger, color_rule, entry_rule)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"{d} {as_of.strftime('%H:%M')}: {type(exc).__name__}: {exc}")
                for s in symbols:
                    ep_flags[s].append(False)
                    ep_meta[s].append(None)
                continue
            for s in symbols:
                det = ev.get(s)
                if det is None:
                    ep_flags[s].append(False)
                    ep_meta[s].append(None)
                    continue
                _force_chain_na(det)
                ep_flags[s].append(bool(det.entry_possible))
                ep_meta[s].append(det)
                rec = BarRecord(
                    session_date=d.isoformat(),
                    as_of=as_of.isoformat(),
                    symbol=s,
                    color=det.color,
                    entry_possible=bool(det.entry_possible),
                    entry_side=det.entry_side,
                    bias_bullish=det.bias.bullish,
                    bias_bearish=det.bias.bearish,
                    bias_neutral=det.bias.neutral,
                    bias_na=det.bias.na,
                    fired_triggers=list(det.entry.fired_triggers if det.entry else []),
                    states={st.id: st.state for st in det.strategies},
                    triggers={st.id: st.trigger for st in det.strategies},
                    reasons={st.id: st.reason for st in det.strategies},
                )
                day_records.append(rec)
                result.bars.append(rec)

        # Grade Entry Possible (de-duplicated runs) and strategy fires for this session.
        until = session_cutoff(d, cfg.exit_time)
        for s in symbols:
            bars = store.equity_5m.get(s)
            if bars is None or bars.empty:
                continue
            starts = dedupe_runs(ep_flags[s], cfg.cooldown_bars)
            for i in starts:
                det = ep_meta[s][i]
                if det is None or not det.entry_possible or not det.entry_side:
                    continue
                closes = _bar_closes(d, cfg)
                as_of = closes[i] if i < len(closes) else det.as_of
                # signals at or after the 15:15 cutoff have no forward path — still recorded, graded scratch
                agreeing = list(det.entry.fired_triggers) if det.entry else []
                g = grade_trade(
                    symbol=s, kind="entry_possible", direction=det.entry_side,
                    session_date=d, as_of=as_of, bars=bars, cfg=cfg,
                    strategies_agreeing=agreeing, color=det.color,
                    bias={"bullish": det.bias.bullish, "bearish": det.bias.bearish,
                          "neutral": det.bias.neutral, "na": det.bias.na},
                    notes="" if as_of < until else "signal at or after 15:15 cutoff",
                )
                result.entry_trades.append(g)

            # Strategy fires: Entry/Both with trigger on this bar (trigger_bars_ago == 0);
            # Bias-only: first bar of a consecutive Bullish or Bearish run (de-duped).
            # Walk records for this symbol today.
            recs = [r for r in day_records if r.symbol == s]
            # map strategy -> list of (direction or None)
            if not recs:
                continue
            ids = list(recs[0].states.keys())
            for sid in ids:
                # trigger events
                trig_flags_bull = [r.triggers.get(sid) == "Bullish" and r.states.get(sid) != "NA" for r in recs]
                trig_flags_bear = [r.triggers.get(sid) == "Bearish" and r.states.get(sid) != "NA" for r in recs]
                # Only treat as a "fresh" trigger when this is the start of a run *or* we have
                # trigger set. Consecutive bars can keep trigger_bars_ago incrementing; we
                # also accept state-run starts for bias-only (no trigger ever).
                has_any_trig = any(r.triggers.get(sid) for r in recs)
                if has_any_trig:
                    fire_idx = []
                    for i, r in enumerate(recs):
                        if r.triggers.get(sid) in ("Bullish", "Bearish"):
                            # first bar of this trigger direction run
                            prev = recs[i - 1].triggers.get(sid) if i else None
                            if prev != r.triggers.get(sid):
                                fire_idx.append((i, r.triggers.get(sid)))
                else:
                    fire_idx = []
                    for direction, flags in (("Bullish", [r.states.get(sid) == "Bullish" for r in recs]),
                                             ("Bearish", [r.states.get(sid) == "Bearish" for r in recs])):
                        for i in dedupe_runs(flags, cfg.cooldown_bars):
                            fire_idx.append((i, direction))
                closes = _bar_closes(d, cfg)
                for i, direction in fire_idx:
                    if i >= len(closes):
                        continue
                    as_of = closes[i]
                    g = grade_trade(
                        symbol=s, kind=f"strategy:{sid}", direction=direction,
                        session_date=d, as_of=as_of, bars=bars, cfg=cfg,
                        strategies_agreeing=[sid], color=recs[i].color,
                        notes="individual strategy fire",
                    )
                    result.strategy_trades.append(g)
    return result
