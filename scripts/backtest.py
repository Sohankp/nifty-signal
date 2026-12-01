#!/usr/bin/env python3
"""Replay the live Nifty signal engine over about one month of 5m bars.

    python scripts/backtest.py --days 22

See the README section "One-month strategy backtest". Does not change live-app
thresholds and does not compute option P&L.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.backtest.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
