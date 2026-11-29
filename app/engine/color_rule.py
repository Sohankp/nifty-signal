"""Dashboard colour and entry-bias rules.

Presets
- strict:    the original rule — ≥70% of *active* (non-NA) strategies, ≤10% opposite, ≥9 active.
- balanced:  the new defaults — ≥60% of *fired* (Bullish+Bearish) strategies, ≤10% opposite,
             ≥5 fired and ≥9 active. Neutrals are excluded from the majority denominator.

Individual COLOR_* / ENTRY_BIAS_* settings override the chosen preset. Entry Possible uses a
separate rule (ENTRY_BIAS_*, default strict) so loosening the dashboard colour does not loosen
the decisive-bias gate. Set ENTRY_BIAS_PRESET=follow_color to reuse the dashboard colour.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping, Optional

Denominator = Literal["all_active", "fired_only"]
PresetName = Literal["strict", "balanced"]

PRESETS: dict[str, dict[str, Any]] = {
    "strict": {
        "majority_pct": 0.70,
        "max_opposite_pct": 0.10,
        "min_active": 9,
        "denominator": "all_active",
        "min_fired": 5,
    },
    "balanced": {
        "majority_pct": 0.60,
        "max_opposite_pct": 0.10,
        "min_active": 9,
        "denominator": "fired_only",
        "min_fired": 5,
    },
}

STRICT = "strict"
BALANCED = "balanced"


def as_pct(value: Optional[float]) -> Optional[float]:
    """Accept 60 or 0.60. None stays None."""
    if value is None:
        return None
    v = float(value)
    return v / 100.0 if v > 1.0 else v


@dataclass(frozen=True)
class ColorRule:
    preset: str
    majority_pct: float
    max_opposite_pct: float
    min_active: int
    denominator: str
    min_fired: int
    follows_color: bool = False

    def describe(self, kind: str = "Color rule") -> str:
        if self.follows_color:
            return "Entry bias follows the dashboard colour rule"
        maj = f"{self.majority_pct * 100:.0f}"
        opp = f"{self.max_opposite_pct * 100:.0f}"
        if self.denominator == "fired_only":
            return (
                f"{kind}: ≥{maj}% of fired strategies "
                f"(min {self.min_fired} fired, min {self.min_active} active), ≤{opp}% opposite"
            )
        return (
            f"{kind}: ≥{maj}% of active strategies "
            f"(min {self.min_active} active), ≤{opp}% opposite"
        )

    @property
    def label(self) -> str:
        return self.describe("Color rule")

    def to_dict(self, kind: str = "Color rule") -> dict[str, Any]:
        return {
            "preset": self.preset,
            "majority_pct": self.majority_pct,
            "max_opposite_pct": self.max_opposite_pct,
            "min_active": self.min_active,
            "denominator": self.denominator,
            "min_fired": self.min_fired,
            "follows_color": self.follows_color,
            "label": self.describe(kind),
        }


# Canonical originals, used by tests and as Entry Possible's default.
STRICT_RULE = ColorRule(preset="strict", **PRESETS["strict"])
BALANCED_RULE = ColorRule(preset="balanced", **PRESETS["balanced"])


def _pick(overrides: Mapping[str, Any], key: str, default):
    v = overrides.get(key, None)
    return default if v is None else v


def build_rule(preset: str, overrides: Optional[Mapping[str, Any]] = None, *, follows_color: bool = False) -> ColorRule:
    if preset not in PRESETS:
        raise ValueError(f"Unknown colour preset {preset!r}; use 'strict' or 'balanced'")
    base = PRESETS[preset]
    o = overrides or {}
    denom = _pick(o, "denominator", base["denominator"])
    if denom not in ("all_active", "fired_only"):
        raise ValueError(f"Unknown denominator {denom!r}; use 'all_active' or 'fired_only'")
    return ColorRule(
        preset=preset if not follows_color else "follow_color",
        majority_pct=float(_pick(o, "majority_pct", base["majority_pct"])),
        max_opposite_pct=float(_pick(o, "max_opposite_pct", base["max_opposite_pct"])),
        min_active=int(_pick(o, "min_active", base["min_active"])),
        denominator=denom,
        min_fired=int(_pick(o, "min_fired", base["min_fired"])),
        follows_color=follows_color,
    )


def rule_from_settings(settings, prefix: str = "COLOR") -> ColorRule:
    """prefix is COLOR or ENTRY_BIAS. ENTRY_BIAS_PRESET may also be 'follow_color'."""
    preset = getattr(settings, f"{prefix}_PRESET")
    if prefix == "ENTRY_BIAS" and preset == "follow_color":
        # The actual numbers are filled in later from the dashboard rule.
        return ColorRule(preset="follow_color", **PRESETS["strict"], follows_color=True)
    overrides = {
        "majority_pct": as_pct(getattr(settings, f"{prefix}_MAJORITY_PCT")),
        "max_opposite_pct": as_pct(getattr(settings, f"{prefix}_MAX_OPPOSITE_PCT")),
        "min_active": getattr(settings, f"{prefix}_MIN_ACTIVE"),
        "denominator": getattr(settings, f"{prefix}_DENOMINATOR"),
        "min_fired": getattr(settings, f"{prefix}_MIN_FIRED"),
    }
    return build_rule(preset, overrides)


def resolve_rules(settings=None) -> tuple[ColorRule, ColorRule]:
    if settings is None:
        from ..config import get_settings
        settings = get_settings()
    color = rule_from_settings(settings, "COLOR")
    entry = rule_from_settings(settings, "ENTRY_BIAS")
    if entry.follows_color:
        entry = ColorRule(
            preset="follow_color",
            majority_pct=color.majority_pct,
            max_opposite_pct=color.max_opposite_pct,
            min_active=color.min_active,
            denominator=color.denominator,
            min_fired=color.min_fired,
            follows_color=True,
        )
    return color, entry


def apply_color(bullish: int, bearish: int, neutral: int, rule: ColorRule) -> str:
    """GREEN / RED / GREY. NA counts are already excluded from these three."""
    active = bullish + bearish + neutral
    fired = bullish + bearish
    if rule.denominator == "fired_only":
        if fired < rule.min_fired or active < rule.min_active or fired == 0:
            return "GREY"
        denom = fired
    else:
        if active < rule.min_active or active == 0:
            return "GREY"
        denom = active
    if bullish / denom >= rule.majority_pct and bearish / denom <= rule.max_opposite_pct:
        return "GREEN"
    if bearish / denom >= rule.majority_pct and bullish / denom <= rule.max_opposite_pct:
        return "RED"
    return "GREY"


def rule_payload(color: ColorRule, entry: ColorRule) -> dict[str, Any]:
    return {
        "color": color.to_dict("Color rule"),
        "entry_bias": entry.to_dict("Entry bias"),
        "label": color.describe("Color rule"),
    }
