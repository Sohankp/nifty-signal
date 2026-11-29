"""Paper-trade journal: personal tracking only, no real orders.

The client may supply only direction, an optional note and an optional premium. Bias, colour,
entry status, RS vs Nifty, timestamp and data provider are captured server-side from the current
stock snapshot so those values cannot be faked. Trades are persisted as JSON (atomic replace)
and survive a restart.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from .market_calendar import IST
from .models import StockDetail

log = logging.getLogger(__name__)

Direction = Literal["CALL", "PUT"]
Status = Literal["Open", "Closed"]
Result = Literal["Win", "Loss", "Scratch"]
DayFilter = Literal["today", "all"]
StatusFilter = Literal["open", "closed", "all"]


# ----------------------------------------------------------------------------- models
class PaperTrade(BaseModel):
    id: str
    symbol: str
    direction: Direction
    ts: datetime                                 # when the trade was logged (IST)
    as_of: Optional[datetime] = None             # last closed 5m bar at log time
    bias_summary: str                            # e.g. "8B/1Be/5N"
    bullish: int = 0
    bearish: int = 0
    neutral: int = 0
    na: int = 0
    color: str
    entry_possible: bool = False
    entry_side: Optional[Direction] = None
    entry_type: Optional[str] = None             # SINGLE_LEG / SPREAD when an entry was possible
    rs_pct: Optional[float] = None
    rs_label: Optional[str] = None
    note: str = ""
    premium: Optional[float] = None
    provider: str = "mock"                       # mock | upstox | mock_fallback
    status: Status = "Open"
    result: Optional[Result] = None
    exit_ts: Optional[datetime] = None
    exit_premium: Optional[float] = None
    pnl: Optional[float] = None                  # rough P&L, user-entered
    close_note: str = ""


class JournalCreate(BaseModel):
    """The only fields the client is allowed to set when logging a trade."""
    symbol: str
    direction: Direction
    note: str = ""
    premium: Optional[float] = None


class JournalUpdate(BaseModel):
    result: Optional[Result] = None
    note: Optional[str] = None                   # edit the original note
    close_note: Optional[str] = None
    exit_ts: Optional[datetime] = None
    exit_premium: Optional[float] = None
    pnl: Optional[float] = None


class JournalStats(BaseModel):
    total: int
    open: int
    closed: int
    wins: int
    losses: int
    scratches: int
    win_rate: Optional[float] = None             # wins / closed; None when there are no closed trades


class JournalList(BaseModel):
    trades: List[PaperTrade]
    stats: JournalStats


# ----------------------------------------------------------------------------- helpers
def bias_summary_text(detail: StockDetail) -> str:
    b = detail.bias
    s = f"{b.bullish}B/{b.bearish}Be/{b.neutral}N"
    if b.na:
        s += f"/{b.na}NA"
    return s


def snapshot_fields(detail: StockDetail, provider: str, now: Optional[datetime] = None) -> dict:
    """Server-side capture of the current evaluation. Never taken from the client."""
    rs = detail.rs
    entry = detail.entry
    return {
        "symbol": detail.symbol,
        "ts": now or datetime.now(IST),
        "as_of": detail.as_of,
        "bias_summary": bias_summary_text(detail),
        "bullish": detail.bias.bullish,
        "bearish": detail.bias.bearish,
        "neutral": detail.bias.neutral,
        "na": detail.bias.na,
        "color": detail.color,
        "entry_possible": bool(detail.entry_possible),
        "entry_side": detail.entry_side,
        "entry_type": (entry.structure if entry is not None and detail.entry_possible else None),
        "rs_pct": None if rs is None else rs.rs_pct,
        "rs_label": None if rs is None else rs.label,
        "provider": provider,
    }


def compute_stats(trades: List[PaperTrade]) -> JournalStats:
    open_n = sum(1 for t in trades if t.status == "Open")
    closed = [t for t in trades if t.status == "Closed"]
    wins = sum(1 for t in closed if t.result == "Win")
    losses = sum(1 for t in closed if t.result == "Loss")
    scratches = sum(1 for t in closed if t.result == "Scratch")
    n_closed = len(closed)
    return JournalStats(
        total=len(trades), open=open_n, closed=n_closed,
        wins=wins, losses=losses, scratches=scratches,
        win_rate=None if n_closed == 0 else round(wins / n_closed, 4),
    )


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


# ----------------------------------------------------------------------------- store
class JournalStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._trades: List[PaperTrade] = []
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self._trades = []
            return
        try:
            raw = json.loads(self.path.read_text())
            rows = raw if isinstance(raw, list) else raw.get("trades", [])
            self._trades = [PaperTrade.model_validate(r) for r in rows]
        except (OSError, ValueError, Exception) as exc:
            log.warning("could not load journal from %s: %s", self.path, exc)
            self._trades = []

    def _save_unlocked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = [t.model_dump(mode="json") for t in self._trades]
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        tmp.replace(self.path)

    def add(self, detail: StockDetail, body: JournalCreate, provider: str,
            now: Optional[datetime] = None) -> PaperTrade:
        trade = PaperTrade(
            id=_new_id(),
            direction=body.direction,
            note=(body.note or "").strip(),
            premium=body.premium,
            **snapshot_fields(detail, provider, now),
        )
        with self._lock:
            self._trades.append(trade)
            self._save_unlocked()
        return trade

    def get(self, trade_id: str) -> Optional[PaperTrade]:
        with self._lock:
            for t in self._trades:
                if t.id == trade_id:
                    return t.model_copy()
        return None

    def list(self, day: DayFilter = "all", status: StatusFilter = "all",
             now: Optional[datetime] = None) -> List[PaperTrade]:
        now = now or datetime.now(IST)
        today = now.astimezone(IST).date()
        with self._lock:
            rows = list(self._trades)
        if day == "today":
            rows = [t for t in rows if t.ts.astimezone(IST).date() == today]
        if status == "open":
            rows = [t for t in rows if t.status == "Open"]
        elif status == "closed":
            rows = [t for t in rows if t.status == "Closed"]
        rows.sort(key=lambda t: t.ts, reverse=True)
        return rows

    def update(self, trade_id: str, body: JournalUpdate, now: Optional[datetime] = None) -> Optional[PaperTrade]:
        now = now or datetime.now(IST)
        with self._lock:
            for i, t in enumerate(self._trades):
                if t.id != trade_id:
                    continue
                data = t.model_dump()
                if body.note is not None:
                    data["note"] = body.note
                if body.close_note is not None:
                    data["close_note"] = body.close_note
                if body.exit_premium is not None:
                    data["exit_premium"] = body.exit_premium
                if body.pnl is not None:
                    data["pnl"] = body.pnl
                if body.exit_ts is not None:
                    data["exit_ts"] = body.exit_ts
                if body.result is not None:
                    data["result"] = body.result
                    data["status"] = "Closed"
                    if data.get("exit_ts") is None:
                        data["exit_ts"] = now
                trade = PaperTrade.model_validate(data)
                self._trades[i] = trade
                self._save_unlocked()
                return trade
        return None

    def delete(self, trade_id: str) -> bool:
        with self._lock:
            for i, t in enumerate(self._trades):
                if t.id == trade_id:
                    self._trades.pop(i)
                    self._save_unlocked()
                    return True
        return False

    def stats(self, day: DayFilter = "all", now: Optional[datetime] = None) -> JournalStats:
        return compute_stats(self.list(day=day, status="all", now=now))
