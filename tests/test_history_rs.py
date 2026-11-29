"""Signal history and display-only relative strength. Does not change strategy votes."""
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.engine.runner import evaluate_snapshot
from app.history import HistoryStore, build_note, entry_label, snapshot_from_detail
from app.market_calendar import IST
from app.models import BiasSummary, EntryDecision, HistorySnapshot, RelStrength, StockDetail, StrategySignal
from app.providers.mock import MockProvider
from app.rel_strength import attach_rs, classify, compute_rs, day_change_pct, nifty_change
from app.service import SignalService

T0 = datetime(2026, 11, 25, 10, 30, tzinfo=IST)


def _settings(**kw):
    base = dict(DATA_PROVIDER="mock", DATA_MODE="mock", MOCK_SEED=7, MOCK_SIM_TIME="10:30",
                BACKGROUND_REFRESH=False, REFRESH_ON_STARTUP=False, HISTORY_ENABLED=True,
                HISTORY_LENGTH=6, HISTORY_DEDUPE_SAME_BAR=True, HISTORY_PERSIST=False,
                RS_ENABLED=True, RS_THRESHOLD_PCT=0.3)
    base.update(kw)
    return Settings(_env_file=None, **base)


def _detail(symbol="RELIANCE", color="GREY", as_of=T0, entry_side=None, possible=False,
            triggers=None, strategies=None, change_pct=1.0, live=None,
            bull=3, bear=1, neu=8, na=2):
    sigs = strategies or [
        StrategySignal(id="orb30_filtered", name="ORB 30", layer="Both", state="Bullish", reason="x"),
        StrategySignal(id="vwap_pullback", name="VWAP pullback", layer="Both", state="Bearish", reason="y"),
        StrategySignal(id="rel_strength", name="RS vs Nifty", layer="Bias", state="Neutral", reason="z"),
    ]
    if possible and entry_side:
        color = "GREEN" if entry_side == "CALL" else "RED"
    entry = EntryDecision(possible=possible, side=entry_side, fired_triggers=triggers or [],
                          blocked_by=[] if possible else ["no entry"], checks=[])
    return StockDetail(
        symbol=symbol, sector="Energy", ltp=1500.0, change_pct=change_pct, color=color,
        bias=BiasSummary(color=color, bullish=bull, bearish=bear, neutral=neu, na=na,
                         active=bull + bear + neu, fired=bull + bear, label="x"),
        entry_possible=possible, entry_side=entry_side if possible else None,
        as_of=as_of, nifty_state="Neutral", entry=entry, strategies=sigs, live=live,
    )


# ------------------------------------------------------------------ RS math / classification
def test_rs_math_and_classification():
    assert classify(0.3, 0.3) == "Outperforming"
    assert classify(0.29, 0.3) == "In line"
    assert classify(-0.3, 0.3) == "Underperforming"
    assert classify(-0.299, 0.3) == "In line"
    assert classify(0.0, 0.3) == "In line"
    assert classify(None) is None
    assert day_change_pct(103, 100) == pytest.approx(3.0)
    assert day_change_pct(100, 0) is None
    r = compute_rs(1.5, 0.3, 0.3, "Nifty 50 index")
    assert r.rs_pct == pytest.approx(1.2) and r.label == "Outperforming" and r.vs == "Nifty 50 index"
    r = compute_rs(0.4, 0.2, 0.3)
    assert r.rs_pct == pytest.approx(0.2) and r.label == "In line"
    r = compute_rs(-1.0, 0.2, 0.3)
    assert r.rs_pct == pytest.approx(-1.2) and r.label == "Underperforming"
    assert compute_rs(None, 1.0).rs_pct is None and compute_rs(1.0, None).label is None


def test_rs_from_mock_series_matches_closed_candles(snapshot, spec):
    """Mock mode uses the same series as change_pct (stock) and snap.nifty (Nifty future)."""
    ev = evaluate_snapshot(snapshot, spec)
    attach_rs(ev, snapshot, threshold=0.3, enabled=True, prefer_live=False)
    nchg, vs = nifty_change(snapshot)
    assert vs == "Nifty (futures series)" and nchg is not None
    d = ev["RELIANCE"]
    assert d.rs is not None and d.rs.rs_pct == pytest.approx(round(d.change_pct - nchg, 2))
    assert d.rs.nifty_chg_pct == pytest.approx(round(nchg, 2))
    assert d.rs.label in {"Outperforming", "Underperforming", "In line"}


