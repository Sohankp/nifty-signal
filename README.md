# Nifty 50 multi-strategy option-signal app

> PAPER SIGNALS ONLY. Educational, not financial advice. Mock mode data is synthetic; live mode uses
> Upstox market data. The strategy
> thresholds are untested defaults, and most published India backtests of these setups are negative
> after costs. Nothing here places orders.

FastAPI backend that evaluates 14 deterministic intraday strategies on every Nifty 50 stock. Each
strategy votes Bullish, Bearish, Neutral or NA. The engine colours each stock GREEN, RED or GREY and
computes a separate **Entry Possible** flag. Rules come from `app/data/nifty50_strategy_spec.json`,
which is the same spec as the "Nifty 50 option-buy rulebook" Page.

## Run it on your computer

These steps work on Windows, macOS, and Linux. Mock mode needs no API keys and works fully when the
market is closed (evenings, weekends, holidays), so you can try the dashboard, signal history,
relative strength, and the paper-trade journal any time.

### 1. Prerequisites

You need **Python 3.11, 3.12, or 3.13** (the app was developed and tested on 3.13). 3.10 may work
but is not verified. 3.9 and earlier will not.

Check what you have:

```bash
python --version
```

If that fails, try `python3 --version` (macOS / Linux) or `py --version` (Windows). If Python is
missing, install it from https://www.python.org/downloads/ — on Windows, tick **"Add python.exe to PATH"**
during setup.

You also need a terminal (PowerShell or Command Prompt on Windows; Terminal on a Mac) and a web
browser. No Node.js, Docker, or database is required.

### 2. Unzip the project

Unzip `nifty-signal-app.zip` and open a terminal in the `nifty-signal-app` folder (the one that
contains `README.md`, `requirements.txt`, and the `app/` directory).

```bash
# macOS / Linux
cd nifty-signal-app

# Windows PowerShell or Command Prompt
cd nifty-signal-app
```

If you downloaded the zip to your Desktop, the path might be `~/Desktop/nifty-signal-app` or
`%USERPROFILE%\Desktop\nifty-signal-app`.

### 3. Create a virtual environment

A venv keeps this app's packages separate from the rest of your computer.

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Your prompt should now start with `(.venv)`.

**Windows Command Prompt**

```bat
python -m venv .venv
.venv\Scripts\activate.bat
```

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell says running scripts is disabled, allow it for your user account (this is a one-time
Windows setting, not something the app changes for you):

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

Then run `.\.venv\Scripts\Activate.ps1` again. Confirm with `python --version` — it should still
report 3.11, 3.12, or 3.13.

To leave the venv later, type `deactivate`.

### 4. Install dependencies

With the venv **active**:

```bash
pip install -r requirements.txt
```

Only if you later want the optional Upstox WebSocket live-tick feed (display only; not needed for
signals, mock mode, or a first run):

```bash
pip install -r requirements-optional.txt
```

### 5. Create a `.env` file

```bash
# macOS / Linux
cp .env.example .env

# Windows (PowerShell or cmd)
copy .env.example .env
```

You can leave `.env` as-is for mock mode. Every line is documented in `.env.example`.

### 6. Run in mock mode (no keys, works off-market)

`DATA_PROVIDER=mock` is already the default. From the project folder, with the venv active:

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Then open http://127.0.0.1:8000/ in your browser. The dashboard is at `/`. API examples:
http://127.0.0.1:8000/docs, `/health`, `/stocks`, `/stocks/RELIANCE`. The first refresh takes about
5 seconds for all 50 symbols.

**Off-market hours.** With `MOCK_SIM_TIME=auto` (the default), the app uses the live clock only while
the NSE session is open (09:15–15:30 IST on a weekday). At any other time — including ~22:20 IST, a
weekend, or a holiday — it still builds a full synthetic session as of `MOCK_FALLBACK_TIME` (default
**11:15 IST**) on the most recent weekday. You will see 50 stocks, colours, Entry Possible, relative
strength vs Nifty, and a working Journal. The dashboard is **not** empty just because the market is
closed. The header shows **MOCK DATA** and an `as_of` time around that fallback (or the live clock
during market hours).

**Walk the clock** (mock only) to try a different time of day, or to fill Signal History with several
bars:

```bash
curl -X POST "http://127.0.0.1:8000/refresh?sim_time=10:15"
curl -X POST "http://127.0.0.1:8000/refresh?sim_time=10:35"
curl -X POST "http://127.0.0.1:8000/refresh?sim_time=11:00"
```

`sim_time` is `HH:MM` in IST. Each call re-evaluates the market as of that time and **keeps** that
setting for later automatic refreshes until you pass another `sim_time` or restart the server. Open
a stock's detail panel to see the history timeline grow. You can also set `MOCK_SIM_TIME=14:00` in
`.env` and restart if you want a fixed time every run.

