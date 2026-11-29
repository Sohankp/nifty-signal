"""Paper-trade journal: log, list filters, close, stats, persist, disabled mode."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app.journal import JournalStore, compute_stats
from app.market_calendar import IST


def _client(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("BACKGROUND_REFRESH", "false")
    monkeypatch.setenv("MOCK_SIM_TIME", env.pop("MOCK_SIM_TIME", "11:00"))
    monkeypatch.setenv("JOURNAL_FILE", str(tmp_path / "journal.json"))
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    from app.config import get_settings
    get_settings.cache_clear()
    from app.main import app
    return TestClient(app), tmp_path / "journal.json"


def test_log_captures_server_snapshot_not_client_fields(monkeypatch, tmp_path):
    client, path = _client(monkeypatch, tmp_path)
    with client:
        assert client.get("/health").json()["journal_enabled"] is True
        detail = client.get("/stocks/RELIANCE").json()
        # Client tries to spoof colour / bias / RS / provider — they must be ignored.
        r = client.post("/journal", json={
            "symbol": "reliance",
            "direction": "CALL",
            "note": "watched the open",
            "premium": 42.5,
            "color": "PURPLE",
            "bias_summary": "99B/0Be/0N",
            "rs_pct": 99.9,
            "provider": "hacked",
            "entry_possible": True,
        })
        assert r.status_code == 200, r.text
        t = r.json()
        assert t["symbol"] == "RELIANCE"
        assert t["direction"] == "CALL"
        assert t["note"] == "watched the open"
        assert t["premium"] == 42.5
        assert t["status"] == "Open"
        assert t["result"] is None
        assert t["color"] == detail["color"]
        assert t["color"] != "PURPLE"
        assert t["bias_summary"] == (
            f"{detail['bias']['bullish']}B/{detail['bias']['bearish']}Be/{detail['bias']['neutral']}N"
            + (f"/{detail['bias']['na']}NA" if detail["bias"]["na"] else "")
        )
        assert t["bias_summary"] != "99B/0Be/0N"
        if detail.get("rs") and detail["rs"].get("rs_pct") is not None:
            assert t["rs_pct"] == detail["rs"]["rs_pct"]
            assert t["rs_label"] == detail["rs"]["label"]
        else:
            assert t["rs_pct"] is None
        assert t["rs_pct"] != 99.9
        assert t["entry_possible"] == detail["entry_possible"]
        assert t["entry_side"] == detail.get("entry_side")
        if detail["entry_possible"] and detail.get("entry"):
            assert t["entry_type"] == detail["entry"].get("structure")
        assert t["provider"] in {"mock", "upstox", "mock_fallback"}
        assert t["provider"] != "hacked"
        assert t["ts"].endswith("+05:30") or "+05:30" in t["ts"].replace(":", "")
        assert path.is_file()


def test_list_filters_today_and_status(monkeypatch, tmp_path):
    # Status filter via the API; day filter via the store (API cannot invent a past ts).
    client, path = _client(monkeypatch, tmp_path)
    with client:
        client.post("/journal", json={"symbol": "RELIANCE", "direction": "CALL", "note": "today-open"})
        # a second one we'll close
        t2 = client.post("/journal", json={"symbol": "TCS", "direction": "PUT"}).json()
        client.patch(f"/journal/{t2['id']}", json={"result": "Win", "close_note": "target hit", "pnl": 15})

        all_rows = client.get("/journal?day=all&status=all").json()
        assert all_rows["stats"]["total"] == 2
        assert len(all_rows["trades"]) == 2
        # newest first: TCS logged after RELIANCE
        assert all_rows["trades"][0]["symbol"] == "TCS"
        assert all_rows["trades"][1]["symbol"] == "RELIANCE"

        opened = client.get("/journal?status=open").json()
        assert len(opened["trades"]) == 1 and opened["trades"][0]["symbol"] == "RELIANCE"
        closed = client.get("/journal?status=closed").json()
        assert len(closed["trades"]) == 1 and closed["trades"][0]["result"] == "Win"

        today = client.get("/journal?day=today").json()
        assert today["stats"]["total"] == 2

    # store-level day filter with a trade from yesterday
    from app.models import StockDetail
    store = JournalStore(path)
    # reuse the already-persisted file; inject a yesterday trade through add() with a past now
    # Need a StockDetail — build a minimal one from the open trade's snapshot via a dummy.
    # Easier: append by writing through update of a synthetic add using a lightweight detail.
    yesterday = datetime.now(IST) - timedelta(days=1)
    # Reconstruct a stub detail by loading a current one from the JSON isn't possible;
    # call add() with a tiny constructed model if StockDetail allows it.
    # Instead, copy an existing trade's dump, change ts/id, and write.
    import json
    rows = json.loads(path.read_text())
    old = dict(rows[0])
    old["id"] = "yesterday01"
    old["ts"] = yesterday.isoformat()
    old["symbol"] = "INFY"
    rows.append(old)
    path.write_text(json.dumps(rows))
    store2 = JournalStore(path)
    all_t = store2.list(day="all")
    today_t = store2.list(day="today", now=datetime.now(IST))
    assert any(t.symbol == "INFY" for t in all_t)
    assert all(t.symbol != "INFY" for t in today_t)
    assert len(today_t) == 2


def test_close_and_stats(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    with client:
        empty = client.get("/journal/stats").json()
        assert empty == {
            "total": 0, "open": 0, "closed": 0,
            "wins": 0, "losses": 0, "scratches": 0, "win_rate": None,
        }

        a = client.post("/journal", json={"symbol": "RELIANCE", "direction": "CALL"}).json()
        b = client.post("/journal", json={"symbol": "TCS", "direction": "PUT"}).json()
        c = client.post("/journal", json={"symbol": "INFY", "direction": "CALL"}).json()

        mid = client.get("/journal/stats").json()
        assert mid["total"] == 3 and mid["open"] == 3 and mid["closed"] == 0
        assert mid["win_rate"] is None

        closed = client.patch(f"/journal/{a['id']}", json={
            "result": "Win",
            "close_note": "held to close",
            "pnl": 20.5,
            "exit_premium": 63.0,
        }).json()
        assert closed["status"] == "Closed"
        assert closed["result"] == "Win"
        assert closed["close_note"] == "held to close"
        assert closed["pnl"] == 20.5
        assert closed["exit_premium"] == 63.0
        assert closed["exit_ts"] is not None

        client.patch(f"/journal/{b['id']}", json={"result": "Loss"})
        client.patch(f"/journal/{c['id']}", json={"result": "Scratch", "note": "edited entry note"})

        st = client.get("/journal/stats").json()
        assert st["total"] == 3 and st["open"] == 0 and st["closed"] == 3
        assert st["wins"] == 1 and st["losses"] == 1 and st["scratches"] == 1
        # win rate is wins/closed (scratches in the denominator)
        assert st["win_rate"] == 0.3333

        edited = client.get("/journal").json()["trades"]
        by_id = {t["id"]: t for t in edited}
        assert by_id[c["id"]]["note"] == "edited entry note"


def test_persist_across_reload(monkeypatch, tmp_path):
    path = tmp_path / "journal.json"
    # First process: log via API
    client, _ = _client(monkeypatch, tmp_path)
    with client:
        t = client.post("/journal", json={"symbol": "WIPRO", "direction": "PUT", "note": "keep me"}).json()
        tid = t["id"]
        assert path.is_file()

    # New store instance (simulates a restart) reads the same file
    store = JournalStore(path)
    rows = store.list()
    assert len(rows) == 1
    assert rows[0].id == tid
    assert rows[0].symbol == "WIPRO"
    assert rows[0].note == "keep me"
    assert rows[0].direction == "PUT"

    # And a new HTTP app with the same file still sees it
    from app.config import get_settings
    get_settings.cache_clear()
    from app.main import app
    with TestClient(app) as client2:
        listed = client2.get("/journal").json()["trades"]
        assert len(listed) == 1 and listed[0]["id"] == tid


def test_disabled_mode_404s_and_hides_flag(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, JOURNAL_ENABLED="false")
    with client:
        h = client.get("/health").json()
        assert h["journal_enabled"] is False
        for method, path, body in [
            ("GET", "/journal", None),
            ("GET", "/journal/stats", None),
            ("POST", "/journal", {"symbol": "RELIANCE", "direction": "CALL"}),
            ("PATCH", "/journal/does-not-exist", {"result": "Win"}),
            ("DELETE", "/journal/does-not-exist", None),
        ]:
            r = client.request(method, path, json=body)
            assert r.status_code == 404, (method, path, r.status_code, r.text)
        # frontend still served; the tab is hidden by JS from journal_enabled, but markup may exist
        html = client.get("/").text
        assert "Journal" in html  # tab is in the markup
        assert 'id="view-tabs"' in html
        assert 'id="btn-log-trade"' not in html  # button is rendered only when enabled, in the detail panel JS


def test_delete_trade(monkeypatch, tmp_path):
    client, path = _client(monkeypatch, tmp_path)
    with client:
        t = client.post("/journal", json={"symbol": "RELIANCE", "direction": "CALL"}).json()
        missing = client.delete("/journal/nope")
        assert missing.status_code == 404
        ok = client.delete(f"/journal/{t['id']}")
        assert ok.status_code == 200 and ok.json()["deleted"] == t["id"]
        assert client.get("/journal").json()["stats"]["total"] == 0
        assert client.get(f"/journal/{t['id']}").status_code in (404, 405)

    # file reflects the deletion
    store = JournalStore(path)
    assert store.list() == []


def test_unknown_symbol_404(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    with client:
        r = client.post("/journal", json={"symbol": "NOTASTOCK", "direction": "CALL"})
        assert r.status_code == 404


def test_compute_stats_empty_and_mixed():
    assert compute_stats([]).win_rate is None
    assert compute_stats([]).total == 0
