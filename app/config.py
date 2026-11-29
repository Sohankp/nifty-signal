"""Application settings (pydantic-settings). Values come from environment variables or a .env file
in the project root. See .env.example for what each one means and which ones you must fill in."""
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_DIR = Path(__file__).resolve().parent
PROJECT_DIR = APP_DIR.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(PROJECT_DIR / ".env"), env_file_encoding="utf-8", extra="ignore")

    # --- general ---
    # DATA_PROVIDER picks the data source. DATA_MODE is the older name and still works as an alias;
    # if both are set, DATA_PROVIDER wins. After validation both hold the same value.
    DATA_PROVIDER: Optional[Literal["mock", "upstox"]] = None
    DATA_MODE: Literal["mock", "upstox"] = "mock"
    TIMEZONE: str = "Asia/Kolkata"
    SPEC_PATH: Path = APP_DIR / "data" / "nifty50_strategy_spec.json"
    CONSTITUENTS_PATH: Path = APP_DIR / "data" / "nifty50_constituents.json"
    FRONTEND_DIR: Path = PROJECT_DIR / "frontend"

    # Comma-separated origins, or * for all. * is the default so the UI works when opened as a
    # file (Origin: null) or served from another port (python -m http.server). Tighten this
    # before exposing the app on a network. Credentials are not used.
    CORS_ORIGINS: str = "*"

    # --- refresh loop ---
    REFRESH_SECONDS: int = 150
    BACKGROUND_REFRESH: bool = True
    REFRESH_ON_STARTUP: bool = True

    # --- mock provider ---
    MOCK_SEED: int = 42
    # "auto": use the live clock while the NSE session is open, otherwise simulate up to MOCK_FALLBACK_TIME
    # on the most recent weekday. Or give a fixed HH:MM (e.g. "10:30") to always simulate that time.
    MOCK_SIM_TIME: str = "auto"
    MOCK_FALLBACK_TIME: str = "11:15"
    MOCK_PRIOR_SESSIONS: int = 12
    MOCK_DAILY_HISTORY: int = 260
    MOCK_TREND_DAY_PROB: float = 0.2   # share of stock-sessions given a strong one-way "story" move

    # --- Upstox (only used when DATA_PROVIDER=upstox). See .env.example and README. ---
    UPSTOX_API_KEY: Optional[str] = None
    UPSTOX_API_SECRET: Optional[str] = None
    UPSTOX_REDIRECT_URI: Optional[str] = None
    # Explicit token wins over the token file. Leave blank when you use scripts/upstox_login.py or
    # /auth/upstox/login, which write UPSTOX_TOKEN_FILE (re-read on every refresh, no restart needed).
    UPSTOX_ACCESS_TOKEN: Optional[str] = None
    UPSTOX_TOKEN_FILE: Path = PROJECT_DIR / "var" / "upstox_token.json"
    UPSTOX_BASE_URL: str = "https://api.upstox.com"
    # Live mode never shows mock data unless you opt in here; fallback data is labelled mock_fallback.
    UPSTOX_FALLBACK_TO_MOCK: bool = False
    UPSTOX_TIMEOUT_SECONDS: float = 10.0
    UPSTOX_MAX_RETRIES: int = 3                  # retries on 429 / 5xx / network errors
    UPSTOX_BACKOFF_BASE_SECONDS: float = 0.5     # exponential backoff base (Retry-After wins if sent)
    UPSTOX_MAX_CONCURRENCY: int = 8              # parallel HTTP requests
    # Client-side limits, applied per API group (docs: 50/s, 500/min, 2000/30min per API per user).
    UPSTOX_RATE_PER_SECOND: int = 20
    UPSTOX_RATE_PER_MINUTE: int = 400
    UPSTOX_RATE_PER_30MIN: int = 1800
    UPSTOX_RATE_MAX_WAIT_SECONDS: float = 30.0   # give up (per request) if the local budget needs a longer wait
    UPSTOX_INSTRUMENTS_URL: str = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
    UPSTOX_CACHE_DIR: Path = PROJECT_DIR / "var" / "upstox_cache"
    UPSTOX_INSTRUMENTS_REFRESH_AFTER: str = "06:00"   # IST; master is re-downloaded once per day after this
    UPSTOX_HISTORY_DAYS_5M: int = 28             # calendar days of prior 5m candles (API max: 1 month)
    UPSTOX_DAILY_HISTORY_DAYS: int = 400         # calendar days of daily candles (~270 sessions)
    UPSTOX_FETCH_FUTURES: bool = True
    UPSTOX_FETCH_OPTION_CHAIN: bool = True
    UPSTOX_OPTION_EXPIRIES: int = 2              # nearest N monthly stock-option expiries
    UPSTOX_CHAIN_REFRESH_SECONDS: int = 300      # re-fetch chains at most this often (rate budget)
    UPSTOX_IV_RANK_MIN_DAYS: int = 60            # stored ATM-IV days needed before a real IV Rank is shown
    UPSTOX_SYMBOLS: Optional[str] = None         # optional comma list to limit symbols (e.g. RELIANCE,TCS)
    # Optional live tick feed (Market Data Feed V3 WebSocket, protobuf). Display-only: live LTP/OI/IV/greeks
    # in the API/UI; strategies still use closed 5m REST candles. Needs `pip install upstox-python-sdk`
    # (only its protobuf module is used). Modes: ltpc | full | option_greeks | full_d30 (Upstox Plus).
    UPSTOX_WEBSOCKET_ENABLED: bool = False
    UPSTOX_WEBSOCKET_MODE: Literal["ltpc", "full", "option_greeks", "full_d30"] = "ltpc"
    UPSTOX_WEBSOCKET_OPTION_GREEKS: bool = False  # also stream ATM CE/PE of the near expiry (option_greeks mode)

    # --- dashboard colour rule ---
    # COLOR_PRESET picks the baseline; any COLOR_* value you set overrides that field only.
    #   strict    = original: ≥70% of active (non-NA) strategies, ≤10% opposite, ≥9 active
    #   balanced  = new default: ≥60% of fired (Bullish+Bearish) strategies, ≤10% opposite,
    #               ≥5 fired and ≥9 active (Neutrals stay out of the denominator)
    COLOR_PRESET: Literal["strict", "balanced"] = "balanced"
    COLOR_MAJORITY_PCT: Optional[float] = None       # 0.60 or 60; default comes from the preset
    COLOR_MAX_OPPOSITE_PCT: Optional[float] = None   # 0.10 or 10
    COLOR_MIN_ACTIVE: Optional[int] = None           # default 9
    COLOR_DENOMINATOR: Optional[Literal["all_active", "fired_only"]] = None
    COLOR_MIN_FIRED: Optional[int] = None            # used when denominator is fired_only; default 5

    # --- Entry Possible decisive-bias gate (independent of the dashboard colour) ---
    # Default 'strict' keeps the original 70%/all_active/9-active bar, so loosening COLOR_PRESET
    # does not open more option-buy entries. 'balanced' uses the balanced numbers; 'follow_color'
    # reuses whatever the dashboard colour rule is.
    ENTRY_BIAS_PRESET: Literal["strict", "balanced", "follow_color"] = "strict"
    ENTRY_BIAS_MAJORITY_PCT: Optional[float] = None
    ENTRY_BIAS_MAX_OPPOSITE_PCT: Optional[float] = None
    ENTRY_BIAS_MIN_ACTIVE: Optional[int] = None
    ENTRY_BIAS_DENOMINATOR: Optional[Literal["all_active", "fired_only"]] = None
    ENTRY_BIAS_MIN_FIRED: Optional[int] = None

    # --- signal history (per stock, last N evaluation snapshots) ---
    HISTORY_ENABLED: bool = True
    HISTORY_LENGTH: int = 6
    # Same last-closed 5m bar => update the existing row's timestamp instead of appending.
    HISTORY_DEDUPE_SAME_BAR: bool = True
    HISTORY_PERSIST: bool = False                # write var/signal_history.json after each refresh
    HISTORY_PERSIST_PATH: Path = PROJECT_DIR / "var" / "signal_history.json"

    # --- display-only relative strength vs Nifty (does not vote) ---
    RS_ENABLED: bool = True
    RS_THRESHOLD_PCT: float = 0.3                # |rs_pct| >= this => Outperforming / Underperforming

    # --- paper-trade journal (no real orders) ---
    JOURNAL_ENABLED: bool = True
    JOURNAL_FILE: Path = PROJECT_DIR / "var" / "journal.json"

    @field_validator(
        "COLOR_MAJORITY_PCT", "COLOR_MAX_OPPOSITE_PCT",
        "ENTRY_BIAS_MAJORITY_PCT", "ENTRY_BIAS_MAX_OPPOSITE_PCT",
        mode="before",
    )
    @classmethod
    def _empty_float(cls, v):
        return None if v == "" else v

    @field_validator(
        "COLOR_MIN_ACTIVE", "COLOR_MIN_FIRED",
        "ENTRY_BIAS_MIN_ACTIVE", "ENTRY_BIAS_MIN_FIRED",
        mode="before",
    )
    @classmethod
    def _empty_int(cls, v):
        return None if v == "" else v

    @field_validator("COLOR_DENOMINATOR", "ENTRY_BIAS_DENOMINATOR", "DATA_PROVIDER",
                     "UPSTOX_API_KEY", "UPSTOX_API_SECRET", "UPSTOX_REDIRECT_URI", "UPSTOX_ACCESS_TOKEN",
                     "UPSTOX_SYMBOLS", mode="before")
    @classmethod
    def _empty_denom(cls, v):
        return None if isinstance(v, str) and v.strip() == "" else v


    @model_validator(mode="after")
    def _provider_alias(self):
        if self.DATA_PROVIDER is None:
            self.DATA_PROVIDER = self.DATA_MODE
        else:
            self.DATA_MODE = self.DATA_PROVIDER
        return self

    @property
    def provider(self) -> str:
        return self.DATA_PROVIDER or self.DATA_MODE


@lru_cache
def get_settings() -> Settings:
    return Settings()
