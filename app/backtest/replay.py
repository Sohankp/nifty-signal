"""Replay every closed 5m bar and record engine output + graded trades.

The liquid-contract check is skipped (``require_liquid_contract=False``). Every
other Entry Possible gate is the live gate. Option-chain history is not synthesized.
"""
from __future__ import annotations

import logging
import sys
import time as time_mod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional

log = logging.getLogger(__name__)
# Log a bar line this often so a long replay shows movement without one line per bar.
PROGRESS_EVERY_BARS = 20

from ..engine.aggregate import PaperLedger
from ..engine.color_rule import resolve_rules
from ..engine.runner import evaluate_snapshot
from ..engine.spec import Spec
from ..market_calendar import session_bar_starts
from ..models import StockDetail
from .config import BacktestConfig
from .gates import classify_checks
from .grade import TradeGrade, dedupe_runs, grade_trade, session_cutoff
from .snapshot import CHAIN_NA_REASON, build_snapshot
from .store import BarStore

CONTRACT_SKIPPED = "skipped"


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


def _grade_notes(as_of: datetime, until: datetime, tail: str) -> str:
    parts = []
    if as_of >= until:
        parts.append("signal at or after 15:15 cutoff")
    if tail:
        parts.append(tail)
    return "; ".join(parts)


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
    # Entry-bias diagnostics. entry_side stays None unless Entry Possible is true;
    # bias_side is the CALL/PUT the bias rule produced even when a later gate blocks.
    entry_bias_passed: bool = False
    bias_side: str = ""
    first_failed_gate: str = ""
    first_failed_detail: str = ""
    gates: Dict[str, bool] = field(default_factory=dict)
    except_triggers: bool = False


@dataclass
class ReplayResult:
    bars: List[BarRecord] = field(default_factory=list)
    entry_trades: List[TradeGrade] = field(default_factory=list)
    strategy_trades: List[TradeGrade] = field(default_factory=list)
    # Bars that cleared every entry gate except the trigger-count gate.
    trigger_relaxed_trades: List[TradeGrade] = field(default_factory=list)
    sessions: List[str] = field(default_factory=list)
    excluded: List[tuple] = field(default_factory=list)   # (iso date, reason)
    errors: List[str] = field(default_factory=list)
    data_gaps: list = field(default_factory=list)
    coverage: list = field(default_factory=list)
    contract_check_skipped: bool = True


def _progress(msg: str) -> None:
    log.info("%s", msg)
    for handler in logging.getLogger().handlers:
        handler.flush()
    for handler in log.handlers:
        handler.flush()
    sys.stderr.flush()


