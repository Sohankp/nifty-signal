"""Upstox BOD instrument master: download once per day, cache on disk, resolve instrument keys.

Source (docs: https://upstox.com/developer/api-documentation/instruments): JSON (gzip) files, e.g.
  https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz   (default, ~2 MB)
  https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz
Key formats seen in the file:  equity  NSE_EQ|<ISIN>   (RELIANCE -> NSE_EQ|INE002A01018)
                               index   NSE_INDEX|<name> (NSE_INDEX|Nifty 50, NSE_INDEX|India VIX)
                               F&O     NSE_FO|<exchange_token>
F&O rows carry `expiry` as epoch milliseconds (23:59:59 IST of the expiry day), `underlying_symbol`,
`underlying_key`, `strike_price`, `lot_size`; instrument_type FUT / CE / PE.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

import httpx

from ..market_calendar import IST, parse_hhmm

log = logging.getLogger(__name__)

# constituents.json sector names that differ from Upstox index names
INDEX_ALIASES = {
    "NIFTY": "NIFTY 50",
    "NIFTY INDIA DEFENCE": "NIFTY IND DEFENCE",
    "NIFTY SERVICES SECTOR": "NIFTY SERV SECTOR",
    "VIX": "INDIA VIX",
}


def _norm(s: str) -> str:
    return " ".join(str(s).upper().split())


def ms_to_ist_date(v) -> Optional[date]:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(float(v) / 1000.0, tz=IST).date()
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


@dataclass
class Contract:
    key: str
    expiry: date
    lot_size: int
    strike: float = 0.0
    option_type: Optional[str] = None


class InstrumentMaster:
    def __init__(self, url: str, cache_dir: Path, refresh_after: str = "06:00",
                 http_get: Optional[Callable[[str], bytes]] = None,
                 now: Callable[[], datetime] = lambda: datetime.now(IST)):
        self.url, self.cache_dir = url, Path(cache_dir)
        self.refresh_after = parse_hhmm(refresh_after)
        self._http_get = http_get or self._default_get
        self.now = now
        self._lock = threading.Lock()
        self.loaded_at: Optional[datetime] = None
        self.file_mtime: Optional[datetime] = None
        self.stale_warning: Optional[str] = None
        self.equities: Dict[str, str] = {}
        self.indexes: Dict[str, str] = {}
        self.futures: Dict[str, List[Contract]] = defaultdict(list)
        self.options: Dict[str, Dict[date, List[Contract]]] = defaultdict(lambda: defaultdict(list))

    @property
    def cache_file(self) -> Path:
        name = self.url.rstrip("/").split("/")[-1] or "instruments.json.gz"
        return self.cache_dir / name

    @staticmethod
    def _default_get(url: str) -> bytes:
        r = httpx.get(url, timeout=60, follow_redirects=True)   # public file, no auth
        r.raise_for_status()
        return r.content

    def _needs_download(self) -> bool:
        f = self.cache_file
        if not f.exists():
            return True
        mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=IST)
        n = self.now()
        due_today = datetime.combine(n.date(), self.refresh_after, tzinfo=IST)
        return n >= due_today and mtime < due_today

    def ensure(self, force: bool = False) -> None:
        """Load the master into memory, downloading a fresh copy when the cache is from before today's
        refresh time. A failed download falls back to the stale cache (with a warning)."""
        with self._lock:
            self.stale_warning = None
            downloaded = False
            if force or self._needs_download():
                try:
                    data = self._http_get(self.url)
                    self.cache_dir.mkdir(parents=True, exist_ok=True)
                    tmp = self.cache_file.with_suffix(".tmp")
                    tmp.write_bytes(data)
                    os.replace(tmp, self.cache_file)
                    downloaded = True
                    log.info("instrument master downloaded (%d bytes)", len(data))
                except Exception as exc:
                    if not self.cache_file.exists():
                        raise RuntimeError(f"cannot download Upstox instrument master from {self.url}: {exc}") from exc
                    self.stale_warning = f"instrument master download failed ({type(exc).__name__}); using stale cache"
                    log.warning(self.stale_warning)
            mtime = datetime.fromtimestamp(self.cache_file.stat().st_mtime, tz=IST)
            if downloaded or self.loaded_at is None or self.file_mtime != mtime:
                self._parse(self.cache_file.read_bytes())
                self.file_mtime = mtime
                self.loaded_at = self.now()

    def _parse(self, raw: bytes) -> None:
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        rows = json.loads(raw)
        eq: Dict[str, str] = {}
        idx: Dict[str, str] = {}
        fut: Dict[str, List[Contract]] = defaultdict(list)
        opt: Dict[str, Dict[date, List[Contract]]] = defaultdict(lambda: defaultdict(list))
        for r in rows:
            seg, typ, key = r.get("segment"), r.get("instrument_type"), r.get("instrument_key")
            if not key:
                continue
            if seg == "NSE_EQ" and typ == "EQ":
                eq[_norm(r.get("trading_symbol", ""))] = key
            elif seg == "NSE_INDEX":
                for nm in (r.get("trading_symbol"), r.get("name"), key.split("|", 1)[-1]):
                    if nm:
                        idx.setdefault(_norm(nm), key)
            elif seg == "NSE_FO" and typ in ("FUT", "CE", "PE"):
                exp = ms_to_ist_date(r.get("expiry"))
                und = _norm(r.get("underlying_symbol") or r.get("asset_symbol") or "")
                if not exp or not und:
                    continue
                c = Contract(key, exp, int(r.get("lot_size") or r.get("minimum_lot") or 0),
                             float(r.get("strike_price") or 0.0), typ if typ != "FUT" else None)
                if typ == "FUT":
                    fut[und].append(c)
                else:
                    opt[und][exp].append(c)
        for v in fut.values():
            v.sort(key=lambda c: c.expiry)
        self.equities, self.indexes, self.futures, self.options = eq, idx, fut, opt

    # ------------------------------------------------------------------ lookups
    def equity_key(self, symbol: str) -> Optional[str]:
        return self.equities.get(_norm(symbol))

    def index_key(self, name: str) -> Optional[str]:
        n = _norm(name)
        return self.indexes.get(n) or self.indexes.get(INDEX_ALIASES.get(n, n))

    def future(self, underlying: str, on: date, n: int = 0) -> Optional[Contract]:
        """n=0 near month, 1 next month. Contracts expiring before `on` are skipped."""
        live = [c for c in self.futures.get(_norm(underlying), []) if c.expiry >= on]
        return live[n] if len(live) > n else None

    def option_expiries(self, underlying: str, on: date, n: int = 2) -> List[date]:
        return sorted(e for e in self.options.get(_norm(underlying), {}) if e >= on)[:n]

    def strikes(self, underlying: str, expiry: date) -> List[float]:
        return sorted({c.strike for c in self.options.get(_norm(underlying), {}).get(expiry, [])})

    def strike_step(self, underlying: str, expiry: date, spot: float) -> Optional[float]:
        """Most common strike gap within +-10% of spot (stock strike gaps vary by moneyness)."""
        s = [k for k in self.strikes(underlying, expiry) if abs(k - spot) <= 0.1 * spot] if spot else []
        if len(s) < 2:
            s = self.strikes(underlying, expiry)
        gaps = [round(b - a, 4) for a, b in zip(s, s[1:]) if b > a]
        if not gaps:
            return None
        return max(set(gaps), key=lambda g: (gaps.count(g), -g))
