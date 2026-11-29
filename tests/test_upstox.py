"""Upstox integration tests. No credentials and no network: httpx.MockTransport + a fixture master."""
import json
import logging
import os
import stat
from datetime import date, datetime, timedelta

import httpx
import pandas as pd
import pytest

from app.config import Settings
from app.engine.runner import evaluate_snapshot
from app.market_calendar import IST
from app.providers import FallbackProvider, make_provider
from app.providers.mock import MockProvider
from app.providers.upstox import UpstoxProvider, candles_to_df, chain_to_table, closed_session_bars
from app.providers.upstox_auth import resolve_token, save_token, token_expiry
from app.providers.upstox_client import (RateLimiter, UpstoxAuthError, UpstoxClient, UpstoxRateLimitError,
                                         UpstoxServerError, enc_key)
from app.providers.upstox_instruments import InstrumentMaster
from tests.upstox_fake import FIXTURE, FakeUpstox

NOW = datetime(2026, 11, 25, 11, 2, tzinfo=IST)          # Wednesday, market open
TOKEN = "test-token-123"


def make_settings(tmp_path, **kw):
    base = dict(DATA_PROVIDER="upstox", UPSTOX_ACCESS_TOKEN=TOKEN, UPSTOX_CACHE_DIR=tmp_path / "cache",
                UPSTOX_TOKEN_FILE=tmp_path / "tok.json", UPSTOX_SYMBOLS="RELIANCE,TCS", UPSTOX_MAX_RETRIES=2,
                UPSTOX_BACKOFF_BASE_SECONDS=0.0, BACKGROUND_REFRESH=False, MOCK_SIM_TIME="10:30", MOCK_SEED=7)
    base.update(kw)
    return Settings(_env_file=None, **base)


def make_provider_for(tmp_path, now=NOW, fail=None, **kw):
    s = make_settings(tmp_path, **kw)
    fake = FakeUpstox(now, fail)
    p = UpstoxProvider(s, transport=httpx.MockTransport(fake), now=lambda: now, sleep=lambda _: None,
                       instrument_get=lambda url: FIXTURE.read_bytes())
    return p, fake


# ------------------------------------------------------------------ instrument master
def test_instrument_key_resolution(tmp_path):
    m = InstrumentMaster("https://x/NSE.json.gz", tmp_path, http_get=lambda u: FIXTURE.read_bytes(), now=lambda: NOW)
    m.ensure()
    assert m.equity_key("RELIANCE") == "NSE_EQ|INE002A01018"
    assert m.equity_key("tcs") == "NSE_EQ|INE467B01029"
    assert m.index_key("NIFTY") == "NSE_INDEX|Nifty 50"
    assert m.index_key("NIFTY ENERGY") == "NSE_INDEX|Nifty Energy"
    assert m.index_key("India VIX") == "NSE_INDEX|India VIX"
    near = m.future("RELIANCE", NOW.date())
    assert near.key.startswith("NSE_FO|") and near.expiry == date(2026, 12, 29)   # ms epoch -> IST date
    assert m.future("RELIANCE", date(2026, 12, 30)).expiry > date(2026, 12, 29)   # expired contracts skipped
    exps = m.option_expiries("RELIANCE", NOW.date(), 2)
    assert len(exps) == 2 and exps[0] == date(2026, 12, 29)
    assert m.strike_step("RELIANCE", exps[0], 1500) in (10.0, 20.0)
    assert enc_key("NSE_EQ|INE848E01016") == "NSE_EQ%7CINE848E01016"


def test_instrument_master_daily_refresh_and_stale_fallback(tmp_path):
    calls = []

    def get(url):
        calls.append(url)
        return FIXTURE.read_bytes()

    m = InstrumentMaster("https://x/NSE.json.gz", tmp_path, refresh_after="06:00", http_get=get, now=lambda: NOW)
    m.ensure()
    m.ensure()
    assert len(calls) == 1                                   # cached for the day
    old = (NOW - timedelta(days=1)).timestamp()
    os.utime(m.cache_file, (old, old))
    m.ensure()
    assert len(calls) == 2                                   # yesterday's file -> re-download
    os.utime(m.cache_file, (old, old))
    m2 = InstrumentMaster("https://x/NSE.json.gz", tmp_path, http_get=lambda u: (_ for _ in ()).throw(OSError("down")),
                          now=lambda: NOW)
    m2.ensure()                                              # download fails -> stale cache + warning
    assert m2.stale_warning and m2.equity_key("RELIANCE")


