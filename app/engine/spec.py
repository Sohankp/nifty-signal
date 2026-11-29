"""Loads nifty50_strategy_spec.json and exposes typed accessors. All thresholds the engine uses are
read from here (strategy `params`, `bias_layer.params`, `entry_layer.params`)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List


@dataclass
class StrategySpec:
    id: str
    name: str
    layer: str
    params: Dict[str, Any]
    reason: Dict[str, str]
    raw: Dict[str, Any]


@dataclass
class Spec:
    raw: Dict[str, Any]
    strategies: Dict[str, StrategySpec]
    order: List[str]
    bias: Dict[str, Any]
    entry: Dict[str, Any]
    entry_triggers: List[str]

    def strategy(self, sid: str) -> StrategySpec:
        return self.strategies[sid]


def load_spec(path: str | Path) -> Spec:
    raw = json.loads(Path(path).read_text())
    strategies, order = {}, []
    for s in raw["strategies"]:
        if "params" not in s:
            raise ValueError(f"strategy {s['id']} has no machine-readable 'params' block")
        strategies[s["id"]] = StrategySpec(s["id"], s["name"], s["layer"], s["params"], s["reason"], s)
        order.append(s["id"])
    return Spec(raw=raw, strategies=strategies, order=order, bias=raw["bias_layer"]["params"],
                entry=raw["entry_layer"]["params"], entry_triggers=raw["entry_layer"]["entry_triggers"])