def replay(store: BarStore, spec: Spec, cfg: BacktestConfig, settings=None) -> ReplayResult:
    color_rule, entry_rule = resolve_rules(settings)
    symbols = list(cfg.symbols) if cfg.symbols else [c["symbol"] for c in store.constituents]
    found = store.sessions_in(cfg.start_date, cfg.end_date)
    kept, excluded = store.partition_sessions(found, cfg.min_session_bars)
    result = ReplayResult(
        sessions=[d.isoformat() for d in kept],
        excluded=[(d.isoformat(), why) for d, why in excluded],
        data_gaps=store.series_gaps(symbols, include_futures=True, replay_start=cfg.start_date,
                                    replay_end=cfg.end_date, include_failed=True),
        coverage=store.coverage_rows(symbols, cfg.start_date, cfg.end_date, include_futures=True),
        contract_check_skipped=True,
    )
    sessions = kept
    # ledger stays empty, matching the live app (it is never incremented from the journal).
    ledger = PaperLedger()
    n_sess = len(sessions)
    bar_counts = [_bar_closes(d, cfg) for d in sessions]
    total_bars = sum(len(c) for c in bar_counts) or 1
    done_bars = 0
    t0 = time_mod.perf_counter()

    for si, d in enumerate(sessions, start=1):
        closes = bar_counts[si - 1]
        elapsed = time_mod.perf_counter() - t0
        eta = (elapsed / max(si - 1, 1)) * (n_sess - (si - 1)) if si > 1 else 0.0
        _progress(f"replay session {d.isoformat()} ({si}/{n_sess}) elapsed={elapsed:.1f}s eta={eta:.1f}s")
        # per-symbol flags across the day for de-dupe (aligned with ``closes``)
        ep_flags: Dict[str, List[bool]] = {s: [] for s in symbols}
        ep_meta: Dict[str, List[Optional[StockDetail]]] = {s: [] for s in symbols}
        xt_flags: Dict[str, List[bool]] = {s: [] for s in symbols}
        # collect first, grade after the day's bars are known (path needs the full session)
        day_records: List[BarRecord] = []

        n_closes = len(closes)
        for bi, as_of in enumerate(closes, start=1):
            done_bars += 1
            if bi == 1 or bi % PROGRESS_EVERY_BARS == 0 or bi == n_closes:
                elapsed = time_mod.perf_counter() - t0
                eta = elapsed / done_bars * (total_bars - done_bars)
                _progress(
                    f"replay {d.isoformat()} bar {bi}/{n_closes} {as_of.strftime('%H:%M')} "
                    f"elapsed={elapsed:.1f}s eta={eta:.1f}s"
                )
            try:
                snap = build_snapshot(store, d, as_of, symbols)
                # Live default is require_liquid_contract=True. Replay skips only that gate.
                ev = evaluate_snapshot(snap, spec, ledger, color_rule, entry_rule,
                                       require_liquid_contract=False)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"{d} {as_of.strftime('%H:%M')}: {type(exc).__name__}: {exc}")
                for s in symbols:
                    ep_flags[s].append(False)
                    ep_meta[s].append(None)
                    xt_flags[s].append(False)
                continue
            for s in symbols:
                det = ev.get(s)
                if det is None:
                    ep_flags[s].append(False)
                    ep_meta[s].append(None)
                    xt_flags[s].append(False)
                    continue
                _force_chain_na(det)
                flags, first, first_detail, except_triggers = ({}, "", "", False)
                if det.entry is not None:
                    flags, first, first_detail, except_triggers = classify_checks(det.entry.checks)
                except_triggers = bool(except_triggers and not det.entry_possible)
                ep_flags[s].append(bool(det.entry_possible))
                ep_meta[s].append(det)
                xt_flags[s].append(except_triggers)
                bias_side = ""
                if det.entry is not None and det.entry.side:
                    bias_side = det.entry.side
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
                    entry_bias_passed=bool(flags.get("bias")),
                    bias_side=bias_side,
                    first_failed_gate="" if det.entry_possible else first,
                    first_failed_detail="" if det.entry_possible else first_detail,
                    gates=flags,
                    except_triggers=except_triggers,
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
                as_of = closes[i] if i < len(closes) else det.as_of
                # signals at or after the 15:15 cutoff have no forward path — still recorded, graded scratch
                agreeing = list(det.entry.fired_triggers) if det.entry else []
                g = grade_trade(
                    symbol=s, kind="entry_possible", direction=det.entry_side,
                    session_date=d, as_of=as_of, bars=bars, cfg=cfg,
                    strategies_agreeing=agreeing, color=det.color,
                    bias={"bullish": det.bias.bullish, "bearish": det.bias.bearish,
                          "neutral": det.bias.neutral, "na": det.bias.na},
                    notes=_grade_notes(as_of, until, "contract check skipped"),
                    contract_check=CONTRACT_SKIPPED,
                )
                result.entry_trades.append(g)

            xt_starts = dedupe_runs(xt_flags[s], cfg.cooldown_bars)
            for i in xt_starts:
                det = ep_meta[s][i]
                if det is None or det.entry is None or not det.entry.side:
                    continue
                as_of = closes[i] if i < len(closes) else det.as_of
                g = grade_trade(
                    symbol=s, kind="entry_except_triggers", direction=det.entry.side,
                    session_date=d, as_of=as_of, bars=bars, cfg=cfg,
                    strategies_agreeing=list(det.entry.fired_triggers) if det.entry else [],
                    color=det.color,
                    bias={"bullish": det.bias.bullish, "bearish": det.bias.bearish,
                          "neutral": det.bias.neutral, "na": det.bias.na},
                    notes=_grade_notes(as_of, until, "trigger gate ignored; contract check skipped"),
                    contract_check=CONTRACT_SKIPPED,
                )
                result.trigger_relaxed_trades.append(g)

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
