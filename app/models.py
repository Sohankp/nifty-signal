"""Pydantic response models."""
from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

State = Literal["Bullish", "Bearish", "Neutral", "NA"]
Direction = Literal["Bullish", "Bearish"]
Color = Literal["GREEN", "RED", "GREY"]


class StrategySignal(BaseModel):
    id: str
    name: str
    layer: Literal["Bias", "Entry", "Both"]
    state: State
    reason: str
    trigger: Optional[Direction] = None          # set only for Entry/Both strategies that fired
    trigger_bars_ago: Optional[int] = None       # 0 = the last closed 5m bar
    values: Dict[str, Any] = Field(default_factory=dict)


class BiasSummary(BaseModel):
    color: Color
    bullish: int
    bearish: int
    neutral: int
    na: int
    active: int
    fired: int = 0                               # bullish + bearish (denominator in fired_only mode)
    label: str                                   # e.g. "11/14 bull, 1 bear"


class GateCheck(BaseModel):
    name: str
    passed: bool
    detail: str


class ContractPick(BaseModel):
    side: Literal["CALL", "PUT"]
    structure: Literal["SINGLE_LEG", "SPREAD"]
    expiry: date
    dte: int
    buy_strike: float
    sell_strike: Optional[float] = None
    premium: float
    spread_pct: float
    oi: int
    volume: int


class EntryDecision(BaseModel):
    possible: bool
    side: Optional[Literal["CALL", "PUT"]] = None
    structure: Optional[Literal["SINGLE_LEG", "SPREAD"]] = None
    fired_triggers: List[str] = Field(default_factory=list)
    blocked_by: List[str] = Field(default_factory=list)
    checks: List[GateCheck] = Field(default_factory=list)
    contract: Optional[ContractPick] = None


class RelStrength(BaseModel):
    """Display-only: stock day-change minus Nifty day-change. Does not affect strategy votes."""
    rs_pct: Optional[float] = None
    stock_chg_pct: Optional[float] = None
    nifty_chg_pct: Optional[float] = None
    label: Optional[Literal["Outperforming", "Underperforming", "In line"]] = None
    vs: str = "Nifty"                            # "Nifty 50 index" or "Nifty (futures series)"


class HistorySnapshot(BaseModel):
    ts: datetime                                 # when this evaluation was recorded (IST)
    as_of: datetime                              # close time of the last closed 5m bar (dedupe key)
    color: Color
    bullish_count: int
    bearish_count: int
    neutral_count: int
    na_count: int = 0
    entry: Optional[Literal["CALL ENTRY", "PUT ENTRY"]] = None
    note: str = ""
    bullish: List[str] = Field(default_factory=list)   # strategy ids
    bearish: List[str] = Field(default_factory=list)
    names: Dict[str, str] = Field(default_factory=dict)  # id -> display name, for the expand view


class StockSummary(BaseModel):
    symbol: str
    sector: str
    ltp: float                                   # close of the last CLOSED 5m candle (what the strategies use)
    change_pct: float
    color: Color
    bias: BiasSummary
    entry_possible: bool
    entry_side: Optional[Literal["CALL", "PUT"]] = None
    live: Optional[Dict[str, Any]] = None        # optional live quote (REST LTP / WebSocket tick), display only
    rs: Optional[RelStrength] = None             # display metric; omitted / null when RS_ENABLED=false
    trend: Optional[List[str]] = None            # last N colours, oldest first (from signal history)


class StockDetail(StockSummary):
    as_of: datetime
    iv_rank: Optional[float] = None
    iv_rank_is_proxy: bool = False
    nifty_state: State
    entry: EntryDecision
    strategies: List[StrategySignal]
    data_notes: List[str] = Field(default_factory=list)   # partial-data warnings (missing futures/chain, OI baseline)
    history: List[HistorySnapshot] = Field(default_factory=list)  # newest first; empty when HISTORY_ENABLED=false


class ColorRuleInfo(BaseModel):
    preset: str
    majority_pct: float
    max_opposite_pct: float
    min_active: int
    denominator: Literal["all_active", "fired_only"]
    min_fired: int
    follows_color: bool = False
    label: str


class RuleInfo(BaseModel):
    color: ColorRuleInfo
    entry_bias: ColorRuleInfo
    label: str                                   # same as color.label, for the UI header


class DataSourceInfo(BaseModel):
    provider: str                                # configured: mock | upstox
    source: Optional[str] = None                 # what produced the cached data: mock | upstox | mock_fallback
    label: Optional[str] = None                  # human label for the UI header
    market_status: Optional[str] = None          # live | closed | last_session | simulated | fallback
    session_date: Optional[str] = None
    is_mock: bool = True
    fallback_reason: Optional[str] = None


class StocksResponse(BaseModel):
    as_of: Optional[datetime]
    data_mode: str
    refreshed_at: Optional[datetime]
    disclaimer: str
    stocks: List[StockSummary]
    rule: Optional[RuleInfo] = None
    data_source: Optional[DataSourceInfo] = None
    symbol_errors: Dict[str, str] = Field(default_factory=dict)


class HealthResponse(BaseModel):
    status: str
    data_mode: str
    last_refresh: Optional[datetime]
    last_error: Optional[str]
    stocks_cached: int
    background_refresh: bool
    refresh_seconds: int
    rule: Optional[RuleInfo] = None
    data_provider: Optional[str] = None
    data_source: Optional[DataSourceInfo] = None
    provider_status: Dict[str, Any] = Field(default_factory=dict)
    symbol_errors: Dict[str, str] = Field(default_factory=dict)
    last_error_at: Optional[datetime] = None
    journal_enabled: bool = False


class HistoryResponse(BaseModel):
    symbol: str
    history: List[HistorySnapshot]