# ------------------------------------------------------------------ candles
def test_candle_parsing_sorts_and_drops_forming_and_offsession():
    raw = [["2026-11-25T11:00:00+05:30", 10, 11, 9, 10.5, 100, 7],      # forming at 11:02
           ["2026-11-25T10:55:00+05:30", 9, 10, 8, 9.5, 200, 6],
           ["2026-11-25T09:10:00+05:30", 9, 9, 9, 9, 1, 0],            # pre-open, outside session
           ["2026-11-25T10:50:00+05:30", 8, 9, 7, 8.5, 300, 5]]
    df = candles_to_df(raw)
    assert list(df["close"]) == [9, 8.5, 9.5, 10.5]
    assert str(df["ts"].dt.tz) == "Asia/Kolkata"
    closed = closed_session_bars(df, NOW)
    assert [t.strftime("%H:%M") for t in closed["ts"]] == ["10:50", "10:55"]
    assert closed["oi"].tolist() == [5, 6]


def test_chain_mapping_columns():
    from tests.upstox_fake import FakeUpstox
    fake = FakeUpstox(NOW)
    req = httpx.Request("GET", "https://api.upstox.com/v2/option/chain",
                        params={"instrument_key": "NSE_EQ|INE002A01018", "expiry_date": "2026-12-29"},
                        headers={"Authorization": f"Bearer {TOKEN}"})
    rows = fake(req).json()["data"]
    t, spot = chain_to_table(rows)
    for col in ["strike", "call_oi", "put_oi", "call_ltp", "call_bid", "call_ask", "call_volume",
                "put_ltp", "put_bid", "put_ask", "put_volume", "iv", "call_prev_oi", "put_prev_oi"]:
        assert col in t.columns
    assert spot == 1500.0
    assert t.loc[t["strike"] == 1550, "iv"].item() == 24.5      # OTM call side above spot
    assert t.loc[t["strike"] == 1450, "iv"].item() == 26.0      # OTM put side below spot


# ------------------------------------------------------------------ HTTP errors / retries
def _client(handler, sleeps=None, retries=2):
    return UpstoxClient(lambda: TOKEN, transport=httpx.MockTransport(handler), max_retries=retries,
                        backoff_base=0.01, sleep=(sleeps.append if sleeps is not None else (lambda _: None)))


def test_401_is_typed_and_not_retried():
    n = []

    def h(req):
        n.append(1)
        return httpx.Response(401, json={"status": "error", "errors": [{"errorCode": "UDAPI100050",
                              "message": "Invalid token used to access API"}]})
    with pytest.raises(UpstoxAuthError) as e:
        _client(h).get("/v3/market-quote/ltp", {"instrument_key": "NSE_EQ|X"})
    assert "token expired" in str(e.value) and "regenerate" in str(e.value) and "UDAPI100050" in str(e.value)
    assert len(n) == 1


def test_429_retries_with_retry_after_then_succeeds():
    seq = [httpx.Response(429, headers={"Retry-After": "2"}, json={"status": "error", "errors": []}),
           httpx.Response(200, json={"status": "success", "data": {"ok": 1}})]
    sleeps = []
    c = _client(lambda req: seq.pop(0), sleeps)
    assert c.get("/v3/market-quote/ltp") == {"ok": 1}
    assert sleeps == [2.0] and c.stats["http_429"] == 1 and c.stats["retries"] == 1


def test_5xx_exhausts_retries():
    n = []

    def h(req):
        n.append(1)
        return httpx.Response(503, text="unavailable")
    sleeps = []
    with pytest.raises(UpstoxServerError):
        _client(h, sleeps, retries=2).get("/v2/option/chain")
    assert len(n) == 3 and len(sleeps) == 2 and sleeps[1] > sleeps[0]   # exponential backoff


def test_persistent_429_raises_rate_limit_error():
    with pytest.raises(UpstoxRateLimitError):
        _client(lambda r: httpx.Response(429, json={}), retries=1).get("/v3/market-quote/ltp")


