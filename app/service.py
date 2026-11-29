"""SignalService: owns the provider, the spec, and the in-memory cache of the latest results."""
from __future__ import annotations

import logging
import threading
import time as _time
from datetime import datetime
from typing import Any, Dict, List, Optional

from .config import Settings
from .engine.aggregate import PaperLedger
from .engine.color_rule import resolve_rules, rule_payload
from .engine.runner import evaluate_snapshot
from .engine.spec import load_spec
from .history import HistoryStore
from .journal import JournalStore
from .market_calendar import IST
from .models import HistorySnapshot, StockDetail
from .providers import make_provider
from .rel_strength import attach_rs

log = logging.getLogger(__name__)


class SignalService:
    def __init__(self, settings: Settings, provider=None):
        self.settings = settings
        self.spec = load_spec(settings.SPEC_PATH)
        self.color_rule, self.entry_bias_rule = resolve_rules(settings)
        self.provider = provider or make_provider(settings)
        self.ledger = PaperLedger()
        self._lock = threading.Lock()
        self.results: Dict[str, StockDetail] = {}
        self.as_of: Optional[datetime] = None
        self.refreshed_at: Optional[datetime] = None
        self.last_error: Optional[str] = None
        self.last_error_at: Optional[datetime] = None
        self.last_duration_s: Optional[float] = None
        self.data_source: Optional[str] = None          # source of the cached results
        self.snapshot_meta: Dict[str, Any] = {}
        self.symbol_errors: Dict[str, str] = {}
        self.history = HistoryStore(
            length=settings.HISTORY_LENGTH,
            dedupe_same_bar=settings.HISTORY_DEDUPE_SAME_BAR,
            persist=settings.HISTORY_PERSIST,
            path=settings.HISTORY_PERSIST_PATH if settings.HISTORY_PERSIST else None,
        )
        self.journal = JournalStore(settings.JOURNAL_FILE)

    def refresh(self) -> Dict[str, StockDetail]:
        t0 = _time.perf_counter()
        try:
            snap = self.provider.get_snapshot()
            res = evaluate_snapshot(snap, self.spec, self.ledger, self.color_rule, self.entry_bias_rule)
            attach_rs(res, snap, threshold=self.settings.RS_THRESHOLD_PCT,
                      enabled=self.settings.RS_ENABLED,
                      prefer_live=self.settings.provider == "upstox")
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.last_error_at = datetime.now(IST)
            log.error("refresh failed: %s", self.last_error)   # message only; never contains secrets
            raise
        recorded_at = datetime.now(IST)
        if self.settings.HISTORY_ENABLED:
            self.history.record(res, recorded_at)
        with self._lock:
            self.results, self.as_of = res, snap.as_of
            self.refreshed_at = recorded_at
            self.last_error = None
            self.last_duration_s = round(_time.perf_counter() - t0, 2)
            self.data_source = snap.source
            self.snapshot_meta = dict(snap.meta)
            self.symbol_errors = dict(snap.errors)
        log.info("refreshed %d symbols (%s) as of %s in %.2fs; %d errored", len(res), snap.source, snap.as_of,
                 self.last_duration_s, len(snap.errors))
        return res

    def snapshot(self) -> Dict[str, StockDetail]:
        with self._lock:
            return dict(self.results)

    def stock_detail(self, symbol: str) -> Optional[StockDetail]:
        """Cached evaluation plus (when enabled) the history timeline, newest first."""
        with self._lock:
            d = self.results.get(symbol.upper())
            if d is None:
                return None
            out = d.model_copy()
        if self.settings.HISTORY_ENABLED:
            out.history = self.history.for_symbol(out.symbol)
        return out

    def history_for(self, symbol: str) -> List[HistorySnapshot]:
        if not self.settings.HISTORY_ENABLED:
            return []
        return self.history.for_symbol(symbol.upper())

    def trend_for(self, symbol: str) -> Optional[List[str]]:
        if not self.settings.HISTORY_ENABLED:
            return None
        t = self.history.trend(symbol)
        return t or None

    def rule_info(self) -> dict:
        return rule_payload(self.color_rule, self.entry_bias_rule)

    def data_source_info(self) -> dict:
        m = self.snapshot_meta
        src = self.data_source
        return {"provider": self.settings.provider, "source": src,
                "label": m.get("data_label") or ("no data yet" if src is None else src),
                "market_status": m.get("market_status"), "session_date": m.get("session_date"),
                "is_mock": src in ("mock", "mock_fallback") or (src is None and self.settings.provider == "mock"),
                "fallback_reason": m.get("fallback_reason")}

    def provider_status(self) -> dict:
        try:
            return self.provider.status()
        except Exception as exc:  # noqa: BLE001
            return {"error": f"status unavailable: {type(exc).__name__}"}
