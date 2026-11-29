"""In-memory ring buffer of recent evaluation snapshots, one deque per symbol.

A snapshot is recorded after each successful refresh (see SignalService). When HISTORY_DEDUPE_SAME_BAR
is true (the default), a second refresh whose last closed 5m bar (`as_of`) has not moved updates the
existing row's timestamp instead of appending, so polling every 150 s inside one candle does not flood
the timeline. Optional JSON persistence (HISTORY_PERSIST, default off) is for the current app session
only — not a long-term store.
"""
from __future__ import annotations

import json
import logging
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .market_calendar import IST
from .models import HistorySnapshot, StockDetail

log = logging.getLogger(__name__)


def entry_label(detail: StockDetail) -> Optional[str]:
    if detail.entry_possible and detail.entry_side == "CALL":
        return "CALL ENTRY"
    if detail.entry_possible and detail.entry_side == "PUT":
        return "PUT ENTRY"
    return None


def _trigger_names(detail: StockDetail) -> List[str]:
    names = {s.id: s.name for s in detail.strategies}
    entry = detail.entry
    ids = (entry.fired_triggers if entry is not None else None) or []
    return [names.get(i, i) for i in ids]


def build_note(detail: StockDetail, previous: Optional[HistorySnapshot] = None) -> str:
    bits: List[str] = []
    if previous is not None and previous.color != detail.color:
        bits.append(f"Color changed {previous.color}→{detail.color}")
    label = entry_label(detail)
    if label:
        trigs = _trigger_names(detail)
        bits.append(f"{label}: {', '.join(trigs[:3])}" if trigs else label)
    elif detail.color in ("GREEN", "RED"):
        bits.append("Bias only")
    return " · ".join(bits) if bits else "No change"


def snapshot_from_detail(detail: StockDetail, recorded_at: datetime,
                         previous: Optional[HistorySnapshot] = None) -> HistorySnapshot:
    bull = [s.id for s in detail.strategies if s.state == "Bullish"]
    bear = [s.id for s in detail.strategies if s.state == "Bearish"]
    names = {s.id: s.name for s in detail.strategies if s.state in ("Bullish", "Bearish")}
    return HistorySnapshot(
        ts=recorded_at,
        as_of=detail.as_of,
        color=detail.color,
        bullish_count=detail.bias.bullish,
        bearish_count=detail.bias.bearish,
        neutral_count=detail.bias.neutral,
        na_count=detail.bias.na,
        entry=entry_label(detail),
        note=build_note(detail, previous),
        bullish=bull,
        bearish=bear,
        names=names,
    )


class HistoryStore:
    def __init__(self, length: int = 6, dedupe_same_bar: bool = True,
                 persist: bool = False, path: Optional[Path] = None):
        self.length = max(1, int(length))
        self.dedupe_same_bar = dedupe_same_bar
        self.persist = persist
        self.path = Path(path) if path else None
        self._buf: Dict[str, deque] = {}
        self._lock = threading.Lock()
        if self.persist and self.path and self.path.exists():
            self.load()

    def _dq(self, symbol: str) -> deque:
        if symbol not in self._buf:
            self._buf[symbol] = deque(maxlen=self.length)
        return self._buf[symbol]

    def record(self, results: Dict[str, StockDetail], recorded_at: Optional[datetime] = None) -> None:
        recorded_at = recorded_at or datetime.now(IST)
        with self._lock:
            for sym, d in results.items():
                dq = self._dq(sym)
                prev = dq[-1] if dq else None
                snap = snapshot_from_detail(d, recorded_at, prev)
                if self.dedupe_same_bar and prev is not None and prev.as_of == snap.as_of:
                    # Same closed bar: bump the timestamp; replace the row if the evaluation changed
                    # (e.g. a colour-rule edit mid-bar) so the timeline stays one row per bar.
                    if (prev.color, prev.entry, prev.bullish, prev.bearish) == (
                            snap.color, snap.entry, snap.bullish, snap.bearish):
                        prev.ts = snap.ts
                    else:
                        snap.note = build_note(d, dq[-2] if len(dq) > 1 else None)
                        dq[-1] = snap
                else:
                    dq.append(snap)
            if self.persist:
                self._save_unlocked()

    def for_symbol(self, symbol: str) -> List[HistorySnapshot]:
        """Newest first."""
        with self._lock:
            return list(reversed(self._buf.get(symbol, ())))

    def trend(self, symbol: str) -> List[str]:
        """Last N colours, oldest first (compact sparkline for the list)."""
        with self._lock:
            return [s.color for s in self._buf.get(symbol, ())]

    def trends(self) -> Dict[str, List[str]]:
        with self._lock:
            return {sym: [s.color for s in dq] for sym, dq in self._buf.items()}

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    # ------------------------------------------------------------------ persist
    def _save_unlocked(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {sym: [s.model_dump(mode="json") for s in dq] for sym, dq in self._buf.items()}
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload))
            tmp.replace(self.path)
        except OSError as exc:
            log.warning("could not persist signal history: %s", exc)

    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            log.warning("could not load signal history: %s", exc)
            return
        with self._lock:
            self._buf = {}
            for sym, rows in (raw or {}).items():
                dq = deque(maxlen=self.length)
                for row in rows[-self.length:]:
                    try:
                        dq.append(HistorySnapshot.model_validate(row))
                    except Exception:
                        continue
                if dq:
                    self._buf[sym] = dq
