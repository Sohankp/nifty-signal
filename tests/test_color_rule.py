"""Colour presets, denominator modes, and the independent entry-bias gate."""
from app.config import Settings
from app.engine.aggregate import PaperLedger, bias_summary, entry_decision
from app.engine.color_rule import (BALANCED_RULE, STRICT_RULE, build_rule,
                                   resolve_rules, rule_from_settings)
from app.engine.context import InstrumentCtx
from app.models import StrategySignal


def _sigs(bull, bear, neu, na=0):
    out, i = [], 0
    for n, st in ((bull, "Bullish"), (bear, "Bearish"), (neu, "Neutral"), (na, "NA")):
        for _ in range(n):
            out.append(StrategySignal(id=f"s{i}", name=f"s{i}", layer="Bias", state=st, reason="x"))
            i += 1
    return out


def test_strict_preset_is_original_rule():
    # 10/14 bull, 1 bear, 3 neutral: 71% / 7% with 14 active → GREEN (original)
    b = bias_summary(_sigs(10, 1, 3), STRICT_RULE)
    assert b.color == "GREEN" and b.fired == 11 and b.active == 14
    # 2/14 bear is 14% opposite → GREY
    assert bias_summary(_sigs(10, 2, 2), STRICT_RULE).color == "GREY"
    # 8 active < 9 → GREY even if all bullish
    assert bias_summary(_sigs(8, 0, 0, na=6), STRICT_RULE).color == "GREY"
    # 10 bear, 4 neutral → RED
    assert bias_summary(_sigs(0, 10, 4), STRICT_RULE).color == "RED"


def test_balanced_and_fired_only_ignore_neutrals():
    # 6 bull, 0 bear, 8 neutral: 6/14 = 43% under strict, 6/6 = 100% under fired_only
    assert bias_summary(_sigs(6, 0, 8), STRICT_RULE).color == "GREY"
    b = bias_summary(_sigs(6, 0, 8), BALANCED_RULE)
    assert b.color == "GREEN" and b.fired == 6 and b.active == 14
    # 3 of 3 fired is blocked by min_fired=5
    assert bias_summary(_sigs(3, 0, 11), BALANCED_RULE).color == "GREY"
    # 6 bull + 1 bear of 7 fired: 1/7 ≈ 14% opposite → GREY
    assert bias_summary(_sigs(6, 1, 7), BALANCED_RULE).color == "GREY"
    # 9 bull + 1 bear of 10 fired: 90% / 10% → GREEN; same book is GREY under strict (9/14 < 70%)
    assert bias_summary(_sigs(9, 1, 4), BALANCED_RULE).color == "GREEN"
    assert bias_summary(_sigs(9, 1, 4), STRICT_RULE).color == "GREY"


def test_preset_overrides_and_percent_forms():
    s = Settings(COLOR_PRESET="strict", COLOR_MAJORITY_PCT=65, COLOR_DENOMINATOR="fired_only", COLOR_MIN_FIRED=4)
    rule = rule_from_settings(s, "COLOR")
    assert rule.preset == "strict"  # name stays, fields are overridden
    assert rule.majority_pct == 0.65 and rule.denominator == "fired_only" and rule.min_fired == 4
    assert rule.min_active == 9 and rule.max_opposite_pct == 0.10
    # 0.60 form is also accepted
    s2 = Settings(COLOR_PRESET="balanced", COLOR_MAJORITY_PCT=0.6)
    assert rule_from_settings(s2, "COLOR").majority_pct == 0.60
    # default preset is balanced / fired_only / 60%
    d = resolve_rules(Settings())[0]
    assert d.preset == "balanced" and d.denominator == "fired_only" and d.majority_pct == 0.60


def test_entry_bias_stays_strict_when_dashboard_is_balanced(snapshot, spec):
    """A stock that is only GREEN under fired_only must not pass Entry Possible's decisive-bias gate."""
    sigs = _sigs(6, 0, 8)
    dash = bias_summary(sigs, BALANCED_RULE)
    assert dash.color == "GREEN"
    sd = snapshot.symbols["RELIANCE"]
    c = InstrumentCtx(sd.intraday, sd.daily, snapshot.session_date, snapshot.as_of)
    d = entry_decision("RELIANCE", sigs, dash, c, snapshot, spec, "Bullish", PaperLedger(), None, STRICT_RULE)
    assert not d.possible
    assert any(x.startswith("decisive bias") for x in d.blocked_by)
    # follow_color would inherit the looser dashboard colour
    from app.engine.color_rule import ColorRule
    follow = ColorRule(preset="follow_color", majority_pct=BALANCED_RULE.majority_pct,
                       max_opposite_pct=BALANCED_RULE.max_opposite_pct, min_active=BALANCED_RULE.min_active,
                       denominator=BALANCED_RULE.denominator, min_fired=BALANCED_RULE.min_fired, follows_color=True)
    d2 = entry_decision("RELIANCE", sigs, dash, c, snapshot, spec, "Bullish", PaperLedger(), None, follow)
    # still blocked (no entry triggers / weak candle), but decisive bias itself must pass
    names = {b.split(":")[0] for b in d2.blocked_by}
    assert "decisive bias" not in names