def test_rs_prefers_upstox_ltp_and_index_quote():
    from app.providers.base import IndexData, MarketSnapshot
    import pandas as pd
    ts = T0
    nifty = IndexData("NIFTY",
                      pd.DataFrame({"ts": [ts], "open": [1], "high": [1], "low": [1], "close": [26000], "volume": [1]}),
                      pd.DataFrame({"date": [ts.date()], "open": [1], "high": [1], "low": [1], "close": [25900], "volume": [1]}))
    # series would give a different number than the LTP/index quote
    snap = MarketSnapshot(as_of=ts, session_date=ts.date(), symbols={}, nifty=nifty, sectors={},
                          source="upstox", meta={"nifty_index_change_pct": 0.5})
    d = _detail(change_pct=2.0, live={"ltp": 1515.0, "cp": 1500.0, "source": "rest_ltp"})
    attach_rs({"RELIANCE": d}, snap, threshold=0.3, prefer_live=True)
    # stock (1515/1500-1)*100 = 1.0; nifty index 0.5; rs = 0.5 => Outperforming
    assert d.rs.stock_chg_pct == pytest.approx(1.0)
    assert d.rs.nifty_chg_pct == pytest.approx(0.5)
    assert d.rs.rs_pct == pytest.approx(0.5) and d.rs.vs == "Nifty 50 index"
    assert d.rs.label == "Outperforming"


def test_rs_does_not_change_strategy_votes(snapshot, spec):
    ev1 = evaluate_snapshot(snapshot, spec)
    states = {sym: [s.state for s in d.strategies] for sym, d in ev1.items()}
    attach_rs(ev1, snapshot, threshold=0.01, enabled=True)
    ev2 = evaluate_snapshot(snapshot, spec)
    assert {sym: [s.state for s in d.strategies] for sym, d in ev2.items()} == states


# ------------------------------------------------------------------ history
def test_history_ring_buffer_length():
    store = HistoryStore(length=3, dedupe_same_bar=False)
    for i in range(5):
        store.record({"RELIANCE": _detail(as_of=T0 + timedelta(minutes=5 * i), color="GREY")},
                     T0 + timedelta(minutes=5 * i))
    rows = store.for_symbol("RELIANCE")
    assert len(rows) == 3
    # newest first; kept the last three bars
    assert [r.as_of.minute for r in rows] == [50, 45, 40]


def test_history_dedupe_same_bar_updates_timestamp():
    store = HistoryStore(length=6, dedupe_same_bar=True)
    d = _detail(as_of=T0, color="GREY")
    store.record({"RELIANCE": d}, T0)
    store.record({"RELIANCE": d}, T0 + timedelta(seconds=90))
    rows = store.for_symbol("RELIANCE")
    assert len(rows) == 1
    assert rows[0].as_of == T0
    assert rows[0].ts == T0 + timedelta(seconds=90)


def test_history_dedupe_off_appends_even_on_same_bar():
    store = HistoryStore(length=6, dedupe_same_bar=False)
    d = _detail(as_of=T0)
    store.record({"RELIANCE": d}, T0)
    store.record({"RELIANCE": d}, T0 + timedelta(seconds=30))
    assert len(store.for_symbol("RELIANCE")) == 2


def test_history_entry_labels_and_notes():
    store = HistoryStore(length=6, dedupe_same_bar=True)
    first = _detail(as_of=T0, color="GREY", possible=False)
    assert entry_label(first) is None
    store.record({"RELIANCE": first}, T0)
    call = _detail(as_of=T0 + timedelta(minutes=5), color="GREEN", possible=True, entry_side="CALL",
                   triggers=["orb30_filtered", "vwap_pullback"])
    assert entry_label(call) == "CALL ENTRY"
    store.record({"RELIANCE": call}, T0 + timedelta(minutes=5))
    put = _detail(as_of=T0 + timedelta(minutes=10), color="RED", possible=True, entry_side="PUT",
                  triggers=["vwap_pullback"])
    assert entry_label(put) == "PUT ENTRY"
    store.record({"RELIANCE": put}, T0 + timedelta(minutes=10))
    bias_only = _detail(as_of=T0 + timedelta(minutes=15), color="GREEN", possible=False)
    store.record({"RELIANCE": bias_only}, T0 + timedelta(minutes=15))
    rows = store.for_symbol("RELIANCE")
    assert rows[0].entry is None and "Bias only" in rows[0].note
    assert rows[0].note.startswith("Color changed RED→GREEN")
    assert rows[1].entry == "PUT ENTRY" and rows[1].note.startswith("Color changed GREEN→RED")
    assert "PUT ENTRY: VWAP pullback" in rows[1].note
    assert rows[2].entry == "CALL ENTRY" and "ORB 30" in rows[2].note
    assert rows[2].bullish == ["orb30_filtered"] and rows[2].names["orb30_filtered"] == "ORB 30"
    assert build_note(_detail(color="GREY"), None) == "No change"


