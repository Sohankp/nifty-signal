"""Evaluate a MarketSnapshot for every symbol: strategies -> bias -> entry decision."""
from __future__ import annotations

import logging
import math
from typing import Dict, List

from ..models import StockDetail, StrategySignal
from ..providers.base import MarketSnapshot
from .aggregate import PaperLedger, bias_summary, entry_decision
from .color_rule import ColorRule, resolve_rules
from .context import InstrumentCtx
from .spec import Spec
from .strategies import NA, REGISTRY, Eval, MarketCtx

log = logging.getLogger(__name__)


def nifty_state(n: InstrumentCtx) -> str:
    """Nifty bias used by the 'Nifty not against' gate: future above VWAP and 15m EMA21 > EMA50 => Bullish."""
    last = n.last
    k = n.k15()
    e21, e50 = n.ind("15", "ema", 21).iloc[k], n.ind("15", "ema", 50).iloc[k]
    if last["close"] > last["vwap"] and e21 > e50:
        return "Bullish"
    if last["close"] < last["vwap"] and e21 < e50:
        return "Bearish"
    return "Neutral"


def _clean(v):
    if isinstance(v, float) and math.isnan(v):
        return None
    if hasattr(v, "item"):
        return v.item()
    return v


def evaluate_snapshot(snap: MarketSnapshot, spec: Spec, ledger: PaperLedger | None = None,
                      color_rule: ColorRule | None = None,
                      entry_bias_rule: ColorRule | None = None, *,
                      require_liquid_contract: bool = True) -> Dict[str, StockDetail]:
    ledger = ledger or PaperLedger()
    if color_rule is None or entry_bias_rule is None:
        cr, er = resolve_rules()
        color_rule = color_rule or cr
        entry_bias_rule = entry_bias_rule or er
    nctx = InstrumentCtx(snap.nifty.intraday, snap.nifty.daily, snap.session_date, snap.as_of, snap.nifty.has_volume)
    nstate = nifty_state(nctx)
    sec_ctx = {k: InstrumentCtx(v.intraday, v.daily, snap.session_date, snap.as_of, v.has_volume) for k, v in snap.sectors.items()}
    lookback = spec.entry["trigger_lookback_bars_5m"]
    out: Dict[str, StockDetail] = {}
    for sym, sd in snap.symbols.items():
        try:
            out[sym] = _evaluate_symbol(sym, sd, snap, spec, nctx, sec_ctx, nstate, lookback, ledger,
                                        color_rule, entry_bias_rule, require_liquid_contract)
        except Exception as exc:  # bad/short data for one symbol must not kill the refresh
            log.exception("evaluation failed for %s", sym)
            snap.errors[sym] = f"evaluation failed: {type(exc).__name__}: {exc}"
    return out


def _evaluate_symbol(sym, sd, snap, spec, nctx, sec_ctx, nstate, lookback, ledger, color_rule, entry_bias_rule,
                     require_liquid_contract=True):
    c = InstrumentCtx(sd.intraday, sd.daily, snap.session_date, snap.as_of, True)
    m = MarketCtx(snap=snap, sym=sd, nifty=nctx, sector=sec_ctx.get(sd.sector_index or ""), lookback=lookback)
    signals: List[StrategySignal] = []
    walls = None
    for sid in spec.order:
        sp = spec.strategy(sid)
        try:
            ev: Eval = REGISTRY[sid](sp, c, m)
        except Exception as exc:  # one broken strategy must not kill the refresh
            log.exception("strategy %s failed for %s", sid, sym)
            ev = Eval(NA, f"Error: {type(exc).__name__}: {exc}")
        if sid == "option_chain_walls_pcr" and "support_wall" in ev.values:
            walls = ev.values
        trig = ev.trigger if sp.layer in ("Entry", "Both") else None
        signals.append(StrategySignal(id=sid, name=sp.name, layer=sp.layer, state=ev.state, reason=ev.reason,
                                      trigger=trig, trigger_bars_ago=ev.trigger_bars_ago if trig else None,
                                      values={k: _clean(v) for k, v in ev.values.items()}))
    bias = bias_summary(signals, color_rule)
    entry = entry_decision(sym, signals, bias, c, snap, spec, nstate, ledger, walls, entry_bias_rule,
                           require_liquid_contract=require_liquid_contract)
    last = c.last
    prev_close = float(c.daily["close"].iloc[-1])
    return StockDetail(symbol=sym, sector=sd.sector, ltp=round(float(last["close"]), 2),
                           change_pct=round((float(last["close"]) / prev_close - 1) * 100, 2), color=bias.color,
                           bias=bias, entry_possible=entry.possible, entry_side=entry.side if entry.possible else None,
                           as_of=snap.as_of, iv_rank=None if sd.iv_rank is None else round(sd.iv_rank, 1),
                           iv_rank_is_proxy=sd.iv_rank_is_proxy, nifty_state=nstate, entry=entry, strategies=signals,
                           live=sd.live, data_notes=list(snap.warnings.get(sym, [])) + [
                               f"{e.isoformat()}: {ch.baseline_note}" for e, ch in sorted(sd.chains.items()) if ch.baseline_note])