The paper-trade Journal works the same in mock and live: open a stock, click **Log Paper Trade**,
then use the **Journal** tab to review, close, or delete entries. Trades are saved in
`var/journal.json`.

Stop the server with Ctrl+C.

**Optional checks**

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/stocks
python -m pytest -q
```

### 7. Run in live Upstox mode

Use this only when you want real market data. Live mode never silently falls back to mock data
unless you set `UPSTOX_FALLBACK_TO_MOCK=true`.

1. Log in at https://account.upstox.com/developer/apps and create an app.
2. Set the app's **Redirect URL** to exactly `http://127.0.0.1:8000/auth/upstox/callback`. It must
   match `UPSTOX_REDIRECT_URI` in `.env` character-for-character.
3. Copy the **API Key** and **API Secret** into `.env` and set the provider:

   ```ini
   DATA_PROVIDER=upstox
   UPSTOX_API_KEY=your-api-key
   UPSTOX_API_SECRET=your-api-secret
   UPSTOX_REDIRECT_URI=http://127.0.0.1:8000/auth/upstox/callback
   ```

4. Start the server the same way as in mock mode, then get a token (they expire at about
   **03:30 IST the next day**, so you re-login each trading day):
   - In the browser: open http://127.0.0.1:8000/auth/upstox/login and log in to Upstox. The callback
     saves the token to `var/upstox_token.json`. The next refresh picks it up; no restart needed.
   - Or in the terminal: `python scripts/upstox_login.py` (use the venv's Python).
5. Optional check: `python scripts/upstox_check.py` (token, a RELIANCE quote, candle counts).
6. Open http://127.0.0.1:8000/. The header badge should read **UPSTOX LIVE** (or **UPSTOX · MARKET
   CLOSED / LAST SESSION** after hours). If the token is missing or expired, `/health` and the
   dashboard show a clear error — they will not quietly switch to mock data.

