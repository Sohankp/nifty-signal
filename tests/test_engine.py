import copy

from app.engine.aggregate import PaperLedger, bias_summary, entry_decision
from app.engine.color_rule import STRICT_RULE
from app.engine.context import InstrumentCtx
from app.engine.runner import evaluate_snapshot
from app.engine.strategies import REGISTRY
from app.models import StrategySignal


def _sig(i, state, layer="Bias", trigger=None, ago=None):
    return StrategySignal(id=f"s{i}", name=f"s{i}", layer=layer, state=state, reason="x", trigger=trigger,
                          trigger_bars_ago=ago)


def test_spec_has_14_strategies_with_params(spec):
    assert len(spec.order) == 14
    assert set(spec.order) == set(REGISTRY)
    assert all("window" in spec.strategy(s).params for s in spec.order)
    assert spec.bias["min_active"] == 9 and spec.bias["green_bull_pct"] == 0.70


def test_bias_colour_rules(spec):
    # Original strict rule (70% of active, default of bias_summary).
    green = [_sig(i, "Bullish") for i in range(10)] + [_sig(10, "Bearish")] + [_sig(i, "Neutral") for i in range(11, 14)]
    assert bias_summary(green, STRICT_RULE).color == "GREEN"            # 10/14 = 71% bull, 1/14 = 7% bear
    red = [_sig(i, "Bearish") for i in range(10)] + [_sig(i, "Neutral") for i in range(10, 14)]
    assert bias_summary(red, STRICT_RULE).color == "RED"
    two_bear = [_sig(i, "Bullish") for i in range(10)] + [_sig(i, "Bearish") for i in range(10, 12)] + [_sig(i, "Neutral") for i in range(12, 14)]
    assert bias_summary(two_bear, STRICT_RULE).color == "GREY"          # 2/14 = 14% bearish > 10%
    thin = [_sig(i, "Bullish") for i in range(8)] + [_sig(i, "NA") for i in range(8, 14)]
    b = bias_summary(thin, STRICT_RULE)
    assert b.active == 8 and b.na == 6 and b.color == "GREY"     # fewer than 9 active


def test_every_strategy_returns_valid_state(snapshot, spec):
    res = evaluate_snapshot(snapshot, spec)
    assert len(res) == 50
    for d in res.values():
        assert len(d.strategies) == 14
        for s in d.strategies:
            assert s.state in {"Bullish", "Bearish", "Neutral", "NA"}
            assert s.reason and "Error" not in s.reason, (d.symbol, s.id, s.reason)
            assert "{" not in s.reason, (s.id, s.reason)       # all placeholders filled
            if s.trigger:
                assert s.layer in ("Entry", "Both") and 0 <= s.trigger_bars_ago < 3


def test_missing_oi_and_chain_give_na(snapshot, spec):
    snap = copy.copy(snapshot)
    snap.symbols = dict(snapshot.symbols)
    sd = copy.copy(snap.symbols["RELIANCE"])
    sd.fut, sd.chains = None, {}
    snap.symbols = {"RELIANCE": sd}
    d = evaluate_snapshot(snap, spec)["RELIANCE"]
    by = {s.id: s for s in d.strategies}
    for sid in ("oi_buildup_futures", "option_chain_walls_pcr"):
        assert by[sid].state == "NA" and "Data missing" in by[sid].reason


def test_deterministic(settings, spec):
    from app.providers.mock import MockProvider
    a = evaluate_snapshot(MockProvider(settings).get_snapshot(), spec)["TCS"]
    b = evaluate_snapshot(MockProvider(settings).get_snapshot(), spec)["TCS"]
    assert a.model_dump() == b.model_dump()


def _forced_entry(snapshot, spec, sym, when_ok=True):
    snap = copy.copy(snapshot)
    snap.vix, snap.results_calendar, snap.ban_list = None, {}, set()
    sd = copy.copy(snap.symbols[sym])
    sd.iv_rank = 30.0
    snap.symbols = dict(snap.symbols)
    snap.symbols[sym] = sd
    c = InstrumentCtx(sd.intraday, sd.daily, snap.session_date, snap.as_of)
    c.df5.loc[c.i, "rvol"] = 2.0
    c.df5.loc[c.i, "body"] = 0.8
    sigs = ([_sig(i, "Bullish") for i in range(8)]
            + [StrategySignal(id="orb30_filtered", name="orb", layer="Both", state="Bullish", reason="x", trigger="Bullish", trigger_bars_ago=0),
               StrategySignal(id="fvg_pullback", name="fvg", layer="Entry", state="Bullish", reason="x", trigger="Bullish", trigger_bars_ago=1)]
            + [_sig(i, "Neutral") for i in range(10, 14)])
    bias = bias_summary(sigs, STRICT_RULE)
    return entry_decision(sym, sigs, bias, c, snap, spec, "Bullish", PaperLedger(), None)


def test_entry_possible_when_all_gates_pass(snapshot, spec):
    decisions = [_forced_entry(snapshot, spec, s) for s in ("RELIANCE", "INFY", "HDFCBANK", "ITC", "TCS")]
    ok = [d for d in decisions if d.possible]
    assert ok, [d.blocked_by for d in decisions]
    d = ok[0]
    assert d.side == "CALL" and d.structure == "SINGLE_LEG" and d.contract and d.contract.dte >= 7
    assert set(d.fired_triggers) == {"orb30_filtered", "fvg_pullback"}


def test_entry_blocked_by_one_trigger_and_results(snapshot, spec):
    snap = copy.copy(snapshot)
    snap.results_calendar = {"RELIANCE": snapshot.session_date}
    sd = snap.symbols["RELIANCE"]
    c = InstrumentCtx(sd.intraday, sd.daily, snap.session_date, snap.as_of)
    sigs = [_sig(i, "Bullish") for i in range(10)] + [
        StrategySignal(id="orb30_filtered", name="orb", layer="Both", state="Bullish", reason="x", trigger="Bullish", trigger_bars_ago=0)
    ] + [_sig(i, "Neutral") for i in range(11, 14)]
    d = entry_decision("RELIANCE", sigs, bias_summary(sigs, STRICT_RULE), c, snap, spec, "Bullish", PaperLedger(), None)
    assert not d.possible
    names = {b.split(":")[0] for b in d.blocked_by}
    assert ">= 2 entry triggers" in names and "no results today/tomorrow/after" in names
