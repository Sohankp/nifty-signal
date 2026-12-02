"""Write per-trade CSVs and a plain-text summary. Never invent numbers."""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from ..market_calendar import BARS_PER_SESSION, IST
from .config import BacktestConfig
from .gates import FUNNEL_LABELS, FUNNEL_ORDER, funnel_counts
from .grade import TradeGrade, win_rate
from .replay import BarRecord, ReplayResult


def _pct(n: int, d: int) -> Optional[float]:
    return None if d == 0 else round(100.0 * n / d, 2)


def _avg(xs: Iterable[Optional[float]]) -> Optional[float]:
    vals = [float(x) for x in xs if x is not None]
    return None if not vals else round(sum(vals) / len(vals), 4)


def _fmt(v: Optional[float], kind: str = "pct") -> str:
    if v is None:
        return "n/a"
    if kind == "rate":
        return f"{v * 100:.2f}%"
    if kind == "pct_pts":
        return f"{v:.2f}%"
    return f"{v:.4f}"


def _write_csv(path: Path, rows: List[TradeGrade]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("")
        # still write a header so the file is usable
        fieldnames = list(TradeGrade.__dataclass_fields__.keys())
        with path.open("w", newline="") as f:
            csv.DictWriter(f, fieldnames=fieldnames).writeheader()
        return
    fieldnames = list(TradeGrade.__dataclass_fields__.keys())
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow({k: getattr(r, k) for k in fieldnames})


def _outcome_block(trades: List[TradeGrade], label: str, field: str) -> List[str]:
    outs = [getattr(t, field) for t in trades if getattr(t, field)]
    c = Counter(outs)
    lines = [
        f"{label}: n={len(trades)}  target={c.get('target', 0)}  stop={c.get('stop', 0)}  "
        f"scratch={c.get('scratch', 0)}",
        f"  win rate (excl. scratches) = {_fmt(win_rate(outs, False), 'rate')}",
        f"  win rate (incl. scratches as non-wins) = {_fmt(win_rate(outs, True), 'rate')}",
        f"  average move to 15:15 (favorable %) = {_fmt(_avg(t.move_1515_pct for t in trades), 'pct_pts')}",
        f"  average MFE % = {_fmt(_avg(t.mfe_pct for t in trades), 'pct_pts')}  "
        f"average MAE % = {_fmt(_avg(t.mae_pct for t in trades), 'pct_pts')}",
    ]
    return lines


def _completeness_lines(result: ReplayResult) -> List[str]:
    rows = list(getattr(result, "coverage", []) or [])
    lines = ["DATA COMPLETENESS"]
    if not rows:
        gaps = list(getattr(result, "data_gaps", []) or [])
        if not gaps:
            lines.append("  no coverage rows were recorded for this run.")
            return lines
        lines.append(f"  {len(gaps)} series still missing after this run:")
        for g in gaps:
            strat = ", ".join(g.strategies) if g.strategies else "no strategy reads this series"
            lines.append(f"  - {g.kind} {g.name}: {g.note} [{strat}]")
        return lines
    total = max((r.total for r in rows if r.kind.endswith("_5m") or r.kind == "vix_5m" or r.kind == "nifty_5m"), default=0)
    lines.append(f"  replay weekdays checked: {total}")
    from collections import defaultdict
    grouped: Dict[str, list] = defaultdict(list)
    for row in rows:
        grouped[row.kind].append(row)
    affected = []
    for kind, items in grouped.items():
        ok = [r for r in items if r.adequate and not r.failed_reason]
        thin = [r for r in items if not r.adequate and not r.failed_reason]
        failed = [r for r in items if r.failed_reason]
        if ok:
            lines.append(f"  {kind}: {len(ok)} series cover the window")
        for r in thin[:8]:
            unit = "daily rows" if "daily" in r.kind else "sessions"
            strat = ", ".join(r.strategies) if r.strategies else "no strategy reads this series"
            lines.append(f"  - {r.kind} {r.name}: {r.hit}/{r.total} {unit}; {r.note} [{strat}]")
            for s in r.strategies:
                if s not in affected:
                    affected.append(s)
        if len(thin) > 8:
            lines.append(f"  - {kind}: {len(thin) - 8} more series are short of most sessions")
            for r in thin[8:]:
                for s in r.strategies:
                    if s not in affected:
                        affected.append(s)
        for r in failed:
            lines.append(f"  - {r.kind} {r.name}: tried and failed ({r.failed_reason}); "
                         "not retried unless --refetch-missing or --force-fetch")
            for s in r.strategies:
                if s not in affected:
                    affected.append(s)
    if affected:
        lines.append("  strategies affected: " + ", ".join(affected))
    elif any(not r.adequate or r.failed_reason for r in rows):
        lines.append("  strategies affected: none (see the notes above for gates that change)")
    else:
        lines.append("  required series cover most replay weekdays. "
                     "A 5m series needs bars on more than half of those weekdays; "
                     "a non-empty frame from a single session does not count.")
    if any(r.failed_reason for r in rows):
        lines.append("  Tried-and-failed series stay recorded and do not block an offline rerun.")
    return lines


def _funnel_lines(result: ReplayResult) -> List[str]:
    lines = ["Entry gate funnel (bars that passed the entry-bias rule)"]
    if result.contract_check_skipped:
        lines.append("  Liquid-contract check: skipped (backtest only; the live app still "
                     "requires a liquid contract).")
    lines.append(f"  {'stage':<28} {'reached':>8} {'passed':>8} {'failed here':>12}")
    for key, reached, passed, failed in funnel_counts(result.bars):
        lines.append(f"  {FUNNEL_LABELS.get(key, key):<28} {reached:>8} {passed:>8} {failed:>12}")
    n_bias = sum(1 for b in result.bars if b.entry_bias_passed)
    n_near = sum(1 for b in result.bars if b.entry_bias_passed and b.first_failed_gate)
    lines.append(f"  entry-bias bars = {n_bias}; near misses = {n_near}; "
                 f"de-duplicated entries = {len(result.entry_trades)}")
    return lines


def _per_strategy_table(sids: List[str], by_sid: Dict[str, List[TradeGrade]]) -> List[str]:
    lines = ["Per-strategy win rate (underlying; scratches excluded from the win rate) and average MFE/MAE"]
    lines.append(f"  {'strategy':<28} {'fires':>6} {'ATR win':>10} {'% win':>10} {'avg MFE%':>10} {'avg MAE%':>10}")
    for sid in sids:
        trades = by_sid.get(sid, [])
        wr_atr = win_rate([t.outcome_atr for t in trades], False)
        wr_pct = win_rate([t.outcome_pct for t in trades], False)
        lines.append(
            f"  {sid:<28} {len(trades):>6} {_fmt(wr_atr, 'rate'):>10} {_fmt(wr_pct, 'rate'):>10} "
            f"{_fmt(_avg(t.mfe_pct for t in trades), 'pct_pts'):>10} "
            f"{_fmt(_avg(t.mae_pct for t in trades), 'pct_pts'):>10}"
        )
    return lines


def summarize(result: ReplayResult, cfg: BacktestConfig, extra: Optional[dict] = None) -> str:
    lines: List[str] = []
    lines.append("Nifty signal app — one-month backtest")
    lines.append(f"Generated {datetime.now(IST).strftime('%Y-%m-%d %H:%M %Z')}")
    lines.append("")
    lines.extend(_completeness_lines(result))
    lines.append("")
    lines.append("This report grades the *underlying* price only. Option P&L is not computed "
                 "(no historical option premiums were used).")
    lines.append("option_chain_walls_pcr is always NA in this backtest (\"no historical data\"); "
                 "chains were never synthesized.")
    lines.append("Liquid-contract check: skipped (backtest only). Every other Entry Possible gate "
                 "is the live gate. The live app still requires a liquid contract.")
    lines.append("The live PaperLedger is never incremented (same as the running app), so daily "
                 "entry/loss caps do not bind.")
    lines.append("")
    lines.append("Window")
    lines.append(f"  replay sessions requested: {cfg.days} ending {cfg.end_date.isoformat()} "
                 f"(first weekday {cfg.start_date.isoformat()})")
    lines.append(f"  sessions actually replayed: {len(result.sessions)} -> {', '.join(result.sessions)}")
    lines.append(f"  Excluded (weekend dates, and sessions with fewer than {cfg.min_session_bars} "
                 f"five-minute bars; a normal session has {BARS_PER_SESSION}, so a one-hour "
                 f"Diwali Muhurat session is dropped). An excluded day's daily bar still sits in "
                 f"the history, so the next session's PDH/PDL, CPR and gap use it as the previous "
                 f"day, the same way the live app does:")
    if result.excluded:
        for d, why in result.excluded:
            lines.append(f"    {d}: {why}")
    else:
        lines.append("    none")
    lines.append(f"  bars evaluated: close times {cfg.bar_from.strftime('%H:%M')}–"
                 f"{cfg.bar_to.strftime('%H:%M')} IST; flat at {cfg.exit_time.strftime('%H:%M')}; "
                 f"no overnight holds")
    lines.append(f"  ATR race: +{cfg.atr_target}× / −{cfg.atr_stop}× ATR({cfg.atr_period}, 5m); "
                 f"same-bar conflict counted as {cfg.same_bar_policy}")
    lines.append(f"  Percent race: +{cfg.pct_target}% / −{cfg.pct_stop}%")
    lines.append(f"  Entry Possible de-dupe: one trade until the flag turns off; cooldown={cfg.cooldown_bars} bars")
    if extra:
        for k, v in extra.items():
            lines.append(f"  {k}: {v}")
    if result.errors:
        lines.append(f"  replay errors: {len(result.errors)}")
        for e in result.errors[:20]:
            lines.append(f"    - {e}")
    lines.append("")

    # Fire-rate table
    lines.append("Strategy fire-rate (% of symbol-bar evaluations)")
    counts: Dict[str, Counter] = defaultdict(Counter)
    n_eval = 0
    for rec in result.bars:
        n_eval += 1
        for sid, st in rec.states.items():
            counts[sid][st] += 1
    lines.append(f"  n = {n_eval} symbol-bars  (this is also the denominator for the Neutral concern)")
    # stable order
    sids = sorted(counts)
    header = f"  {'strategy':<28} {'Bullish':>10} {'Bearish':>10} {'Neutral':>10} {'NA':>10} {'n':>8}"
    lines.append(header)
    for sid in sids:
        c = counts[sid]
        n = sum(c.values())
        lines.append(
            f"  {sid:<28} {_fmt_pct(c.get('Bullish', 0), n):>10} {_fmt_pct(c.get('Bearish', 0), n):>10} "
            f"{_fmt_pct(c.get('Neutral', 0), n):>10} {_fmt_pct(c.get('NA', 0), n):>10} {n:>8}"
        )
    lines.append("")

    lines.extend(_funnel_lines(result))
    lines.append("")

    # Entry Possible frequency
    lines.append("Entry Possible frequency")
    raw_true = sum(1 for r in result.bars if r.entry_possible)
    lines.append(f"  raw bars with Entry Possible = {raw_true} / {n_eval} "
                 f"({_fmt_pct(raw_true, n_eval)})")
    lines.append(f"  de-duplicated entries (graded) = {len(result.entry_trades)}")
    by_day: Dict[str, int] = Counter(t.date for t in result.entry_trades)
    if result.sessions:
        per = [by_day.get(d, 0) for d in result.sessions]
        lines.append(f"  entries per session: min={min(per)} median={sorted(per)[len(per)//2]} "
                     f"max={max(per)} mean={sum(per)/len(per):.2f}")
        for d in result.sessions:
            lines.append(f"    {d}: {by_day.get(d, 0)}")
    lines.append("")

    lines.append("Entry Possible overall (underlying, not option P&L)")
    for field, label in (("outcome_atr", "ATR race (entry at signal-bar close)"),
                         ("outcome_pct", "Percent race (entry at signal-bar close)"),
                         ("outcome_atr_next_open", "ATR race (entry at next-bar open, sensitivity)"),
                         ("outcome_pct_next_open", "Percent race (entry at next-bar open, sensitivity)")):
        lines.extend("  " + x if i else x for i, x in enumerate(_outcome_block(result.entry_trades, label, field)))
    lines.append("")

    lines.append("Trigger-relaxed bucket (exactly one entry trigger, and it fired on this bar)")
    lines.append("  The count gate needs two triggers. These bars passed every other gate, "
                 "including candle strength, so that single trigger was on this bar. "
                 "They are not Entry Possible.")
    lines.append(f"  de-duplicated bars graded = {len(result.trigger_relaxed_trades)}")
    for field, label in (("outcome_atr", "ATR race (entry at signal-bar close)"),
                         ("outcome_pct", "Percent race (entry at signal-bar close)")):
        lines.extend("  " + x if i else x for i, x in enumerate(
            _outcome_block(result.trigger_relaxed_trades, label, field)))
    lines.append("")

    # By direction
    lines.append("Entry Possible by direction (ATR race, signal-bar close)")
    for side in ("CALL", "PUT"):
        subset = [t for t in result.entry_trades if t.direction == side]
        lines.extend(_outcome_block(subset, f"  {side}", "outcome_atr"))
    lines.append("")

    # By time of day
    lines.append("Entry Possible by signal time (ATR race, signal-bar close)")
    buckets = defaultdict(list)
    for t in result.entry_trades:
        hh, mm = t.time.split(":")
        h = int(hh)
        if h < 11:
            bucket = "09:20–10:59"
        elif h < 13:
            bucket = "11:00–12:59"
        elif h < 15:
            bucket = "13:00–14:59"
        else:
            bucket = "15:00–15:25"
        buckets[bucket].append(t)
    for name in ("09:20–10:59", "11:00–12:59", "13:00–14:59", "15:00–15:25"):
        lines.extend(_outcome_block(buckets[name], f"  {name}", "outcome_atr"))
    lines.append("")

    # Per-strategy graded fires
    by_sid: Dict[str, List[TradeGrade]] = defaultdict(list)
    for t in result.strategy_trades:
        sid = t.kind.split(":", 1)[-1]
        by_sid[sid].append(t)
    lines.extend(_per_strategy_table(sids, by_sid))
    lines.append("")
    lines.append("Individual strategy fires (de-duplicated runs / trigger starts), ATR race")
    ranked = []
    for sid in sids:
        trades = by_sid.get(sid, [])
        wr = win_rate([t.outcome_atr for t in trades], False)
        ranked.append((sid, trades, wr))
    # sort by hit rate among those with a defined rate; others last
    ranked.sort(key=lambda x: (-1 if x[2] is None else -x[2], x[0]))
    for sid, trades, wr in ranked:
        n_bull = sum(1 for t in trades if t.direction in ("Bullish", "CALL"))
        n_bear = sum(1 for t in trades if t.direction in ("Bearish", "PUT"))
        lines.extend(_outcome_block(
            trades,
            f"  {sid}  fires={len(trades)} (bullish/CALL={n_bull}, bearish/PUT={n_bear})  "
            f"bar-state Neutral%={_fmt_pct(counts[sid].get('Neutral', 0), sum(counts[sid].values()))}",
            "outcome_atr",
        ))
    lines.append("")
    lines.append("Files: trades_entry.csv, trades_except_triggers.csv, trades_strategy.csv, "
                 "near_entries.csv, bars.csv, summary.txt, config.json")
    return "\n".join(lines) + "\n"


def _fmt_pct(n: int, d: int) -> str:
    p = _pct(n, d)
    return "n/a" if p is None else f"{p:.2f}%"


def write_bar_csv(path: Path, bars: List[BarRecord]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["session_date", "as_of", "symbol", "color", "entry_possible", "entry_side",
              "bias_bullish", "bias_bearish", "bias_neutral", "bias_na", "fired_triggers"]
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in bars:
            w.writerow({
                "session_date": r.session_date,
                "as_of": r.as_of,
                "symbol": r.symbol,
                "color": r.color,
                "entry_possible": r.entry_possible,
                "entry_side": r.entry_side or "",
                "bias_bullish": r.bias_bullish,
                "bias_bearish": r.bias_bearish,
                "bias_neutral": r.bias_neutral,
                "bias_na": r.bias_na,
                "fired_triggers": ",".join(r.fired_triggers),
            })


def passed_gates_before_failure(gates: dict, first_failed: str, *, contract_skipped: bool = True) -> List[str]:
    """Gates that passed before the first failure.

    Later gates are not listed, even if their own check passed. The contract
    check is recorded as ``skipped`` when the backtest did not require one.
    """
    out: List[str] = []
    for key in FUNNEL_ORDER:
        if key == first_failed:
            break
        if not gates.get(key):
            continue
        if key == "contract" and contract_skipped:
            out.append("skipped")
        else:
            out.append(key)
    return out


def write_near_csv(path: Path, bars: List[BarRecord]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["session_date", "as_of", "symbol", "side", "color", "first_failed_gate",
              "detail", "passed_gates"]
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in bars:
            if not r.entry_bias_passed or not r.first_failed_gate:
                continue
            passed = passed_gates_before_failure(r.gates, r.first_failed_gate, contract_skipped=True)
            w.writerow({
                "session_date": r.session_date,
                "as_of": r.as_of,
                "symbol": r.symbol,
                "side": r.bias_side,
                "color": r.color,
                "first_failed_gate": r.first_failed_gate,
                "detail": r.first_failed_detail,
                "passed_gates": ",".join(passed),
            })


def write_reports(result: ReplayResult, cfg: BacktestConfig, extra: Optional[dict] = None) -> Path:
    out = Path(cfg.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    _write_csv(out / "trades_entry.csv", result.entry_trades)
    _write_csv(out / "trades_except_triggers.csv", result.trigger_relaxed_trades)
    _write_csv(out / "trades_strategy.csv", result.strategy_trades)
    write_near_csv(out / "near_entries.csv", result.bars)
    write_bar_csv(out / "bars.csv", result.bars)
    text = summarize(result, cfg, extra)
    (out / "summary.txt").write_text(text)
    cfg_dump = {
        "days": cfg.days,
        "end_date": cfg.end_date.isoformat(),
        "start_date": cfg.start_date.isoformat(),
        "sessions_replayed": result.sessions,
        "excluded_sessions": [{"date": d, "reason": why} for d, why in result.excluded],
        "min_session_bars": cfg.min_session_bars,
        "atr_target": cfg.atr_target,
        "atr_stop": cfg.atr_stop,
        "pct_target": cfg.pct_target,
        "pct_stop": cfg.pct_stop,
        "exit_time": cfg.exit_time.strftime("%H:%M"),
        "cooldown_bars": cfg.cooldown_bars,
        "same_bar_policy": cfg.same_bar_policy,
        "contract_check": "skipped" if result.contract_check_skipped else "required",
        "note": ("Option P&L was not computed. option_chain_walls_pcr is NA (no historical data). "
                 "The liquid-contract check was skipped; the live app still requires a liquid contract."),
        "extra": extra or {},
    }
    (out / "config.json").write_text(json.dumps(cfg_dump, indent=2) + "\n")
    return out