# ------------------------------------------------------------------ rate limiter
class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_rate_limiter_token_bucket_and_windows():
    clk = FakeClock()
    rl = RateLimiter(per_second=5, windows=[(8, 60.0)], clock=clk, sleep=clk.sleep, max_wait=120)
    for _ in range(5):
        assert rl.try_acquire() == 0.0           # bucket burst
    assert rl.try_acquire() > 0                  # 6th within the same instant must wait
    for _ in range(3):
        rl.acquire()                             # refills at 5/s
    assert clk.t == pytest.approx(0.6, abs=0.01)
    t_before = clk.t
    rl.acquire()                                 # 9th call: minute window (8) is full -> wait ~60s
    assert clk.t - t_before >= 59
    rl2 = RateLimiter(per_second=1, windows=[(1, 1800.0)], clock=clk, sleep=clk.sleep, max_wait=5)
    rl2.acquire()
    with pytest.raises(UpstoxRateLimitError):
        rl2.acquire()                            # would wait 30 min > max_wait


# ------------------------------------------------------------------ provider switch / config
def test_provider_switch_and_alias(tmp_path):
    assert Settings(_env_file=None).provider == "mock"
    assert Settings(_env_file=None, DATA_MODE="upstox").provider == "upstox"          # legacy alias
    s = Settings(_env_file=None, DATA_PROVIDER="mock", DATA_MODE="upstox")
    assert s.provider == "mock" and s.DATA_MODE == "mock"                              # DATA_PROVIDER wins
    assert Settings(_env_file=None, DATA_PROVIDER="").provider == "mock"
    assert isinstance(make_provider(Settings(_env_file=None)), MockProvider)
    assert isinstance(make_provider(make_settings(tmp_path)), UpstoxProvider)
    assert isinstance(make_provider(make_settings(tmp_path, UPSTOX_FALLBACK_TO_MOCK=True)), FallbackProvider)
    assert make_settings(tmp_path).UPSTOX_FALLBACK_TO_MOCK is False                    # default: no silent mock


# ------------------------------------------------------------------ provider end to end
def test_upstox_snapshot_live_session(tmp_path, spec):
    p, fake = make_provider_for(tmp_path)
    snap = p.get_snapshot()
    assert snap.source == "upstox" and snap.meta["market_status"] == "live"
    assert snap.session_date == NOW.date() and snap.as_of == datetime(2026, 11, 25, 11, 0, tzinfo=IST)
    rel = snap.symbols["RELIANCE"]
    assert rel.intraday["ts"].is_monotonic_increasing and rel.intraday["ts"].iloc[-1].strftime("%H:%M") == "10:55"
    assert rel.daily["date"].max() < NOW.date() and len(rel.daily) > 200
    assert rel.fut is not None and rel.fut_prev_oi and rel.fut_prev_close
    assert len(rel.chains) == 2 and rel.iv_now == pytest.approx(24.5, abs=2)
    ch = rel.chains[min(rel.chains)]
    assert "prior-day OI" in ch.baseline_note and (ch.table["call_oi_base"] < ch.table["call_oi"]).all()
    assert rel.iv_rank_is_proxy is True                      # no stored IV history yet -> HV proxy
    assert rel.live["ltp"] == 1500.0 and rel.live["source"] == "rest_ltp"
    assert "TCS" in snap.symbols and not snap.symbols["TCS"].chains   # no TCS options in fixture -> NA
    assert set(snap.sectors) == {"NIFTY ENERGY", "NIFTY IT"} and snap.vix is not None
    # second refresh reuses daily history (no new historical calls) and cached chains
    hist_calls = sum(1 for c in fake.calls if c.startswith("/v3/historical-candle/") and "intraday" not in c)
    p.get_snapshot()
    assert sum(1 for c in fake.calls if c.startswith("/v3/historical-candle/") and "intraday" not in c) == hist_calls
    assert sum(1 for c in fake.calls if c == "/v2/option/chain") == 2
    res = evaluate_snapshot(snap, spec)
    assert set(res) == {"RELIANCE", "TCS"}
    states = {s.id: s.state for s in res["TCS"].strategies}
    assert states["option_chain_walls_pcr"] == "NA"
    assert states["oi_buildup_futures"] != "NA" or "futures" in " ".join(res["TCS"].data_notes)


def test_per_symbol_failure_marks_symbol_errored(tmp_path):
    p, _ = make_provider_for(tmp_path, fail={"intraday/NSE_EQ|INE467B01029": 500})
    snap = p.get_snapshot()
    assert "RELIANCE" in snap.symbols and "TCS" not in snap.symbols
    assert "TCS" in snap.errors and "server error" in snap.errors["TCS"]


