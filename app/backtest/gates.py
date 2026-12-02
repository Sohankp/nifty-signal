"""Map Entry Possible checks to a stable funnel. Does not change the gate itself."""
from __future__ import annotations

from typing import Dict, Iterable, List, Sequence, Tuple


# Order matches entry_decision. "contract" is last and, in the backtest, always passed
# (the check is skipped). Live evaluation still requires a liquid contract.
FUNNEL_ORDER: Tuple[str, ...] = (
    "bias", "ban", "results", "limits", "loss", "time", "nifty", "vix",
    "triggers", "candle", "iv", "contract",
)

FUNNEL_LABELS: Dict[str, str] = {
    "bias": "entry bias",
    "ban": "not in F&O ban",
    "results": "no results block",
    "limits": "daily limits",
    "loss": "loss limit",
    "time": "time window",
    "nifty": "Nifty not against",
    "vix": "no VIX spike",
    "triggers": "entry triggers",
    "candle": "trigger candle",
    "iv": "IV rank",
    "contract": "liquid contract",
}


def gate_key(name: str) -> str:
    """Short key for a GateCheck name. Unknown names fall through as themselves."""
    n = (name or "").lower()
    if n.startswith("decisive"):
        return "bias"
    if "ban" in n:
        return "ban"
    if n.startswith("no results"):
        return "results"
    if n.startswith("daily"):
        return "limits"
    if n.startswith("loss"):
        return "loss"
    if n.startswith("time"):
        return "time"
    if n.startswith("nifty"):
        return "nifty"
    if "vix" in n:
        return "vix"
    if "candle" in n:
        return "candle"
    if "trigger" in n:
        return "triggers"
    if n.startswith("iv"):
        return "iv"
    if "contract" in n or "liquid" in n:
        return "contract"
    return n.split()[0] if n else name


def classify_checks(checks: Sequence) -> Tuple[Dict[str, bool], str, str, bool]:
    """Return (flags, first_failed_key, first_failed_detail, except_triggers).

    ``except_triggers`` is true when the entry-bias rule passed and the only failed
    gate is the entry-trigger count. The candle, VIX, Nifty, time, and contract
    gates must already have passed (in the backtest the contract gate is a skip).
    """
    flags: Dict[str, bool] = {}
    first = ""
    detail = ""
    for cg in checks:
        key = gate_key(cg.name)
        flags[key] = bool(cg.passed)
        if not cg.passed and not first:
            first = key
            detail = cg.detail or ""
    failed = {k for k, ok in flags.items() if not ok}
    # Exactly one entry trigger, and it fired on this bar. The count gate needs two,
    # so it is the only failure. Candle strength passed, which requires a trigger on
    # this bar, so a zero-trigger bar cannot land here.
    except_triggers = bool(flags.get("bias")) and failed == {"triggers"}
    return flags, first, detail, except_triggers


def funnel_counts(bars: Iterable) -> List[Tuple[str, int, int, int]]:
    """(key, reached, passed, failed_here) for bars that passed the entry-bias rule.

    A bar reaches a stage when every earlier stage passed. ``failed_here`` counts
    bars whose first failure is that stage.
    """
    cohort = [b for b in bars if getattr(b, "entry_bias_passed", False)]
    rows: List[Tuple[str, int, int, int]] = []
    for i, key in enumerate(FUNNEL_ORDER):
        prior = FUNNEL_ORDER[:i]
        reached = passed = failed_here = 0
        for b in cohort:
            flags = getattr(b, "gates", {}) or {}
            if not all(flags.get(p, False) for p in prior):
                continue
            reached += 1
            if flags.get(key, False):
                passed += 1
            elif getattr(b, "first_failed_gate", "") == key:
                failed_here += 1
        rows.append((key, reached, passed, failed_here))
    return rows
