"""CLI: python scripts/backtest.py --days 22"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, time
from pathlib import Path

from ..config import PROJECT_DIR, Settings, get_settings
from ..engine.spec import load_spec
from .config import BacktestConfig, default_end_date
from .fetch import cache_covers, cache_dir_for, credential_status, load_or_fetch, store_from_mock
from .replay import replay
from .report import write_reports
from .store import BarStore


def _parse_date(s: str) -> date:
    return date.fromisoformat(s)


def _parse_time(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Replay the live Nifty signal engine over about one month of 5m bars "
                    "and grade Entry Possible / strategy fires on the underlying. "
                    "Does not change live-app thresholds. Does not compute option P&L.",
    )
    p.add_argument("--days", type=int, default=22, help="Number of weekday sessions to replay (default 22)")
    p.add_argument("--end-date", type=_parse_date, default=None,
                   help="Last replay session (YYYY-MM-DD). Default: last weekday strictly before today (IST).")
    p.add_argument("--source", choices=("auto", "upstox", "mock"), default="auto",
                   help="auto uses Upstox when a token is present, otherwise exits with run instructions.")
    p.add_argument("--cache-dir", type=Path, default=PROJECT_DIR / "var" / "backtest_cache")
    p.add_argument("--out-dir", type=Path, default=PROJECT_DIR / "var" / "backtest_out")
    p.add_argument("--symbols", type=str, default="",
                   help="Optional comma-separated subset (e.g. RELIANCE,TCS). Default: all 50.")
    p.add_argument("--atr-target", type=float, default=1.0)
    p.add_argument("--atr-stop", type=float, default=1.0)
    p.add_argument("--pct-target", type=float, default=0.5)
    p.add_argument("--pct-stop", type=float, default=0.3)
    p.add_argument("--cooldown-bars", type=int, default=0)
    p.add_argument("--from-bar", type=_parse_time, default=time(9, 20))
    p.add_argument("--to-bar", type=_parse_time, default=time(15, 25))
    p.add_argument("--exit-time", type=_parse_time, default=time(15, 15))
    p.add_argument("--force-fetch", action="store_true", help="Ignore the cache and hit the API again.")
    p.add_argument("--refetch-missing", action="store_true",
                   help="Keep cached series and download only what is still missing "
                        "(including stock futures). A partial cache is never treated as complete.")
    p.add_argument("--min-session-bars", type=int, default=60,
                   help="Drop sessions with fewer than this many 5m bars (a normal session has 75). "
                        "Weekend dates are always dropped. Default 60.")
    p.add_argument("--max-rps", type=float, default=0,
                   help="Cap historical requests per second in this process. "
                        "0 keeps only the client's own limiter. The live app does not share that limiter.")
    p.add_argument("--concurrency", type=int, default=0,
                   help="Max in-flight historical requests for this download. 0 keeps the provider default.")
    p.add_argument("--log-level", default="INFO")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    # The running app stays on whatever DATA_PROVIDER the user has; the backtest does not
    # mutate process-wide settings except by reading colour / entry-bias presets from them.
    cfg = BacktestConfig(
        days=args.days,
        end_date=args.end_date or default_end_date(),
        cache_dir=args.cache_dir,
        out_dir=args.out_dir,
        source=args.source,
        bar_from=args.from_bar,
        bar_to=args.to_bar,
        exit_time=args.exit_time,
        atr_target=args.atr_target,
        atr_stop=args.atr_stop,
        pct_target=args.pct_target,
        pct_stop=args.pct_stop,
        cooldown_bars=args.cooldown_bars,
        symbols=[s.strip().upper() for s in args.symbols.split(",") if s.strip()] or None,
        force_fetch=args.force_fetch,
        refetch_missing=args.refetch_missing,
        min_session_bars=args.min_session_bars,
        max_rps=args.max_rps,
        concurrency=args.concurrency,
    )
    creds = credential_status(settings)
    source = args.source
    if source == "auto":
        # Only an Upstox cache counts. A mock cache must not become the live run.
        cached = None if args.force_fetch else BarStore.load(cache_dir_for(cfg))
        cache_ok = cache_covers(cached, cfg)
        if cache_ok:
            source = "upstox"
        elif creds["usable"]:
            source = "upstox"
        else:
            _print_need_token(creds, cfg)
            return 2
    cfg.source = source  # type: ignore[assignment]

    if source == "upstox" and not creds["usable"]:
        cached = None if args.force_fetch else BarStore.load(cache_dir_for(cfg))
        cache_ok = cache_covers(cached, cfg)
        if not cache_ok:
            _print_need_token(creds, cfg)
            return 2

    logging.info("backtest %s days ending %s source=%s", cfg.days, cfg.end_date, cfg.source)
    store = load_or_fetch(settings, cfg)
    spec = load_spec(settings.SPEC_PATH)
    result = replay(store, spec, cfg, settings)
    extra = {
        "data_source": store.meta.get("source"),
        "nifty_source": store.meta.get("nifty_source"),
        "cache_hit": store.meta.get("cache_hit", False),
        "token": "present" if creds["usable"] else creds["reason"],
    }
    if store.meta.get("warnings"):
        extra["fetch_warnings"] = len(store.meta["warnings"])
    if store.meta.get("refetched_series"):
        extra["refetched_series"] = ", ".join(store.meta["refetched_series"])
    out = write_reports(result, cfg, extra)
    summary = (out / "summary.txt").read_text()
    sys.stdout.write(summary)
    sys.stdout.write(f"\nWrote reports to {out}\n")
    return 0


def _print_need_token(creds: dict, cfg: BacktestConfig) -> None:
    sys.stderr.write(
        "No usable Upstox token was found on this machine, so the live one-month "
        "backtest was not run. The tool itself is installed and the mock/fixture tests cover it.\n\n"
        f"  .env present: {creds['env_file_present']}\n"
        f"  token file present: {creds['token_file_present']} "
        f"({creds['token_file_bytes']} bytes)\n"
        f"  UPSTOX_ACCESS_TOKEN set: {creds['access_token_env_set']}\n"
        f"  reason: {creds['reason']}\n\n"
        "On the laptop where the app is already logged in to Upstox (token in "
        "var/upstox_token.json, or UPSTOX_ACCESS_TOKEN in .env), from the repo root run:\n\n"
        "  python scripts/backtest.py --days 22\n\n"
        "That defaults to the last completed weekday before today, caches bars in "
        "var/backtest_cache/ (a complete cache makes zero API calls), and writes reports to "
        "var/backtest_out/ (summary.txt, trades_entry.csv, trades_except_triggers.csv, "
        "near_entries.csv, trades_strategy.csv, bars.csv).\n"
        "Stop the live app during the first download so the two processes do not share "
        "the Upstox rate budget. If a previous run left holes (for example missing sector "
        "series), rerun and fetch only what is missing:\n\n"
        "  python scripts/backtest.py --days 22 --refetch-missing\n\n"
        "A first run downloads about two months of 5m bars (replay + warm-up) plus about a "
        "year of daily bars, and will take a while because of Upstox rate limits. "
        "Failed series are retried with backoff.\n"
        "Do not commit var/backtest_cache or var/backtest_out — they are gitignored under var/.\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