def test_chain_failure_only_degrades_that_part(tmp_path):
    p, _ = make_provider_for(tmp_path, fail={"/v2/option/chain": 400})
    snap = p.get_snapshot()
    assert not snap.symbols["RELIANCE"].chains
    assert any("chain" in w for w in snap.warnings["RELIANCE"])


def test_baseline_captured_in_0930_window(tmp_path):
    t = datetime(2026, 11, 25, 9, 36, tzinfo=IST)
    p, _ = make_provider_for(tmp_path, now=t)
    snap = p.get_snapshot()
    ch = snap.symbols["RELIANCE"].chains[min(snap.symbols["RELIANCE"].chains)]
    assert "snapshot at 09:36" in ch.baseline_note
    assert (tmp_path / "cache" / "oi_baseline_2026-11-25.json").exists()


def test_outside_market_hours_uses_last_session(tmp_path):
    sat = datetime(2026, 11, 28, 10, 0, tzinfo=IST)
    p, _ = make_provider_for(tmp_path, now=sat)
    snap = p.get_snapshot()
    assert snap.meta["market_status"] == "last_session" and snap.session_date == date(2026, 11, 27)
    assert "showing last session 2026-11-27" in snap.meta["data_label"]
    assert snap.as_of == datetime(2026, 11, 27, 15, 30, tzinfo=IST)
    after = datetime(2026, 11, 25, 18, 0, tzinfo=IST)
    p2, _ = make_provider_for(tmp_path / "b", now=after)
    assert p2.get_snapshot().meta["market_status"] == "closed"


def test_auth_failure_aborts_refresh_with_clear_message(tmp_path):
    p, _ = make_provider_for(tmp_path, UPSTOX_ACCESS_TOKEN="wrong-token")
    with pytest.raises(UpstoxAuthError, match="regenerate"):
        p.get_snapshot()


# ------------------------------------------------------------------ fallback labelling
def test_no_fallback_by_default_and_labelled_fallback(tmp_path):
    s = make_settings(tmp_path, UPSTOX_ACCESS_TOKEN=None)
    with pytest.raises(UpstoxAuthError):
        make_provider(s).get_snapshot()                       # live mode never silently shows mock data
    fp = make_provider(make_settings(tmp_path, UPSTOX_ACCESS_TOKEN=None, UPSTOX_FALLBACK_TO_MOCK=True))
    snap = fp.get_snapshot()
    assert snap.source == "mock_fallback" and snap.meta["market_status"] == "fallback"
    assert snap.meta["data_label"].startswith("MOCK FALLBACK") and "no Upstox access token" in snap.meta["fallback_reason"]
    assert fp.status()["fallback_active"] is True


