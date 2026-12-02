"""Backtest tool: no-lookahead, grading, de-dupe, mock end-to-end. Does not hit Upstox."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
import pytest

from app.backtest.config import BacktestConfig, default_end_date
from app.backtest.fetch import store_from_mock
from app.backtest.grade import dedupe_runs, grade_trade, win_rate
from app.backtest.replay import replay
from app.backtest.report import write_reports
from app.backtest.snapshot import CHAIN_NA_REASON, build_snapshot, slice_5m, slice_daily
from app.backtest.store import BarStore
from app.engine.color_rule import resolve_rules
from app.engine.runner import evaluate_snapshot
from app.engine.spec import load_spec
from app.market_calendar import IST, session_bar_starts
from app.providers.mock import MockProvider


def _ts(d: date, hh: int, mm: int) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=IST)


def _bars_for_day(d: date, close0: float, step: float = 0.0, pattern=None) -> pd.DataFrame:
    """One session of 5m bars. ``pattern`` is an optional list of (open, high, low, close) per bar."""
    starts = session_bar_starts(d)
    rows = []
    px = close0
    for i, ts in enumerate(starts):
        if pattern is not None and i < len(pattern):
            o, h, l, c = pattern[i]
        else:
            o = px
            c = px + step
            h, l = max(o, c) + 0.2, min(o, c) - 0.2
            px = c
        rows.append({"ts": ts, "open": o, "high": h, "low": l, "close": c, "volume": 1000.0, "oi": 0.0})
    return pd.DataFrame(rows)


def _daily(days, start_px=100.0) -> pd.DataFrame:
    rows = []
    px = start_px
    for i, d in enumerate(days):
        o, c = px, px + 0.5
        rows.append({"date": d, "open": o, "high": c + 1, "low": o - 1, "close": c, "volume": 1e6, "oi": 0.0})
        px = c
    return pd.DataFrame(rows)


def _weekdays_back(end: date, n: int) -> list[date]:
    out = []
    d = end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return list(reversed(out))


def make_store(end: date = date(2026, 11, 27), sessions: int = 5, symbols=("AAA", "BBB"),
               spike_symbol=None, spike_when=None, spike_close=None) -> BarStore:
    """Deterministic store with enough daily history for indicators."""
    sess = _weekdays_back(end, sessions)
    daily_days = _weekdays_back(sess[0] - timedelta(days=1), 80)
    cons = [{"symbol": s, "sector": "IT", "sector_index": "NIFTY IT"} for s in symbols]
    store = BarStore(constituents=cons, meta={"source": "synthetic", "nifty_source": "mock", "nifty_has_volume": True})
    nifty_5 = []
    for d in sess:
        for i, sym in enumerate(symbols):
            df = _bars_for_day(d, close0=100.0 + i, step=0.05)
            if spike_symbol == sym and spike_when and spike_when.date() == d:
                mask = df["ts"] + pd.Timedelta(minutes=5) == spike_when
                df.loc[mask, ["high", "close"]] = spike_close
            store.equity_5m[sym] = pd.concat([store.equity_5m.get(sym, pd.DataFrame()), df], ignore_index=True)
            store.fut_5m[sym] = store.equity_5m[sym].copy()
            store.fut_5m[sym]["oi"] = 50_000
        nifty_5.append(_bars_for_day(d, close0=25000.0, step=1.0))
    store.fut_5m["NIFTY"] = pd.concat(nifty_5, ignore_index=True)
    for sym in symbols:
        store.equity_daily[sym] = _daily(daily_days, 90 + (0 if sym == symbols[0] else 5))
    store.nifty_daily = _daily(daily_days, 24000)
    it_5 = []
    for d in sess:
        it_5.append(_bars_for_day(d, close0=20000.0, step=0.5))
    store.sector_5m["NIFTY IT"] = pd.concat(it_5, ignore_index=True)
    store.sector_daily["NIFTY IT"] = _daily(daily_days, 19000)
    store.vix_5m = pd.concat([_bars_for_day(d, close0=13.0, step=0.0) for d in sess], ignore_index=True)
    return store


# --------------------------------------------------------------------------- no lookahead
def test_slice_5m_excludes_later_bars():
    d = date(2026, 11, 27)
    store = make_store(end=d, sessions=2)
    as_of = _ts(d, 10, 0)  # close of 09:55-10:00
    sliced = slice_5m(store.equity_5m["AAA"], as_of)
    assert sliced["ts"].max() + pd.Timedelta(minutes=5) == as_of
    assert (sliced["ts"] + pd.Timedelta(minutes=5) > as_of).sum() == 0


def test_daily_is_strictly_before_session():
    d = date(2026, 11, 27)
    store = make_store(end=d, sessions=2)
    daily = slice_daily(store.equity_daily["AAA"], d)
    assert daily["date"].max() < d


def test_no_lookahead_evaluation_stable_when_future_bar_changes(spec):
    """Changing a later bar must not change the engine output at an earlier as_of."""
    d = date(2026, 11, 27)
    as_of = _ts(d, 10, 0)
    store = make_store(end=d, sessions=3)
    snap1 = build_snapshot(store, d, as_of, ["AAA"])
    ev1 = evaluate_snapshot(snap1, spec)["AAA"]
    # poison a later bar
    later = _ts(d, 14, 0)
    mask = store.equity_5m["AAA"]["ts"] + pd.Timedelta(minutes=5) == later
    assert mask.any()
    store.equity_5m["AAA"].loc[mask, ["high", "close"]] = 9_999.0
    store.fut_5m["NIFTY"].loc[
        store.fut_5m["NIFTY"]["ts"] + pd.Timedelta(minutes=5) == later, ["high", "close"]
    ] = 99_999.0
    snap2 = build_snapshot(store, d, as_of, ["AAA"])
    # the poisoned bar must not be in the snapshot
    assert (snap2.symbols["AAA"].intraday["close"] == 9_999.0).sum() == 0
    ev2 = evaluate_snapshot(snap2, spec)["AAA"]
    assert ev1.color == ev2.color
    assert ev1.entry_possible == ev2.entry_possible
    assert [s.state for s in ev1.strategies] == [s.state for s in ev2.strategies]
    assert [s.reason for s in ev1.strategies] == [s.reason for s in ev2.strategies]


def test_option_chain_forced_na(spec):
    d = date(2026, 11, 27)
    store = make_store(end=d, sessions=3)
    snap = build_snapshot(store, d, _ts(d, 11, 15), ["AAA"])
    assert snap.symbols["AAA"].chains == {}
    ev = evaluate_snapshot(snap, spec)["AAA"]
    # Replay overwrites the reason to the agreed wording.
    from app.backtest.replay import _force_chain_na
    _force_chain_na(ev)
    by = {s.id: s for s in ev.strategies}
    assert by["option_chain_walls_pcr"].state == "NA"
    assert by["option_chain_walls_pcr"].reason == CHAIN_NA_REASON
    assert by["option_chain_walls_pcr"].trigger is None


# --------------------------------------------------------------------------- grading
def _cfg(**kw) -> BacktestConfig:
    d = date(2026, 11, 27)
    return BacktestConfig(days=1, end_date=d, **kw)


def test_grade_atr_target_before_stop():
    d = date(2026, 11, 27)
    # Build a flat series, then after 10:00 push high through +1 ATR without hitting the stop.
    starts = session_bar_starts(d)
    rows = []
    for ts in starts:
        rows.append({"ts": ts, "open": 100.0, "high": 100.2, "low": 99.8, "close": 100.0, "volume": 1e3, "oi": 0})
    df = pd.DataFrame(rows)
    # Need ATR history: give earlier bars a 2-point range so ATR is meaningful.
    df.loc[df.index < 20, "high"] = 101.0
    df.loc[df.index < 20, "low"] = 99.0
    as_of = _ts(d, 11, 0)
    # After as_of, one bar hits 100 + ATR and stays above the stop.
    # Compute ATR as the grader will, then set the next bar's high.
    from app.backtest.grade import _atr_at
    atr = _atr_at(df, as_of, 14)
    assert atr and atr > 0
    nxt = df["ts"] + pd.Timedelta(minutes=5) > as_of
    i = df.index[nxt][0]
    df.loc[i, "high"] = 100.0 + atr * 1.01
    df.loc[i, "low"] = 99.9
    g = grade_trade(symbol="AAA", kind="entry_possible", direction="CALL",
                    session_date=d, as_of=as_of, bars=df, cfg=_cfg())
    assert g.outcome_atr == "target"
    assert g.entry_close == 100.0


def test_grade_atr_stop_before_target():
    d = date(2026, 11, 27)
    starts = session_bar_starts(d)
    rows = [{"ts": ts, "open": 100.0, "high": 101.0 if i < 20 else 100.2,
             "low": 99.0 if i < 20 else 99.8, "close": 100.0, "volume": 1e3, "oi": 0}
            for i, ts in enumerate(starts)]
    df = pd.DataFrame(rows)
    as_of = _ts(d, 11, 0)
    from app.backtest.grade import _atr_at
    atr = _atr_at(df, as_of, 14)
    nxt = df["ts"] + pd.Timedelta(minutes=5) > as_of
    i = df.index[nxt][0]
    df.loc[i, "low"] = 100.0 - atr * 1.01
    df.loc[i, "high"] = 100.1
    g = grade_trade(symbol="AAA", kind="entry_possible", direction="CALL",
                    session_date=d, as_of=as_of, bars=df, cfg=_cfg())
    assert g.outcome_atr == "stop"


def test_grade_scratch_if_unresolved_by_1515():
    d = date(2026, 11, 27)
    df = _bars_for_day(d, close0=100.0, step=0.0)
    # Tight range, never 0.5% away.
    df["high"] = 100.1
    df["low"] = 99.9
    df["close"] = 100.0
    as_of = _ts(d, 11, 0)
    g = grade_trade(symbol="AAA", kind="entry_possible", direction="CALL",
                    session_date=d, as_of=as_of, bars=df, cfg=_cfg())
    assert g.outcome_atr == "scratch"
    assert g.outcome_pct == "scratch"


def test_same_bar_conflict_counts_as_stop_by_default():
    d = date(2026, 11, 27)
    starts = session_bar_starts(d)
    rows = [{"ts": ts, "open": 100.0, "high": 101.0 if i < 20 else 100.2,
             "low": 99.0 if i < 20 else 99.8, "close": 100.0, "volume": 1e3, "oi": 0}
            for i, ts in enumerate(starts)]
    df = pd.DataFrame(rows)
    as_of = _ts(d, 11, 0)
    from app.backtest.grade import _atr_at
    atr = _atr_at(df, as_of, 14)
    i = df.index[df["ts"] + pd.Timedelta(minutes=5) > as_of][0]
    df.loc[i, "high"] = 100.0 + atr * 1.01
    df.loc[i, "low"] = 100.0 - atr * 1.01
    g = grade_trade(symbol="AAA", kind="entry_possible", direction="CALL",
                    session_date=d, as_of=as_of, bars=df, cfg=_cfg())
    assert g.outcome_atr == "stop"


def test_next_bar_open_sensitivity_differs_when_open_gaps():
    d = date(2026, 11, 27)
    df = _bars_for_day(d, close0=100.0, step=0.0)
    df["high"], df["low"], df["close"] = 100.2, 99.8, 100.0
    as_of = _ts(d, 11, 0)
    # Gap the next open far above the close, then go nowhere — percent target may differ.
    i = df.index[df["ts"] + pd.Timedelta(minutes=5) > as_of][0]
    df.loc[i, "open"] = 100.6
    df.loc[i, "high"] = 100.6
    df.loc[i, "low"] = 100.5
    df.loc[i, "close"] = 100.55
    g = grade_trade(symbol="AAA", kind="entry_possible", direction="CALL",
                    session_date=d, as_of=as_of, bars=df, cfg=_cfg())
    assert g.entry_next_open == 100.6
    # close-entry: +0.5% is 100.5, high 100.6 on next bar -> target on pct
    assert g.outcome_pct == "target"


def test_dedupe_runs_and_cooldown():
    flags = [False, True, True, True, False, False, True, True]
    assert dedupe_runs(flags, 0) == [1, 6]
    # After the first run ends at index 4, a cooldown of 2 starts the next scan at 6,
    # which is itself a run start, so both runs still count.
    assert dedupe_runs(flags, 2) == [1, 6]
    flags2 = [True, True, False, True]
    # First run starts at 0 and ends at 2; +2 cooldown skips the second run at 3.
    assert dedupe_runs(flags2, 2) == [0]


def test_win_rate_excludes_scratches_by_default():
    assert win_rate(["target", "target", "stop", "scratch"]) == pytest.approx(2 / 3)
    assert win_rate(["target", "stop", "scratch"], True) == pytest.approx(1 / 3)
    assert win_rate(["scratch"]) is None or win_rate(["scratch"]) is None
    assert win_rate([], False) is None


# --------------------------------------------------------------------------- mock end-to-end
def test_mock_end_to_end_writes_reports(settings, spec, tmp_path):
    # Restrict to a handful of names and a short window so the test stays fast.
    settings = settings.model_copy(update={"MOCK_SIM_TIME": "15:25", "MOCK_PRIOR_SESSIONS": 8})
    cfg = BacktestConfig(
        days=3,
        end_date=MockProvider(settings).get_snapshot().session_date,
        cache_dir=tmp_path / "cache",
        out_dir=tmp_path / "out",
        source="mock",
        symbols=["RELIANCE", "TCS", "INFY"],
    )
    from app.backtest.fetch import cache_dir_for, load_or_fetch
    store = store_from_mock(settings, cfg)
    store.save(cache_dir_for(cfg))
    again = BarStore.load(cache_dir_for(cfg))
    assert again is not None and "RELIANCE" in again.equity_5m
    # The mock folder is not the Upstox cache.
    assert not (cfg.cache_dir / "store.pkl").exists()

    # zero-API cache: load_or_fetch with mock and existing cache
    cfg.force_fetch = False
    cached = load_or_fetch(settings, cfg)
    assert cached.meta.get("cache_hit") is True

    result = replay(store, spec, cfg, settings)
    assert result.sessions
    assert result.bars
    # every symbol-bar has 14 strategy states, and the chain strategy is NA
    for rec in result.bars:
        assert len(rec.states) == 14
        assert rec.states["option_chain_walls_pcr"] == "NA"
        assert rec.reasons["option_chain_walls_pcr"] == CHAIN_NA_REASON
    out = write_reports(result, cfg, extra={"data_source": "mock"})
    assert (out / "summary.txt").exists()
    assert (out / "trades_entry.csv").exists()
    assert (out / "trades_except_triggers.csv").exists()
    assert (out / "trades_strategy.csv").exists()
    assert (out / "near_entries.csv").exists()
    assert (out / "bars.csv").exists()
    text = (out / "summary.txt").read_text()
    assert "Option P&L is not computed" in text
    assert "option_chain_walls_pcr" in text
    assert "DATA COMPLETENESS" in text
    assert "Liquid-contract check: skipped" in text
    assert "Entry gate funnel" in text
    assert "% win" in text
    # fire-rate denominator equals number of bar records
    assert f"n = {len(result.bars)} symbol-bars" in text
    near_header = (out / "near_entries.csv").read_text().splitlines()[0]
    assert "first_failed_gate" in near_header


def test_cli_mock_smoke(settings, tmp_path, monkeypatch):
    """scripts/backtest.py --source mock should exit 0 and print a summary."""
    from app.backtest.cli import main
    settings = settings.model_copy(update={"MOCK_SIM_TIME": "11:15", "MOCK_PRIOR_SESSIONS": 6})
    # get_settings is cached; point the CLI at our settings via monkeypatch of get_settings
    monkeypatch.setattr("app.backtest.cli.get_settings", lambda: settings)
    snap = MockProvider(settings).get_snapshot()
    argv = [
        "--source", "mock",
        "--days", "2",
        "--end-date", snap.session_date.isoformat(),
        "--symbols", "TCS,INFY",
        "--cache-dir", str(tmp_path / "cache"),
        "--out-dir", str(tmp_path / "out"),
    ]
    assert main(argv) == 0
    assert (tmp_path / "out" / "summary.txt").exists()


def test_default_end_date_is_last_weekday_before_today():
    # 1 Dec 2026 was a Tuesday, so the default end is Monday 30 Nov 2026.
    assert default_end_date(date(2026, 12, 1)) == date(2026, 11, 30)
    # A Monday -> previous Friday
    assert default_end_date(date(2026, 11, 30)) == date(2026, 11, 27)


def test_auto_without_token_exits_2(tmp_path, monkeypatch, capsys):
    from app.backtest.cli import main
    from app.config import Settings
    s = Settings(DATA_MODE="mock", BACKGROUND_REFRESH=False)
    monkeypatch.setattr("app.backtest.cli.get_settings", lambda: s)
    monkeypatch.setattr("app.backtest.cli.credential_status", lambda _s: {
        "env_file_present": False, "token_file_present": False, "token_file_bytes": 0,
        "access_token_env_set": False, "usable": False, "source": None, "expires_at": None,
        "reason": "no token found",
    })
    rc = main(["--source", "auto", "--days", "22",
               "--cache-dir", str(tmp_path / "cache"),
               "--out-dir", str(tmp_path / "out")])
    assert rc == 2
    err = capsys.readouterr().err
    assert "No usable Upstox token" in err
    assert "python scripts/backtest.py --days 22" in err


# --------------------------------------------------------------------------- contract skip, funnel, sessions, refetch
def _boost(df, when, volume=50_000.0):
    mask = df["ts"] + pd.Timedelta(minutes=5) == when
    assert mask.any()
    df.loc[mask, "open"] = 100.0
    df.loc[mask, "close"] = 101.0
    df.loc[mask, "high"] = 101.2
    df.loc[mask, "low"] = 99.9
    df.loc[mask, "volume"] = volume


def _forced_signals(spec):
    from app.engine.aggregate import bias_summary
    from app.engine.color_rule import STRICT_RULE
    from app.models import StrategySignal
    sigs = ([StrategySignal(id=f"s{i}", name=f"s{i}", layer="Bias", state="Bullish", reason="x") for i in range(8)]
            + [StrategySignal(id="orb30_filtered", name="orb", layer="Both", state="Bullish", reason="x",
                              trigger="Bullish", trigger_bars_ago=0),
               StrategySignal(id="fvg_pullback", name="fvg", layer="Entry", state="Bullish", reason="x",
                              trigger="Bullish", trigger_bars_ago=1)]
            + [StrategySignal(id=f"s{i}", name=f"s{i}", layer="Bias", state="Neutral", reason="x") for i in range(10, 14)])
    return sigs, bias_summary(sigs, STRICT_RULE)


def test_live_gate_requires_contract_backtest_skips_it(snapshot, spec, monkeypatch):
    """Empty chains block the live gate. The backtest flag skips only that check."""
    import copy
    from app.engine.aggregate import PaperLedger, entry_decision, pick_contract
    from app.engine.context import InstrumentCtx
    from app.engine.runner import evaluate_snapshot

    sym = "RELIANCE"
    snap = copy.copy(snapshot)
    snap.symbols = dict(snapshot.symbols)
    sd = copy.copy(snap.symbols[sym])
    sd.chains = {}
    sd.iv_rank = 30.0
    snap.symbols = {sym: sd}
    snap.vix = None
    snap.results_calendar = {}
    snap.ban_list = set()
    c = InstrumentCtx(sd.intraday, sd.daily, snap.session_date, snap.as_of)
    c.df5.loc[c.i, "rvol"] = 2.0
    c.df5.loc[c.i, "body"] = 0.8
    sigs, bias = _forced_signals(spec)

    live = entry_decision(sym, sigs, bias, c, snap, spec, "Bullish", PaperLedger(), None)
    assert not live.possible
    contract = next(chk for chk in live.checks if chk.name == "liquid contract")
    assert not contract.passed
    assert "option chain missing" in contract.detail
    assert "skipped" not in contract.detail
    assert pick_contract(sd, float(c.last["close"]), "CALL", "SINGLE_LEG", snap.session_date,
                         spec.entry, 1.0, None)[0] is None

    seen = {}
    from app.engine import runner
    real = runner.entry_decision

    def wrap(*a, **k):
        seen["flag"] = k.get("require_liquid_contract", "missing")
        return real(*a, **k)

    monkeypatch.setattr(runner, "entry_decision", wrap)
    # One symbol is enough to prove the live default. The full book is covered elsewhere.
    one = copy.copy(snapshot)
    one.symbols = {sym: snapshot.symbols[sym]}
    evaluate_snapshot(one, spec)
    assert seen["flag"] is True
    monkeypatch.undo()

    def boom(*_a, **_k):
        raise AssertionError("pick_contract must not run when the contract check is skipped")

    monkeypatch.setattr("app.engine.aggregate.pick_contract", boom)
    skipped = entry_decision(sym, sigs, bias, c, snap, spec, "Bullish", PaperLedger(), None,
                             require_liquid_contract=False)
    assert skipped.possible
    assert skipped.contract is None
    chk = next(c_ for c_ in skipped.checks if c_.name == "liquid contract")
    assert chk.passed and "skipped" in chk.detail


def test_gate_funnel_counts_first_failure():
    from app.backtest.gates import classify_checks, funnel_counts
    from app.backtest.replay import BarRecord
    from app.models import GateCheck

    names = [
        "decisive bias", "not in F&O ban", "no results today/tomorrow/after", "daily limits",
        "loss limit", "time window", "Nifty not against", "no VIX spike", ">= 2 entry triggers",
        "trigger candle strength", "IV Rank not too rich", "liquid contract",
    ]

    def checks(failed):
        return [GateCheck(name=n, passed=n not in failed, detail="x") for n in names]

    flags, first, _detail, except_triggers = classify_checks(checks({">= 2 entry triggers"}))
    assert first == "triggers" and except_triggers and flags["candle"] and flags["contract"]
    flags2, first2, _, except2 = classify_checks(checks({"trigger candle strength"}))
    assert first2 == "candle" and not except2
    _, _, _, except3 = classify_checks(checks({">= 2 entry triggers", "liquid contract"}))
    assert not except3

    def rec(gates, first="", bias=True):
        return BarRecord(
            session_date="2026-11-27", as_of="2026-11-27T10:00:00+05:30", symbol="AAA",
            color="GREEN", entry_possible=not first, entry_side="CALL" if not first else None,
            bias_bullish=10, bias_bearish=0, bias_neutral=0, bias_na=4,
            fired_triggers=[], states={}, triggers={}, reasons={},
            entry_bias_passed=bias, first_failed_gate=first, gates=gates,
        )

    full = {k: True for k in ("bias", "ban", "results", "limits", "loss", "time", "nifty", "vix",
                              "triggers", "candle", "iv", "contract")}
    fail_time = dict(full, time=False, nifty=False, vix=False, triggers=False, candle=False, iv=False, contract=False)
    fail_trig = dict(full, triggers=False)
    rows = funnel_counts([
        rec(fail_time, "time"),
        rec(fail_trig, "triggers"),
        rec(full, ""),
        rec({}, "", bias=False),
    ])
    by = {k: (reached, passed, failed) for k, reached, passed, failed in rows}
    assert by["bias"] == (3, 3, 0)
    assert by["time"] == (3, 2, 1)
    assert by["triggers"] == (2, 1, 1)
    assert by["contract"] == (1, 1, 0)


def test_short_session_and_weekend_are_excluded(monkeypatch):
    end = date(2026, 11, 27)
    store = make_store(end=end, sessions=8, symbols=("AAA",))
    sun = date(2026, 11, 22)
    assert sun.weekday() == 6
    store.equity_5m["AAA"] = pd.concat(
        [store.equity_5m["AAA"], _bars_for_day(sun, 100.0)], ignore_index=True)
    short = date(2026, 11, 19)

    def _cut(df, day, n):
        if df is None or getattr(df, "empty", True) or "ts" not in getattr(df, "columns", []):
            return df
        is_day = pd.to_datetime(df["ts"]).dt.date == day
        return pd.concat([df.loc[~is_day], df.loc[is_day].head(n)], ignore_index=True)

    store.equity_5m["AAA"] = _cut(store.equity_5m["AAA"], short, 8)
    store.fut_5m["AAA"] = _cut(store.fut_5m["AAA"], short, 8)
    store.fut_5m["NIFTY"] = _cut(store.fut_5m["NIFTY"], short, 8)
    store.sector_5m["NIFTY IT"] = _cut(store.sector_5m["NIFTY IT"], short, 8)
    store.vix_5m = _cut(store.vix_5m, short, 8)

    cfg = BacktestConfig(days=8, end_date=end, symbols=["AAA"], min_session_bars=60)
    found = store.sessions_in(cfg.start_date, cfg.end_date)
    kept, excluded = store.partition_sessions(found, cfg.min_session_bars)
    why = {d: reason for d, reason in excluded}
    assert sun in why and "weekend" in why[sun] and "Sunday" in why[sun]
    assert short in why and "short session" in why[short]
    assert sun not in kept and short not in kept

    monkeypatch.setattr("app.backtest.replay.evaluate_snapshot", lambda *a, **k: {})
    result = replay(store, load_spec_safe(), cfg)
    assert sun.isoformat() not in result.sessions
    assert short.isoformat() not in result.sessions
    text = __import__("app.backtest.report", fromlist=["summarize"]).summarize(result, cfg)
    assert sun.isoformat() in text and "weekend" in text
    assert short.isoformat() in text and "short session" in text


def load_spec_safe():
    from app.engine.spec import load_spec
    from app.config import Settings
    return load_spec(Settings().SPEC_PATH)


def test_partial_cache_refetch_skips_series_already_present(tmp_path, settings, monkeypatch):
    from app.backtest.fetch import cache_covers, fetch_many, load_or_fetch

    end = date(2026, 11, 27)
    store = make_store(end=end, sessions=5, symbols=("AAA", "BBB"))
    cfg = BacktestConfig(days=5, end_date=end, cache_dir=tmp_path / "cache", out_dir=tmp_path / "out",
                         source="upstox", symbols=["AAA", "BBB"], refetch_missing=True)
    assert cache_covers(store, cfg)
    store.sector_daily.clear()
    store.sector_5m.pop("NIFTY IT")
    assert not store.is_complete(cfg.start_date, cfg.end_date, ["AAA", "BBB"])
    assert not cache_covers(store, cfg)
    gaps = {(g.kind, g.name): g for g in store.series_gaps(["AAA", "BBB"], include_futures=True)}
    assert ("sector_5m", "NIFTY IT") in gaps
    assert ("sector_daily", "NIFTY IT") in gaps
    assert ("equity_5m", "AAA") not in gaps
    assert ("equity_daily", "AAA") not in gaps
    assert gaps[("sector_5m", "NIFTY IT")].strategies == ("rel_strength",)
    store.save(cfg.cache_dir)

    seen = {}

    def fake_fetch(_settings, cfg, existing=None):
        seen["gaps"] = [(g.kind, g.name) for g in existing.series_gaps(list(cfg.symbols), include_futures=True)]
        existing.sector_5m["NIFTY IT"] = existing.equity_5m["AAA"]
        existing.sector_daily["NIFTY IT"] = existing.equity_daily["AAA"]
        existing.meta["refetched_series"] = ["sector_5m:NIFTY IT", "sector_daily:NIFTY IT"]
        return existing

    monkeypatch.setattr("app.backtest.fetch.fetch_upstox", fake_fetch)
    out = load_or_fetch(settings, cfg)
    assert ("equity_5m", "AAA") not in seen["gaps"]
    assert ("sector_5m", "NIFTY IT") in seen["gaps"]
    assert ("sector_daily", "NIFTY IT") in seen["gaps"]
    assert out.series_gaps(["AAA", "BBB"], include_futures=True) == []
    assert out.meta.get("cache_hit") is False

    sleeps = []
    calls = {"n": 0}

    class _Pool:
        def _parallel(self, fn, items):
            return {it: fn(it) for it in items}

    def flaky(_key):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("local rate budget exhausted")
        return pd.DataFrame({"close": [1.0]})

    found, errors = fetch_many(_Pool(), flaky, ["NIFTY IT"], attempts=4, sleep=lambda s: sleeps.append(s), base=1.0)
    assert list(found) == ["NIFTY IT"] and not errors
    assert sleeps == [1.0, 2.0]


def test_replay_grades_entries_when_only_the_contract_gate_would_fail(spec, monkeypatch, tmp_path):
    """A bar that passes every live gate except the missing chain becomes a graded entry."""
    from app.engine.strategies import REGISTRY, Eval

    end = date(2026, 11, 27)
    store = make_store(end=end, sessions=5, symbols=("AAA",))
    store.equity_daily["AAA"] = store.equity_daily["AAA"].iloc[:40].reset_index(drop=True)
    _boost(store.equity_5m["AAA"], _ts(end, 10, 0))
    _boost(store.equity_5m["AAA"], _ts(end, 10, 5))

    def _forced(sp, c, _m):
        if sp.id == "orb30_filtered":
            return Eval("Bullish", "forced", {}, "Bullish", 0)
        if sp.id == "vwap_pullback" and c.tod() != time(10, 5):
            return Eval("Bullish", "forced", {}, "Bullish", 0)
        return Eval("Bullish", "forced", {})

    for sid in list(REGISTRY):
        monkeypatch.setitem(REGISTRY, sid, _forced)

    cfg = BacktestConfig(days=2, end_date=end, symbols=["AAA"], out_dir=tmp_path / "out",
                         cache_dir=tmp_path / "cache")
    result = replay(store, spec, cfg)
    assert result.entry_trades, "trades_entry should fill once the contract check is skipped"
    assert all(t.contract_check == "skipped" for t in result.entry_trades)
    assert all("contract check skipped" in t.notes for t in result.entry_trades)
    assert result.trigger_relaxed_trades, "bars that failed only the trigger gate should be graded"
    assert all(t.kind == "entry_except_triggers" for t in result.trigger_relaxed_trades)
    assert any(r.first_failed_gate == "triggers" for r in result.bars)
    out = write_reports(result, cfg)
    entry_csv = (out / "trades_entry.csv").read_text()
    assert "skipped" in entry_csv
    assert len(entry_csv.splitlines()) >= 2
    near = (out / "near_entries.csv").read_text()
    assert "triggers" in near
    text = (out / "summary.txt").read_text()
    assert "Entry gate funnel" in text
    assert "entry triggers" in text
    assert "exactly one entry trigger" in text
    assert "Liquid-contract check: skipped" in text
    assert "avg MFE%" in text


def test_cache_requires_date_coverage_and_flags_empty_chunks():
    """A non-empty frame is not a complete window, and an empty month is recorded."""
    from app.backtest.fetch import _historical_chunked

    early = date(2026, 11, 20)
    store = make_store(end=early, sessions=3, symbols=("AAA",))
    cfg = BacktestConfig(days=3, end_date=date(2026, 11, 27), symbols=["AAA"], source="upstox")
    assert not store.replay_window_covered(cfg.start_date, cfg.end_date)
    assert not store.is_complete(cfg.start_date, cfg.end_date, ["AAA"])
    ranges = store.missing_ranges(date(2026, 10, 1), date(2026, 11, 27))
    assert ranges and ranges[-1][1] == date(2026, 11, 27)
    assert ranges[-1][0] > early

    covered = make_store(end=date(2026, 11, 27), sessions=5, symbols=("AAA",))
    cfg_ok = BacktestConfig(days=5, end_date=date(2026, 11, 27), symbols=["AAA"], source="upstox")
    assert covered.replay_window_covered(cfg_ok.start_date, cfg_ok.end_date)
    # One session of futures is not "most" of the replay weekdays.
    day = date(2026, 11, 27)
    fut = covered.fut_5m["AAA"]
    covered.fut_5m["AAA"] = fut[fut["ts"].dt.date == day].reset_index(drop=True)
    rows = covered.coverage_rows(["AAA"], cfg_ok.start_date, cfg_ok.end_date, include_futures=True)
    fut_row = next(r for r in rows if r.kind == "fut_5m" and r.name == "AAA")
    assert fut_row.hit == 1 and fut_row.total >= 3 and not fut_row.adequate
    assert "oi_buildup_futures" in fut_row.strategies

    class _Empty:
        def historical_candles(self, *_a, **_k):
            return []

    notes = []
    df = _historical_chunked(_Empty(), "NSE_EQ|X", "minutes", 5, date(2026, 10, 1), date(2026, 11, 20), 27, notes)
    assert df.empty and notes
    assert any("empty" in n and "2026-10-01" in n for n in notes)


def test_failed_series_do_not_block_an_offline_run(tmp_path, monkeypatch):
    from app.backtest.cli import main
    from app.backtest.fetch import cache_covers
    from app.backtest.replay import ReplayResult
    from app.config import Settings

    end = date(2026, 11, 27)
    store = make_store(end=end, sessions=5, symbols=("AAA", "BBB"))
    store.meta["source"] = "upstox"
    cfg = BacktestConfig(days=5, end_date=end, symbols=["AAA", "BBB"], source="upstox",
                         cache_dir=tmp_path / "cache", out_dir=tmp_path / "out")
    store.sector_5m.pop("NIFTY IT")
    assert not store.is_complete(cfg.start_date, cfg.end_date, ["AAA", "BBB"])
    store.meta["failed_series"] = {
        "sector_5m:NIFTY IT": {"reason": "UpstoxRateLimitError: local rate budget exhausted"},
    }
    assert store.is_complete(cfg.start_date, cfg.end_date, ["AAA", "BBB"])
    assert cache_covers(store, cfg)
    # Not retried unless the flag is set.
    cfg.refetch_missing = True
    assert not cache_covers(store, cfg)
    cfg.refetch_missing = False
    store.save(cfg.cache_dir)

    monkeypatch.setattr("app.backtest.cli.get_settings", lambda: Settings(DATA_MODE="mock", BACKGROUND_REFRESH=False))
    monkeypatch.setattr("app.backtest.cli.credential_status", lambda _s: {
        "env_file_present": False, "token_file_present": False, "token_file_bytes": 0,
        "access_token_env_set": False, "usable": False, "source": None, "expires_at": None,
        "reason": "no token found",
    })
    called = {}

    def fake_replay(store, spec, cfg, settings=None):
        called["replay"] = True
        return ReplayResult(
            sessions=[end.isoformat()],
            coverage=store.coverage_rows(["AAA", "BBB"], cfg.start_date, cfg.end_date, include_futures=True),
        )

    monkeypatch.setattr("app.backtest.cli.replay", fake_replay)
    rc = main(["--source", "auto", "--days", "5", "--end-date", end.isoformat(),
               "--symbols", "AAA,BBB", "--cache-dir", str(cfg.cache_dir),
               "--out-dir", str(cfg.out_dir)])
    assert rc == 0 and called.get("replay") is True
    text = (cfg.out_dir / "summary.txt").read_text()
    assert "tried and failed" in text
    assert "UpstoxRateLimitError" in text


def test_stock_futures_fetched_only_with_refetch_missing():
    from app.backtest.fetch import stock_symbols_to_fetch

    end = date(2026, 11, 27)
    store = make_store(end=end, sessions=5, symbols=("AAA",))
    store.fut_5m.pop("AAA")
    cfg = BacktestConfig(days=5, end_date=end, symbols=["AAA"], source="upstox")
    assert stock_symbols_to_fetch(cfg, store, ["AAA"]) == []
    cfg.refetch_missing = True
    assert stock_symbols_to_fetch(cfg, store, ["AAA"]) == ["AAA"]
    store.fut_5m["AAA"] = store.equity_5m["AAA"]
    assert stock_symbols_to_fetch(cfg, store, ["AAA"]) == []


def test_mock_cache_does_not_replace_upstox_cache(tmp_path, monkeypatch):
    from app.backtest.cli import main
    from app.backtest.fetch import cache_covers, cache_dir_for
    from app.config import Settings

    root = tmp_path / "backtest_cache"
    root.mkdir()
    marker = root / "store.pkl"
    marker.write_bytes(b"REAL")
    end = date(2026, 11, 27)
    store = make_store(end=end, sessions=5, symbols=("AAA",))
    store.meta["source"] = "mock"
    cfg = BacktestConfig(days=5, end_date=end, symbols=["AAA"], source="mock", cache_dir=root)
    assert cache_dir_for(cfg) == root / "mock"
    store.save(cache_dir_for(cfg))
    assert marker.read_bytes() == b"REAL"
    assert cache_covers(BarStore.load(root / "mock"), cfg)
    up = BacktestConfig(days=5, end_date=end, symbols=["AAA"], source="upstox", cache_dir=root)
    assert cache_covers(BarStore.load(root / "mock"), up) is False
    auto = BacktestConfig(days=5, end_date=end, symbols=["AAA"], source="auto", cache_dir=root)
    assert cache_covers(BarStore.load(root / "mock"), auto) is False

    store.save(root)  # a mock-sourced file sitting where Upstox would live
    monkeypatch.setattr("app.backtest.cli.get_settings", lambda: Settings(DATA_MODE="mock", BACKGROUND_REFRESH=False))
    monkeypatch.setattr("app.backtest.cli.credential_status", lambda _s: {
        "env_file_present": False, "token_file_present": False, "token_file_bytes": 0,
        "access_token_env_set": False, "usable": False, "source": None, "expires_at": None,
        "reason": "no token found",
    })
    rc = main(["--source", "auto", "--days", "5", "--end-date", end.isoformat(),
               "--symbols", "AAA", "--cache-dir", str(root), "--out-dir", str(tmp_path / "out")])
    assert rc == 2
    assert BarStore.load(root).meta["source"] == "mock"


def test_replay_logs_session_and_bar_progress(caplog, spec):
    import logging
    caplog.set_level(logging.INFO, logger="app.backtest.replay")
    end = date(2026, 11, 27)
    store = make_store(end=end, sessions=2, symbols=("AAA",))
    cfg = BacktestConfig(days=1, end_date=end, symbols=["AAA"])
    replay(store, spec, cfg)
    assert "replay session" in caplog.text
    assert "(1/1)" in caplog.text
    assert "elapsed=" in caplog.text and "eta=" in caplog.text
    assert "bar 1/" in caplog.text


def test_near_entries_stop_at_first_failure_and_mark_contract_skipped():
    from app.backtest.gates import FUNNEL_ORDER
    from app.backtest.report import passed_gates_before_failure

    flags = {k: True for k in FUNNEL_ORDER}
    flags["time"] = False
    flags["triggers"] = False
    flags["candle"] = False
    stopped = passed_gates_before_failure(flags, "time")
    assert stopped == ["bias", "ban", "results", "limits", "loss"]
    assert "skipped" not in stopped
    assert "nifty" not in stopped
    # Contract is last. When the walk reaches it, the label is skipped, not "contract".
    labelled = passed_gates_before_failure({k: True for k in FUNNEL_ORDER}, "after-contract")
    assert labelled[-1] == "skipped"
    assert "contract" not in labelled