The first live refresh can take 30–60 seconds (instrument master + history). Later ones are faster.
More detail is in [Live data (Upstox)](#live-data-upstox) below.

### 8. Open the dashboard from your phone (same Wi-Fi)

1. Start the server so it listens on every interface, not just your laptop:

   ```bash
   python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```

2. Find your laptop's LAN IP:
   - **Windows:** run `ipconfig` and look for **IPv4 Address** under your Wi-Fi adapter (for example
     `192.168.1.23`).
   - **macOS:** `ipconfig getifaddr en0` (or `en1` on some machines), or System Settings → Wi-Fi →
     Details. `ifconfig` also works.
   - **Linux:** `hostname -I` or `ip addr`.
3. On Windows, allow Python through the firewall if a prompt appears (or add an inbound rule for
   port 8000).
4. On your phone, join the **same Wi-Fi** and open `http://<that-ip>:8000` (example:
   `http://192.168.1.23:8000`). Do not use `https` unless you have set up TLS yourself.

**Upstox login must be done on the laptop.** The redirect URI is `http://127.0.0.1:8000/...`, which
only works on the machine running the app. After the token is saved, the phone can use live data
from that same server.

Tighten `CORS_ORIGINS` in `.env` if you expose the app on a network you do not fully trust. The
default `*` is convenient for local testing.

### Key config notes

All of these live in `.env` (see `.env.example` for the full commented list):

| Key | Default | What it does |
|---|---|---|
| `DATA_PROVIDER` | `mock` | `mock` (synthetic, no key) or `upstox` (live). `DATA_MODE` is an older alias. |
| `MOCK_SIM_TIME` | `auto` | Live clock during 09:15–15:30 IST; otherwise `MOCK_FALLBACK_TIME`. Or a fixed `HH:MM`. |
| `MOCK_FALLBACK_TIME` | `11:15` | Off-market mock time of day (IST). |
| `MOCK_SEED` | `42` | Change this for a different synthetic market. |
| `REFRESH_SECONDS` | `150` | Auto-refresh interval. |
| `BACKGROUND_REFRESH` | `true` | Set `false` to refresh only at startup and via `POST /refresh`. |
| `JOURNAL_ENABLED` | `true` | Paper-trade journal. Data file: `JOURNAL_FILE` (`var/journal.json`). |
| `HISTORY_ENABLED` / `HISTORY_LENGTH` | `true` / `6` | Per-stock signal history in the detail panel. |
| `RS_ENABLED` / `RS_THRESHOLD_PCT` | `true` / `0.3` | Display-only relative strength vs Nifty. |
| `COLOR_PRESET` | `balanced` | Dashboard colour rule. `ENTRY_BIAS_PRESET=strict` is the Entry Possible bar. |
| `UPSTOX_*` | (blank) | API key, secret, redirect URI, token file. Used only when `DATA_PROVIDER=upstox`. |
| `CORS_ORIGINS` | `*` | Browser origins allowed to call the API. |

### Alternative: open the frontend on its own

The UI also works if you open `frontend/index.html` as a file, or serve that folder with
`python -m http.server`. It tries same-origin first, then falls back to `http://localhost:8000`.
Override with `?api=http://127.0.0.1:8000` if needed. The backend must still be running, and CORS
must allow the page's origin (the default `CORS_ORIGINS=*` does).

```bash
# terminal 1
python -m uvicorn app.main:app --port 8000
# terminal 2
cd frontend && python -m http.server 8080
# open http://localhost:8080/
```

### Troubleshooting

- **`python` is not recognized / command not found.** Use `python3` or Windows `py -3`. Re-install
  Python and tick "Add to PATH", then open a **new** terminal.
- **`Activate.ps1` cannot be loaded.** Run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`,
  or use Command Prompt and `.venv\Scripts\activate.bat` instead.
- **`ModuleNotFoundError` or `uvicorn` not found.** The venv is not active, or you installed into a
  different Python. Activate `.venv` and run `pip install -r requirements.txt` again. Prefer
  `python -m uvicorn ...` over a bare `uvicorn`.
- **Port 8000 already in use.** Use another port: `python -m uvicorn app.main:app --host 127.0.0.1 --port 8001`,
  then open http://127.0.0.1:8001/.
- **The page loads but data never appears.** Confirm the backend is running and `/health` returns
  JSON. If you opened `frontend/index.html` as a file, add `?api=http://127.0.0.1:8000` or use the
  URL the server printed (`http://127.0.0.1:8000/`).
- **Dashboard looks "stuck" at 11:15 after hours.** That is expected in mock mode with
  `MOCK_SIM_TIME=auto`. Use `POST /refresh?sim_time=HH:MM` or set `MOCK_SIM_TIME` in `.env`.
- **Live mode shows an error / "token expired".** Tokens die around 03:30 IST. Visit
  `/auth/upstox/login` again or rerun `scripts/upstox_login.py`. Live mode will not silently switch
  to mock data.
- **Phone cannot connect.** Use `--host 0.0.0.0`, the laptop's **LAN** IPv4 (not `127.0.0.1`), the
  same Wi-Fi, and `http://` (not https). Allow port 8000 in the Windows firewall.
- **Upstox login from the phone fails.** Expected — the redirect URI is `127.0.0.1`. Log in on the
  laptop, then reload the phone.
- **Tests:** from the project folder, with the venv active: `python -m pytest -q`. Two WebSocket tests skip unless you also installed `requirements-optional.txt`; that is expected on a default install.

## Live data (Upstox)

`DATA_PROVIDER=upstox` swaps the synthetic market for real Upstox data. Mock mode stays the default and is
unchanged (`DATA_MODE` still works as an alias). The header badge always shows where the numbers come
from: **UPSTOX LIVE**, **UPSTOX · MARKET CLOSED / LAST SESSION**, **MOCK DATA** or a red **MOCK FALLBACK**.

### 1. Get credentials (once)
1. Log in at https://account.upstox.com/developer/apps and create an app.
2. Set the app's **Redirect URL** to exactly `http://127.0.0.1:8000/auth/upstox/callback`.
3. Copy the **API Key** and **API Secret**.

### 2. Fill in `.env`
```bash
cp .env.example .env      # if you have not already
```
```ini
DATA_PROVIDER=upstox
UPSTOX_API_KEY=<API key>
UPSTOX_API_SECRET=<API secret>
UPSTOX_REDIRECT_URI=http://127.0.0.1:8000/auth/upstox/callback
UPSTOX_ACCESS_TOKEN=          # leave blank when you use option a or b below
```
`.env` and `var/` (token file, caches) are git-ignored. The app never logs the token or the secret.

### 3. Generate a token every trading day
Upstox access tokens expire at about **03:30 IST the next day**. Pick one:
- **a) In the browser:** start the app, open http://127.0.0.1:8000/auth/upstox/login, log in to Upstox.
  The callback saves the token to `var/upstox_token.json` (mode 0600). The next refresh picks it up, so no restart.
- **b) From the terminal:** `.venv/bin/python scripts/upstox_login.py`. It opens the login page; paste the
  URL you land on (or use `--listen` with the app stopped to catch it on port 8000). It saves the same token
  file (`--write-env` also writes `.env`).
- **c) Manual:** click **Generate** on your app in the developer dashboard, paste the token into
  `UPSTOX_ACCESS_TOKEN` and restart. A token in `.env` takes precedence over the token file.