def test_api_reports_data_source_and_fallback(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as main
    from app.service import SignalService
    s = make_settings(tmp_path, UPSTOX_ACCESS_TOKEN=None, UPSTOX_FALLBACK_TO_MOCK=True, REFRESH_ON_STARTUP=False)
    svc = SignalService(s)
    with TestClient(main.app) as client:
        main.app.state.svc = svc
        svc.refresh()
        h = client.get("/health").json()
        assert h["status"] == "degraded" and h["data_provider"] == "upstox"
        assert h["data_source"]["source"] == "mock_fallback" and h["data_source"]["is_mock"] is True
        assert h["provider_status"]["fallback_active"] is True
        r = client.get("/stocks").json()
        assert r["data_source"]["label"].startswith("MOCK FALLBACK")
        assert TOKEN not in json.dumps(h)


def test_api_live_upstox_shape(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as main
    from app.service import SignalService
    p, _ = make_provider_for(tmp_path, fail={"intraday/NSE_EQ|INE467B01029": 500})
    svc = SignalService(make_settings(tmp_path), provider=p)
    with TestClient(main.app) as client:
        main.app.state.svc = svc
        svc.refresh()
        h = client.get("/health").json()
        assert h["data_source"]["source"] == "upstox" and h["data_source"]["is_mock"] is False
        assert h["data_source"]["market_status"] == "live" and "TCS" in h["symbol_errors"]
        assert h["provider_status"]["token_source"] == "env:UPSTOX_ACCESS_TOKEN"
        assert TOKEN not in json.dumps(h)
        r = client.get("/stocks").json()
        assert [x["symbol"] for x in r["stocks"]] == ["RELIANCE"] and r["stocks"][0]["live"]["ltp"] == 1500.0
        d = client.get("/stocks/RELIANCE").json()
        assert any("OI baseline" in n for n in d["data_notes"])


# ------------------------------------------------------------------ token handling
def test_token_file_expiry_and_permissions(tmp_path, caplog):
    f = tmp_path / "t.json"
    issued = datetime(2026, 11, 25, 8, 0, tzinfo=IST)
    exp = save_token(f, "secret-abc", issued)
    assert exp == datetime(2026, 11, 26, 3, 30, tzinfo=IST)
    assert token_expiry(datetime(2026, 11, 25, 2, 0, tzinfo=IST)) == datetime(2026, 11, 25, 3, 30, tzinfo=IST)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    s = Settings(_env_file=None, UPSTOX_TOKEN_FILE=f)
    assert resolve_token(s, issued)[0] == "secret-abc"
    with pytest.raises(UpstoxAuthError, match="expired"):
        resolve_token(s, datetime(2026, 11, 26, 4, 0, tzinfo=IST))
    assert "secret-abc" not in json.dumps({k: v for k, v in json.loads(f.read_text()).items() if k != "access_token"})


def test_secrets_never_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    p, _ = make_provider_for(tmp_path, fail={"/v2/option/chain": 503})
    p.get_snapshot()
    assert TOKEN not in caplog.text


def test_websocket_feed_parsing():
    pb = pytest.importorskip("upstox_client.feeder.proto.MarketDataFeedV3_pb2")
    from app.providers.upstox_stream import UpstoxLiveFeed
    msg = pb.FeedResponse()
    msg.type = 1
    f = msg.feeds["NSE_EQ|INE002A01018"]
    f.fullFeed.marketFF.ltpc.ltp = 1501.5
    f.fullFeed.marketFF.ltpc.cp = 1490.0
    f.fullFeed.marketFF.oi = 0
    f.fullFeed.marketFF.iv = 0.25
    f.fullFeed.marketFF.optionGreeks.delta = 0.5
    g = msg.feeds["NSE_FO|1"]
    g.firstLevelWithGreeks.ltpc.ltp = 12.5
    g.firstLevelWithGreeks.optionGreeks.delta = -0.4
    g.firstLevelWithGreeks.oi = 1000
    feed = UpstoxLiveFeed(lambda: "wss://x", {"full": ["NSE_EQ|INE002A01018"]})
    feed.handle_binary(msg.SerializeToString())
    t = feed.snapshot()
    assert t["NSE_EQ|INE002A01018"]["ltp"] == 1501.5 and t["NSE_EQ|INE002A01018"]["greeks"]["delta"] == 0.5
    assert t["NSE_FO|1"]["ltp"] == 12.5 and t["NSE_FO|1"]["oi"] == 1000 and t["NSE_FO|1"]["greeks"]["delta"] == -0.4


def test_websocket_feed_subscribes_with_binary_frames():
    pb = pytest.importorskip("upstox_client.feeder.proto.MarketDataFeedV3_pb2")
    from app.providers.upstox_stream import UpstoxLiveFeed
    msg = pb.FeedResponse()
    msg.feeds["NSE_EQ|INE002A01018"].ltpc.ltp = 1499.0
    sent, urls = [], []

    class WS:
        def __init__(self):
            self.n = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def send(self, b):
            sent.append(b)

        def recv(self, timeout=None):
            self.n += 1
            if self.n == 1:
                return msg.SerializeToString()
            feed.stop()
            raise TimeoutError

    def connect(url, **kw):
        urls.append(url)
        return WS()

    feed = UpstoxLiveFeed(lambda: "wss://feed.example/one-time", {"ltpc": ["NSE_EQ|INE002A01018"],
                                                                   "option_greeks": ["NSE_FO|1"]}, connect=connect)
    feed._run()
    assert urls == ["wss://feed.example/one-time"]
    assert all(isinstance(b, bytes) for b in sent) and {json.loads(b)["data"]["mode"] for b in sent} == {"ltpc", "option_greeks"}
    assert feed.snapshot()["NSE_EQ|INE002A01018"]["ltp"] == 1499.0 and feed.state == "stopped"