def test_history_persist_roundtrip(tmp_path):
    path = tmp_path / "h.json"
    s1 = HistoryStore(length=4, persist=True, path=path)
    s1.record({"TCS": _detail("TCS", as_of=T0, color="GREEN")}, T0)
    s2 = HistoryStore(length=4, persist=True, path=path)
    rows = s2.for_symbol("TCS")
    assert len(rows) == 1 and rows[0].color == "GREEN" and rows[0].as_of == T0


# ------------------------------------------------------------------ flags off + API
def test_flags_off_omit_history_and_rs():
    s = _settings(HISTORY_ENABLED=False, RS_ENABLED=False)
    svc = SignalService(s)
    svc.refresh()
    d = svc.stock_detail("RELIANCE")
    assert d.rs is None and d.history == []
    assert svc.history_for("RELIANCE") == [] and svc.trend_for("RELIANCE") is None


def test_api_fields_history_trend_and_rs(monkeypatch):
    monkeypatch.setenv("BACKGROUND_REFRESH", "false")
    monkeypatch.setenv("REFRESH_ON_STARTUP", "false")
    monkeypatch.setenv("MOCK_SIM_TIME", "10:30")
    monkeypatch.setenv("MOCK_SEED", "7")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.main import app
    from app.service import SignalService
    svc = SignalService(_settings())
    with TestClient(app) as client:
        app.state.svc = svc
        assert client.post("/refresh").status_code == 200
        r = client.get("/stocks").json()
        row = next(s for s in r["stocks"] if s["symbol"] == "RELIANCE")
        assert row["rs"] is not None and row["rs"]["rs_pct"] is not None
        assert row["rs"]["label"] in {"Outperforming", "Underperforming", "In line"}
        assert row["trend"] == [row["color"]]
        d = client.get("/stocks/RELIANCE").json()
        assert len(d["history"]) == 1
        h = d["history"][0]
        assert h["color"] == d["color"] and "bullish" in h and "bearish" in h
        assert h["entry"] in (None, "CALL ENTRY", "PUT ENTRY")
        assert client.get("/stocks/RELIANCE/history").json()["history"] == d["history"]
        # walk the clock: new bars append (dedupe does not collapse them)
        for t in ("10:35", "10:40", "10:45"):
            assert client.post(f"/refresh?sim_time={t}").json()["sim_time"] == t
        hist = client.get("/stocks/RELIANCE/history").json()["history"]
        assert len(hist) == 4
        assert hist[0]["as_of"] > hist[-1]["as_of"]
        # same bar: timestamp updates, length stays
        n = len(hist)
        client.post("/refresh?sim_time=10:45")
        hist2 = client.get("/stocks/RELIANCE/history").json()["history"]
        assert len(hist2) == n
        # flags off after a fresh service
        svc2 = SignalService(_settings(HISTORY_ENABLED=False, RS_ENABLED=False))
        svc2.refresh()
        app.state.svc = svc2
        row = client.get("/stocks").json()["stocks"][0]
        assert row["rs"] is None and row["trend"] is None
        assert client.get(f"/stocks/{row['symbol']}").json()["history"] == []
        assert client.get(f"/stocks/{row['symbol']}/history").json()["history"] == []
        assert client.post("/refresh?sim_time=not-a-time").status_code == 400
    get_settings.cache_clear()


def test_service_records_history_across_mock_times():
    svc = SignalService(_settings(HISTORY_LENGTH=3, HISTORY_DEDUPE_SAME_BAR=True))
    for t in ("10:30", "10:35", "10:40", "10:45"):
        svc.settings.MOCK_SIM_TIME = t
        svc.refresh()
    h = svc.history_for("RELIANCE")
    assert len(h) == 3
    minutes = [x.as_of.astimezone(IST).minute for x in h]
    assert minutes == [45, 40, 35]          # newest first; 10:30 dropped by the ring
    assert svc.trend_for("RELIANCE") is not None and len(svc.trend_for("RELIANCE")) == 3