When the token is missing or expired, refreshes fail with a clear message ("token expired or invalid ...
regenerate it ...") in `/health`, and the dashboard keeps the last good data with a red banner.

### 4. Verify, then run
```bash
.venv/bin/python scripts/upstox_check.py          # token, keys, RELIANCE LTP quote, candle counts, future OI, chain size
.venv/bin/uvicorn app.main:app --port 8000
curl -s localhost:8000/health | python3 -m json.tool   # data_source.source == "upstox", provider_status, symbol_errors
```
The first live refresh downloads the instrument master (~2 MB) and a day of history for ~115 instruments
(roughly 180 API calls; 30-60 s). Later refreshes take a few seconds.

### What is fetched
| Data | Endpoint | When |
|---|---|---|
| Instrument keys | public `NSE.json.gz` instrument master | once per day after `UPSTOX_INSTRUMENTS_REFRESH_AFTER` (06:00 IST), cached in `var/upstox_cache/` |
| Prior 5m candles (stocks, futures, Nifty future, VIX, sector indexes) | `GET /v3/historical-candle/{key}/minutes/5/{to}/{from}` | once per day (28 days) |
| Daily candles (260+ sessions) | `GET /v3/historical-candle/{key}/days/1/{to}/{from}` | once per day |
| Today's 5m candles (incl. futures OI) | `GET /v3/historical-candle/intraday/{key}/minutes/5` | every refresh |
| Live LTP + previous close (display) | `GET /v3/market-quote/ltp` (batched, ≤500 keys) | every refresh, 1 call |
| Option chain with OI, bid/ask, IV, greeks | `GET /v2/option/chain?instrument_key=<stock>&expiry_date=` | nearest 2 monthly expiries, every `UPSTOX_CHAIN_REFRESH_SECONDS` (300 s) |
| Live ticks (optional) | WebSocket Market Data Feed V3 | streaming, display only |

The **Nifty** series is the near-month Nifty future (it has volume and OI), as the engine expects. Stock futures
roll to the next month on expiry day. Only closed 5m candles are used. The forming candle is dropped.

**Option-chain OI baseline (09:30).** The first chain fetched between 09:30 and 09:45 IST becomes the
day's baseline and is saved to `var/upstox_cache/oi_baseline_<date>.json`, so it survives restarts. If the
app was not running then, the baseline is the **prior-day OI** that Upstox returns (`prev_oi`). Each stock's
detail panel shows which one was used under "Data notes".

**IV Rank.** Upstox has no IV history endpoint. The app stores each stock's ATM IV once per session in
`var/upstox_cache/iv_history.json`. Until `UPSTOX_IV_RANK_MIN_DAYS` (60) sessions exist, IV Rank is an
HV20-percentile proxy, shown as "(proxy)".

**Market hours.** Outside 09:15-15:30 IST, on weekends and on holidays, the app shows the last completed
session, labelled "market closed, showing last session YYYY-MM-DD".

### Failure handling
- **Per symbol:** a symbol with no candles or no history is left out and listed in `symbol_errors` (in
  `/health`, `/stocks`, and on the header badge's tooltip). If only its futures or chain fail, the symbol stays,
  those strategies return NA ("Data missing"), and the reason appears in its Data notes.
- **HTTP:** 401 → `UpstoxAuthError` ("token expired or invalid ... regenerate"), never retried, aborts the
  refresh. 429, 5xx and network errors → retried with exponential backoff (`Retry-After` wins), then typed
  `UpstoxRateLimitError` / `UpstoxServerError` / `UpstoxNetworkError`. Other 4xx → `UpstoxRequestError` with the UDAPI code.
- **Rate limits:** the client keeps one limiter per Upstox API (docs: 50/s, 500/min, 2000/30 min per API
  per user; exceeding them can suspend the app). It uses a per-second token bucket plus exact sliding-window
  caps for the minute and 30-minute windows (`UPSTOX_RATE_*`, default 20/400/1800). At 150 s refreshes the
  intraday-candle API uses about 1,400 calls per 30 min, so do not lower `REFRESH_SECONDS` much below
  120 with all 50 symbols. If you do, the limiter makes the refresh wait instead of breaking the quota.
- **No silent mock data:** `UPSTOX_FALLBACK_TO_MOCK=false` (default) means a failed live refresh shows an error
  and keeps the last live data. With `true`, synthetic data is served but labelled `mock_fallback`
  everywhere (`data_source`, a red badge and a banner) and `/health` reports `degraded`.

### WebSocket (optional, display only)
`UPSTOX_WEBSOCKET_ENABLED=true` (plus `.venv/bin/pip install -r requirements-optional.txt`) streams ticks from
the Market Data Feed V3. Modes: `ltpc`, `full` (5-level depth, OI, IV, greeks), `option_greeks`, and
`full_d30` (30-level depth, **Upstox Plus only**). `UPSTOX_WEBSOCKET_OPTION_GREEKS=true` also streams the
near-expiry ATM CE/PE per stock. Ticks appear as `live` in `/stocks` (small grey number under LTP) and in the
detail panel. Strategies still evaluate closed 5m REST candles, so signals stay deterministic and a dropped
socket never changes a colour. The connection uses `websockets` with normal TLS verification. Only the SDK's
generated protobuf module is used, because SDK 2.31.0's own streamer disables certificate checks.

### SDK vs httpx
The app calls the REST API directly with `httpx` and does not use the official `upstox-python-sdk`. It needs
only about six read-only GET endpoints. httpx was already a dependency, it lets the tests run fully offline
with `httpx.MockTransport`, and it gives direct control of rate limiting, retries and error types. The SDK
is optional and only provides the protobuf decoder for the WebSocket.

### Limitations
- Daily token: someone has to log in each trading day. Upstox also offers a semi-automated "access token
  request" flow with approval on your phone; it is not wired in.
- Rate limits cap how often you can refresh 50 stocks (see above). The limiter waits rather than breaking the quota.
- Stock option chains: `/v2/option/chain` documents any underlying key and works for indexes. Per-stock
  coverage could not be checked without credentials. An empty chain makes chain strategies NA for that
  stock, with a note.
- IV Rank needs local history (60+ sessions). Until then it is a proxy.
- F&O ban list and results calendar are not provided by Upstox. Both stay empty in live mode, so those gates
  always pass. Add NSE sources before relying on them.
- Exchange holidays are not modelled. A holiday appears as "last session".
- The OI baseline is only "true 09:30" if the app was running between 09:30 and 09:45.

### Upstox API references (verified Nov 2026)
- Authentication / authorize / token: https://upstox.com/developer/api-documentation/authentication ·
  https://upstox.com/developer/api-documentation/authorize · https://upstox.com/developer/api-documentation/get-token
- Historical candles v3: https://upstox.com/developer/api-documentation/v3/get-historical-candle-data
- Intraday candles v3: https://upstox.com/developer/api-documentation/v3/get-intra-day-candle-data
- LTP v3: https://upstox.com/developer/api-documentation/ltp-v3 · OHLC v3: https://upstox.com/developer/api-documentation/get-market-quote-ohlc-v3 ·
  Full quote: https://upstox.com/developer/api-documentation/get-full-market-quote · Option Greeks: https://upstox.com/developer/api-documentation/option-greek
- Option chain: https://upstox.com/developer/api-documentation/get-pc-option-chain · Option contracts: https://upstox.com/developer/api-documentation/get-option-contracts
- Instruments: https://upstox.com/developer/api-documentation/instruments
- WebSocket feed v3: https://upstox.com/developer/api-documentation/v3/get-market-data-feed ·
  authorize: https://upstox.com/developer/api-documentation/get-market-data-feed-authorize-v3 ·
  SDK streamer: https://upstox.com/developer/api-documentation/streamer-function
- Rate limits: https://upstox.com/developer/api-documentation/rate-limiting
- Also available but not used: PCR https://upstox.com/developer/api-documentation/get-pcr and change-in-OI
  https://upstox.com/developer/api-documentation/get-change-oi (day-level, so they cannot replace the 09:30 baseline).

## Rules implemented
- **Bias / colour layer:** all 14 strategies emit a state. NA is always excluded. The live rule is
  in `/health` and `/stocks` as `rule` (and in the dashboard header). Defaults (`COLOR_PRESET=balanced`):
  GREEN when bullish/fired >= 0.60, bearish/fired <= 0.10, fired >= 5 and active >= 9. RED is the
  mirror. Neutrals do not count in the denominator. `COLOR_PRESET=strict` restores the original rule
  (bullish/active >= 0.70, bearish/active <= 0.10, active >= 9). `COLOR_MAJORITY_PCT`,
  `COLOR_MAX_OPPOSITE_PCT`, `COLOR_MIN_ACTIVE`, `COLOR_DENOMINATOR` (`all_active` or `fired_only`)
  and `COLOR_MIN_FIRED` override the preset field by field. Percentages may be `0.60` or `60`.
- **Entry layer:** Entry Possible requires all of these:
  - a decisive bias, evaluated with its *own* rule (`ENTRY_BIAS_PRESET`, default `strict`). Loosening
    the dashboard colour does not loosen this gate. Set `ENTRY_BIAS_PRESET=follow_color` to reuse
    the dashboard rule, or `balanced` to match the new defaults.
  - not in the F&O ban list
  - no results the session before, on the day, or the session after
  - daily entry and loss limits not hit
  - an entry window (09:45-11:30 or 13:30-14:30), or midday with rvol5 >= 2
  - Nifty state not opposite to the trade
  - India VIX not up 10% or more on the day
  - at least 2 of the 7 entry triggers fired in the same direction within the last 3 closed 5m bars
  - a trigger candle on the last bar with rvol5 >= 1.5 and body >= 60%
  - IV Rank <= 80 (spread instead of a single leg when IV Rank > 50)
  - a liquid ATM or 1-ITM contract with DTE >= 7, spread <= 3% of mid, OI >= 1000 and volume >= 200
  Every check is returned in `entry.checks`, with failures listed in `entry.blocked_by`.
- All thresholds are read from the `params` blocks in the spec. Edit the JSON (or
  `/workspace/options-strategy-research/build_spec.py`) to tune them.


## Signal history and relative strength vs Nifty

Both features are optional (`HISTORY_ENABLED` and `RS_ENABLED`, both default true) and sit on top of
the existing evaluation. They do **not** change strategy votes, the colour rule, or Entry Possible.

### Signal history
After every successful refresh the service keeps the last `HISTORY_LENGTH` (default 6) evaluation
snapshots per stock, in memory (a deque). Each row records the IST timestamp, bias counts, colour,
entry flag (`CALL ENTRY` / `PUT ENTRY` / none), a short note, and the strategy ids that were Bullish
or Bearish.

`HISTORY_DEDUPE_SAME_BAR=true` (default) is there so a 150-second polling loop does not flood the
timeline: if the last *closed* 5m bar (`as_of`) has not moved, the existing row's timestamp is updated
instead of appending. Set it to `false` if you want a row per refresh regardless. Optional
`HISTORY_PERSIST=true` writes `var/signal_history.json` after each refresh so a restart in the same
session can reload the timeline; this is not a long-term database.

API: `GET /stocks/{symbol}` includes `history` (newest first). `GET /stocks/{symbol}/history` returns
the same list on its own. `GET /stocks` rows include a compact `trend` array of the last N colours,
oldest first, drawn as dots next to the symbol.

In the detail panel the timeline sits below the strategies. Click a row to expand the Bullish and
Bearish strategy names at that time. Notes include things like `CALL ENTRY: ORB 30`, `Bias only`, or
`Color changed GREY→GREEN`.

In mock mode you can walk the clock without restarting: `POST /refresh?sim_time=10:35` (HH:MM, mock
only). That is how to fill several history rows for a demo.

### Relative strength vs Nifty (display metric)
`rs_pct` is the stock's % change today minus Nifty's % change today, both vs the previous close.
`RS_THRESHOLD_PCT` (default 0.3) classifies it as Outperforming, Underperforming or In line.

- Mock mode uses the same closed 5m series as `change_pct`, and the mock Nifty series (the near-month future).
- Upstox mode prefers the LTP batch: the stock's `last_price` / `cp`, and the **Nifty 50 index** quote
  (not the future). If a quote is missing it falls back to the closed-candle series.

This is **not** strategy #10 (Relative Strength vs Nifty & sector). That strategy *votes*: it also
requires the stock and Nifty to be on the same side of VWAP, a minimum RS from the spec, and the
sector index to agree, and it returns Neutral when the stock is decoupled from Nifty. The badge is a
raw day-vs-day number for the list and the detail header, and is called out as display-only in the
tooltip.

The main table has a sortable **vs Nifty** column (`+1.2% vs Nifty`, coloured) and an optional Out /
Under / In line filter. The detail panel repeats it as a KPI.


## Paper Trade / Journal
A personal, paper-only trade log so you can mark how a signal played out later. The app never
places real orders. This is separate from the in-memory `PaperLedger` used by the daily entry
limits.

`JOURNAL_ENABLED` defaults to true. `GET /health` includes `journal_enabled` so the UI can hide
the button and the Journal tab when it is off; the `/journal` endpoints then return 404.

**Log a trade.** In the stock detail panel (click a row in the Signals table) a **Log Paper Trade**
button sits under the Entry Possible block. It opens a small form: Direction (CALL / PUT, prefilled
from the current Entry flag, or from the bias majority if there is no entry — you can still change
it), an optional note, and an optional current premium. On save the server captures the symbol,
direction, IST timestamp, bias summary (e.g. `8B/1Be/5N`), colour, Entry Possible status (and
entry type when there is one), RS vs Nifty (pct + label), the note, the premium, and the data
provider (`mock` / `upstox`). The client is not allowed to set those snapshot fields.

Trades are written immediately to `var/journal.json` (`JOURNAL_FILE`), with an atomic replace, so
they survive a restart.

**Journal tab.** Next to the countdown in the header: **Signals | Journal**. The Journal view is a
table, newest first: Time, Stock, Direction, Bias, RS, Status (Open/Closed), Result
(Win/Loss/Scratch/—), Notes, Premium. Filter by Today / All days and Open / Closed / All.

**Close a trade.** On an Open row, Close lets you set Result (Win / Loss / Scratch), edit a final
note, and optionally enter an exit time, a rough P&L, and an exit premium. Setting a result marks
the trade Closed and is saved to the same JSON file. Delete (with a confirm) is also available.

**Stats** at the top of the Journal page: total, open vs closed, win / loss / scratch counts, and
win rate of closed trades (`wins / closed`; scratches count in the denominator). Shown as — when
nothing is closed yet.

API: `GET` / `POST /journal`, `GET /journal/stats`, `PATCH` / `DELETE /journal/{id}`.
`GET /journal?day=today|all&status=open|closed|all`.

## Placeholders that need real values
| What | Where | Notes |
|---|---|---|
| Upstox API key / secret / redirect URI | `.env` | Only for `DATA_PROVIDER=upstox` (see "Live data") |
| Upstox access token | token file via login helper, or `.env` `UPSTOX_ACCESS_TOKEN` | Expires ~03:30 IST daily |
| Nifty 50 constituents and sectors | `app/data/nifty50_constituents.json` | **Verify** against NSE's current list. `approx_price` is only a mock seed |
| F&O ban list, results calendar | provider | Mock leaves the ban list empty and puts random results dates on about 6% of symbols. Real sources are NSE publications |
| IV Rank history | `var/upstox_cache/iv_history.json` | Live mode stores daily ATM IV; HV20-percentile proxy (`iv_rank_is_proxy`) until 60 sessions |
| Lot sizes | not used yet | Read the live NSE market-lot file when you add sizing |
| Exchange holidays | `app/market_calendar.py` | Not modelled. Expiry holiday shifts are also ignored |

## One-month strategy backtest

This is a **separate** tool. It does not change the live app's strategies, colour rule, entry-bias rule, or live Entry Possible behaviour. It replays the same engine (`evaluate_snapshot`) on historical 5-minute bars and grades signals on the **underlying** price. Option P&L is not computed, because there is no historical option-premium series in this data set. The option-chain strategy is always `NA` (`no historical data`); chains are never synthesized.

Historical option chains do not exist, so the replay skips **only** the liquid-contract check. Every other Entry Possible gate (bias, time window, Nifty, VIX, triggers, candle strength, IV rank, ban, results, daily limits) is the live gate. The live app still requires a liquid contract. `summary.txt` and `trades_entry.csv` (`contract_check=skipped`) record that skip.

From the repo root, with a valid Upstox token already in `var/upstox_token.json` (or `UPSTOX_ACCESS_TOKEN` in `.env`):

```bash
python scripts/backtest.py --days 22
```

Stop the live app during the first download. The live process and this download do not share a rate limiter, so they share the Upstox budget unless you cap this process with `--max-rps` and `--concurrency`. A shared budget is what dropped sector series on the first real run.

That window ends at the last weekday strictly before today (Asia/Kolkata). Upstox bars are cached in `var/backtest_cache/` (warmup start, replay start and replay end are stored in the cache meta and must cover the request). Mock runs write to `var/backtest_cache/mock/` and do not replace that cache. A cache whose source does not match the request is ignored, and `--source auto` never adopts a mock cache. A **complete** cache (the stored window covers the request, and each required series has bars on most replay weekdays) makes zero API calls on a rerun, including when the token is missing or expired. A series that was tried and failed is recorded and does not lock the cache; it is retried only with `--refetch-missing` or `--force-fetch`. Moving the end date extends the series instead of re-downloading the whole window. If a previous run left holes, fill them explicitly with:

```bash
python scripts/backtest.py --days 22 --refetch-missing
```

`--refetch-missing` is also what downloads stock-futures series (`oi_buildup_futures`). They are not fetched on a normal run. Reports land in `var/backtest_out/`:

- `summary.txt` — starts with a **DATA COMPLETENESS** section (per-series session coverage, thin series such as a futures frame that only has one day, tried-and-failed series, and the strategies they affect), then fire-rates, an entry-gate funnel, Entry Possible frequency and win rates, a bucket for bars with exactly one entry trigger that fired on that bar, breakdowns by time of day and direction, and a per-strategy table with ATR win rate, percent-rule win rate, and average MFE/MAE. Excluded sessions (weekends, and days with fewer than `--min-session-bars` five-minute bars; a normal session has 75, which drops Diwali Muhurat) are listed with the reason. An excluded day is not replayed, but its daily bar stays in the history, so the next session's PDH/PDL, CPR and gap still treat it as the previous day, the same way the live app does.
- `trades_entry.csv` — one row per de-duplicated Entry Possible trade, graded on the underlying (signal-bar close, next-open sensitivity, ATR and percent races, +15/+30/+60m, 15:15, MFE/MAE). `contract_check` is `skipped`.
- `trades_except_triggers.csv` — the same grading for bars whose only miss is the trigger count: exactly one entry trigger, and it fired on that bar
- `near_entries.csv` — every bar that passed the entry-bias rule and then failed a later gate, with the first gate that failed. `passed_gates` stops at that failure. The contract check is `skipped`, not passed.
- `trades_strategy.csv` — one row per de-duplicated individual strategy fire
- `bars.csv` — every evaluated symbol-bar
- `config.json` — the exact grading knobs used

Useful flags: `--end-date YYYY-MM-DD`, `--symbols RELIANCE,TCS`, `--atr-target 1.0 --atr-stop 1.0`, `--pct-target 0.5 --pct-stop 0.3`, `--cooldown-bars 0`, `--min-session-bars 60`, `--max-rps 2 --concurrency 2`, `--source mock` (offline, uses the synthetic provider and its own cache folder), `--force-fetch` (ignore the cache and download everything again), `--refetch-missing` (download only what the cache lacks, including stock futures and previously failed series). A first Upstox run downloads about two months of 5m bars (replay plus warm-up) and about a year of daily bars, and respects the existing client rate limiter and the 1-month-per-call 5m cap. Empty monthly chunks are logged instead of being merged in silence. `var/` is gitignored.

Without a usable token, and without an Upstox cache that covers the window, the command exits with instructions instead of inventing results. A covering Upstox cache still runs with no token.

## Project structure
```
app/
  main.py              FastAPI app: serves frontend at /, API at /health /stocks /refresh /journal
  config.py            pydantic-settings (env / .env)
  models.py            pydantic response models
  service.py           provider + engine + in-memory cache, history, RS attach, journal store
  history.py           per-stock evaluation ring buffer (optional persist)
  rel_strength.py      display-only RS vs Nifty (does not vote)
  journal.py           paper-trade journal (JSON persist, no real orders)
  market_calendar.py   session bars, monthly/weekly expiry helpers
  engine/
    spec.py            loads the JSON spec
    indicators.py      EMA, ATR, ADX, Supertrend, RSI, MACD, Bollinger, VWAP
    context.py         per-instrument 5m/15m/60m/daily frames + indicator cache
    strategies.py      the 14 evaluators
    color_rule.py      colour presets (strict / balanced) and the entry-bias rule
    aggregate.py       bias colour, Entry Possible gate, contract picker, paper ledger
    runner.py          evaluates a snapshot for all symbols
  backtest/            one-month replay + grading (does not change live rules)
  providers/
    base.py            provider interface + data contracts
    mock.py            seeded synthetic market (default)
    upstox.py          UpstoxProvider (snapshot assembly, history cache, chains, fallback-safe errors)
    upstox_client.py   httpx client: typed errors, per-API rate limiter, retry/backoff
    upstox_instruments.py  instrument master download/cache + key resolution
    upstox_auth.py     OAuth URL, code->token exchange, token file
    upstox_stream.py   optional WebSocket V3 tick feed (protobuf)
scripts/
  upstox_login.py      daily token helper (CLI)
  upstox_check.py      live connectivity check (RELIANCE quote + candle counts)
  backtest.py          one-month strategy backtest (see section above)
  data/
    nifty50_strategy_spec.json
    nifty50_constituents.json
frontend/              static dashboard (no build step)
    index.html, styles.css, app.js
tests/                 pytest: spec, bias rules, strategies, entry gate, API, GET /, Upstox (offline, MockTransport)
docs/                  optional headless screenshots of the dashboard
```

The dashboard (`frontend/`) is a self-contained vanilla HTML/JS/CSS page: a sortable, filterable table of all 50 stocks (colour, bias counts, ENTRY badge, sector, LTP, change), auto-refresh every 150 seconds with a countdown, a manual Refresh button that calls `POST /refresh`, and a side panel (Esc or close) with every strategy, gate checks, the contract suggestion, and a Log Paper Trade form. A Journal tab in the header lists paper trades and stats. Dark mode is the default, with a light toggle.


## Known simplifications
See the docstrings at the top of `aggregate.py` and `strategies.py`. In short:
- Sector-index "above VWAP" uses "above day open", because index series have no volume.
- The squeeze state persists after a break until a 15m close back through the middle band.
- A wide CPR is always Neutral.
- The Nifty-index variants (breadth version of strategy 10, Nifty options) are not built yet.
- The daily entry limits use an in-memory `PaperLedger` that starts at zero. The app never places real orders; the Journal is a manual paper log only.
