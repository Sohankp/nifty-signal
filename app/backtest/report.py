"""Write per-trade CSVs and a plain-text summary. Never invent numbers."""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from ..market_calendar import IST
from .config import BacktestConfig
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


def summarize(result: ReplayResult, cfg: BacktestConfig, extra: Optional[dict] = None) -> str:
    lines: List[str] = []
    lines.append("Nifty signal app — one-month backtest")
    lines.append(f"Generated {datetime.now(IST).strftime('%Y-%m-%d %H:%M %Z')}")
    lines.append("")
    lines.append("This report grades the *underlying* price only. Option P&L is not computed "
                 "(no historical option premiums were used).")
    lines.append("option_chain_walls_pcr is always NA in this backtest (\"no historical data\"); "
                 "chains were never synthesized.")
    lines.append("The live PaperLedger is never incremented (same as the running app), so daily "
                 "entry/loss caps do not bind.")
    lines.append("")
    lines.append("Window")
    lines.append(f"  replay sessions requested: {cfg.days} ending {cfg.end_date.isoformat()} "
                 f"(first weekday {cfg.start_date.isoformat()})")
    lines.append(f"  sessions actually replayed: {len(result.sessions)} -> {', '.join(result.sessions)}")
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
    lines.append("Individual strategy fires (de-duplicated runs / trigger starts), ATR race")
    by_sid: Dict[str, List[TradeGrade]] = defaultdict(list)
    for t in result.strategy_trades:
        sid = t.kind.split(":", 1)[-1]
        by_sid[sid].append(t)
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
    lines.append("Files: trades_entry.csv, trades_strategy.csv, bars.csv, summary.txt, config.json")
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


def write_reports(result: ReplayResult, cfg: BacktestConfig, extra: Optional[dict] = None) -> Path:
    out = Path(cfg.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    _write_csv(out / "trades_entry.csv", result.entry_trades)
    _write_csv(out / "trades_strategy.csv", result.strategy_trades)
    write_bar_csv(out / "bars.csv", result.bars)
    text = summarize(result, cfg, extra)
    (out / "summary.txt").write_text(text)
    cfg_dump = {
        "days": cfg.days,
        "end_date": cfg.end_date.isoformat(),
        "start_date": cfg.start_date.isoformat(),
        "sessions_replayed": result.sessions,
        "atr_target": cfg.atr_target,
        "atr_stop": cfg.atr_stop,
        "pct_target": cfg.pct_target,
        "pct_stop": cfg.pct_stop,
        "exit_time": cfg.exit_time.strftime("%H:%M"),
        "cooldown_bars": cfg.cooldown_bars,
        "same_bar_policy": cfg.same_bar_policy,
        "note": "Option P&L was not computed. option_chain_walls_pcr is NA (no historical data).",
        "extra": extra or {},
    }
    (out / "config.json").write_text(json.dumps(cfg_dump, indent=2) + "\n")
    return out
