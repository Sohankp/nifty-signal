"""FastAPI app. Run: uvicorn app.main:app --reload   (see README)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from pathlib import Path

import time as _time

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .config import get_settings
from .journal import JournalCreate, JournalList, JournalStats, JournalUpdate, PaperTrade
from .models import DataSourceInfo, HealthResponse, HistoryResponse, RuleInfo, StockDetail, StocksResponse, StockSummary
from .service import SignalService

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nifty-signal-app")

DISCLAIMER = ("Paper signals only. Educational, not financial advice. Mock mode data is synthetic; live mode uses "
              "Upstox market data and closed 5-minute candles. "
              "Thresholds are untested defaults; most published backtests of these setups are negative after costs.")


async def _refresh_loop(svc: SignalService):
    while True:
        await asyncio.sleep(svc.settings.REFRESH_SECONDS)
        try:
            await run_in_threadpool(svc.refresh)
        except Exception:  # logged in service; keep looping
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    svc = SignalService(settings)
    app.state.svc = svc
    log.info("data provider: %s%s", settings.provider,
             " (fallback to mock enabled)" if settings.provider == "upstox" and settings.UPSTOX_FALLBACK_TO_MOCK else "")
    if settings.REFRESH_ON_STARTUP:
        try:
            await run_in_threadpool(svc.refresh)
        except Exception:
            log.warning("initial refresh failed: %s", svc.last_error)
    task = asyncio.create_task(_refresh_loop(svc)) if settings.BACKGROUND_REFRESH else None
    yield
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    with contextlib.suppress(Exception):
        svc.provider.close()


app = FastAPI(title="Nifty 50 multi-strategy option-signal app", version="0.1.0", lifespan=lifespan,
              description=DISCLAIMER)

_settings = get_settings()
_cors = [o.strip() for o in _settings.CORS_ORIGINS.split(",") if o.strip()]
if not _cors or "*" in _cors:
    _cors = ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

FRONTEND_DIR = Path(_settings.FRONTEND_DIR)


def _svc() -> SignalService:
    return app.state.svc


@app.get("/", include_in_schema=False)
def frontend_index():
    index = FRONTEND_DIR / "index.html"
    if not index.is_file():
        raise HTTPException(404, f"frontend not found at {index}")
    return FileResponse(index)


@app.get("/health", response_model=HealthResponse)
def health():
    s = _svc()
    ds = s.data_source_info()
    degraded = s.last_error is not None or ds["source"] == "mock_fallback"
    return HealthResponse(status="ok" if not degraded else "degraded", data_mode=s.settings.DATA_MODE,
                          last_refresh=s.refreshed_at, last_error=s.last_error, stocks_cached=len(s.results),
                          background_refresh=s.settings.BACKGROUND_REFRESH, refresh_seconds=s.settings.REFRESH_SECONDS,
                          rule=RuleInfo(**s.rule_info()), data_provider=s.settings.provider,
                          data_source=DataSourceInfo(**ds), provider_status=s.provider_status(),
                          symbol_errors=s.symbol_errors, last_error_at=s.last_error_at,
                          journal_enabled=s.settings.JOURNAL_ENABLED)


@app.get("/stocks", response_model=StocksResponse)
def stocks(color: str | None = None):
    s = _svc()
    res = s.snapshot()
    fields = set(StockSummary.model_fields)
    hist_on = s.settings.HISTORY_ENABLED
    rows = []
    for d in res.values():
        row = StockSummary(**d.model_dump(include=fields))
        if hist_on:
            row.trend = s.trend_for(d.symbol)
        rows.append(row)
    if color:
        rows = [r for r in rows if r.color == color.upper()]
    order = {"GREEN": 0, "RED": 1, "GREY": 2}
    rows.sort(key=lambda r: (order[r.color], not r.entry_possible, -max(r.bias.bullish, r.bias.bearish), r.symbol))
    return StocksResponse(as_of=s.as_of, data_mode=s.settings.DATA_MODE, refreshed_at=s.refreshed_at,
                          disclaimer=DISCLAIMER, stocks=rows, rule=RuleInfo(**s.rule_info()),
                          data_source=DataSourceInfo(**s.data_source_info()), symbol_errors=s.symbol_errors)


@app.get("/stocks/{symbol}", response_model=StockDetail)
def stock(symbol: str):
    s = _svc()
    d = s.stock_detail(symbol)
    if d is None:
        raise HTTPException(404, f"{symbol} not in cache (known: {len(s.results)} symbols)")
    return d


@app.get("/stocks/{symbol}/history", response_model=HistoryResponse)
def stock_history(symbol: str):
    s = _svc()
    sym = symbol.upper()
    if sym not in s.results and not s.history_for(sym):
        raise HTTPException(404, f"{symbol} not in cache (known: {len(s.results)} symbols)")
    return HistoryResponse(symbol=sym, history=s.history_for(sym))


@app.post("/refresh")
async def refresh(sim_time: str | None = None):
    """Optional `sim_time=HH:MM` is honored only in mock mode, so a demo can walk the clock
    forward and record several history snapshots without restarting the server."""
    s = _svc()
    if sim_time:
        if s.settings.provider != "mock":
            raise HTTPException(400, "sim_time is only available in mock mode")
        try:
            from .market_calendar import parse_hhmm
            parse_hhmm(sim_time)
        except Exception:
            raise HTTPException(400, "sim_time must be HH:MM (e.g. 10:35)")
        s.settings.MOCK_SIM_TIME = sim_time
    try:
        res = await run_in_threadpool(s.refresh)
    except Exception:
        raise HTTPException(502, f"refresh failed: {s.last_error}")
    return {"ok": True, "as_of": s.as_of, "symbols": len(res), "duration_s": s.last_duration_s,
            "sim_time": s.settings.MOCK_SIM_TIME if s.settings.provider == "mock" else None}



# ----------------------------------------------------------------------------- paper-trade journal (no real orders)
def _journal_or_404():
    s = _svc()
    if not s.settings.JOURNAL_ENABLED:
        raise HTTPException(404, "journal is disabled (JOURNAL_ENABLED=false)")
    return s


@app.get("/journal", response_model=JournalList)
def journal_list(day: str = "all", status: str = "all"):
    s = _journal_or_404()
    day = (day or "all").lower()
    status = (status or "all").lower()
    if day not in ("today", "all") or status not in ("open", "closed", "all"):
        raise HTTPException(400, "day must be today|all and status must be open|closed|all")
    trades = s.journal.list(day=day, status=status)  # type: ignore[arg-type]
    return JournalList(trades=trades, stats=s.journal.stats(day=day))  # type: ignore[arg-type]


@app.get("/journal/stats", response_model=JournalStats)
def journal_stats(day: str = "all"):
    s = _journal_or_404()
    day = (day or "all").lower()
    if day not in ("today", "all"):
        raise HTTPException(400, "day must be today|all")
    return s.journal.stats(day=day)  # type: ignore[arg-type]


@app.post("/journal", response_model=PaperTrade)
def journal_create(body: JournalCreate):
    s = _journal_or_404()
    d = s.stock_detail(body.symbol)
    if d is None:
        raise HTTPException(404, f"{body.symbol} not in cache; refresh first")
    provider = s.data_source or s.settings.provider
    return s.journal.add(d, body, provider=provider)


@app.patch("/journal/{trade_id}", response_model=PaperTrade)
def journal_update(trade_id: str, body: JournalUpdate):
    s = _journal_or_404()
    trade = s.journal.update(trade_id, body)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    return trade


@app.delete("/journal/{trade_id}")
def journal_delete(trade_id: str):
    s = _journal_or_404()
    if not s.journal.delete(trade_id):
        raise HTTPException(404, f"trade {trade_id} not found")
    return {"ok": True, "deleted": trade_id}


# ----------------------------------------------------------------------------- Upstox login helper
# Register http://127.0.0.1:8000/auth/upstox/callback (exactly) as the redirect URI of your Upstox app and
# set UPSTOX_REDIRECT_URI to the same value. These routes never return or log the token. Keep the app on
# localhost (they let anyone who can reach the server start a login with your API key).
_PENDING_STATES: dict[str, float] = {}


@app.get("/auth/upstox/login", include_in_schema=False)
def upstox_login():
    from .providers.upstox_auth import authorize_url, new_state
    from .providers.upstox_client import UpstoxError
    st = new_state()
    now = _time.time()
    for k in [k for k, t in _PENDING_STATES.items() if now - t > 600]:
        _PENDING_STATES.pop(k, None)
    _PENDING_STATES[st] = now
    try:
        return RedirectResponse(authorize_url(get_settings(), st))
    except UpstoxError as exc:
        raise HTTPException(400, str(exc))


@app.get("/auth/upstox/callback", include_in_schema=False)
def upstox_callback(request: Request, code: str | None = None, state: str | None = None):
    from .providers.upstox_auth import exchange_code, save_token
    from .providers.upstox_client import UpstoxError
    if not state or _PENDING_STATES.pop(state, None) is None:
        raise HTTPException(400, "unknown or expired state; start again at /auth/upstox/login")
    if not code:
        raise HTTPException(400, "no code in callback (login cancelled?)")
    settings = get_settings()
    try:
        token = exchange_code(settings, code)
    except UpstoxError as exc:
        raise HTTPException(502, str(exc))
    exp = save_token(settings.UPSTOX_TOKEN_FILE, token)
    note = ""
    if settings.UPSTOX_ACCESS_TOKEN:
        note = ("<p><b>Note:</b> UPSTOX_ACCESS_TOKEN is set in .env and takes precedence over the token file. "
                "Clear it (leave it blank) so the new token is used.</p>")
    log.info("Upstox token saved to %s (expires %s IST)", settings.UPSTOX_TOKEN_FILE, exp.strftime("%Y-%m-%d %H:%M"))
    return HTMLResponse(f"<h2>Upstox token saved</h2><p>Stored in <code>{settings.UPSTOX_TOKEN_FILE}</code>; valid until "
                        f"{exp:%d %b %Y %H:%M} IST. The next refresh uses it (or press Refresh in the dashboard).</p>"
                        f"{note}<p><a href='/'>Back to dashboard</a></p>")


# Static assets (styles.css, app.js). Mounted last so /health, /stocks, /docs stay on the API.
if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")

