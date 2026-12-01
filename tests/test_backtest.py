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
    store = store_from_mock(settings, cfg)
    store.save(cfg.cache_dir)
    again = BarStore.load(cfg.cache_dir)
    assert again is not None and "RELIANCE" in again.equity_5m

    # zero-API cache: load_or_fetch with mock and existing cache
    from app.backtest.fetch import load_or_fetch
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
    assert (out / "trades_strategy.csv").exists()
    assert (out / "bars.csv").exists()
    text = (out / "summary.txt").read_text()
    assert "Option P&L is not computed" in text
    assert "option_chain_walls_pcr" in text
    # fire-rate denominator equals number of bar records
    assert f"n = {len(result.bars)} symbol-bars" in text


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
