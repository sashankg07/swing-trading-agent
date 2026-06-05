#!/usr/bin/env python3
"""
End-of-day congressional activity report.

Environment (free path by default):
  CONGRESS_TRADES_CSV   Path or https URL to a CSV with columns like ticker, politician, transaction, date
  CONGRESS_REPORT_DIR   Output folder (default: congress_reports)
  CONGRESS_TOP_N        How many tickers in the brief (default: 15)
  CONGRESS_USE_YFINANCE Set to 0 to skip Yahoo Finance returns (no yfinance needed)

Optional paid / keys:
  QUIVER_API_KEY        Quiver Quantitative API token (typically paid plan)
  ANTHROPIC_API_KEY     If set, narrative uses Claude; otherwise a template summary

Schedule (example, macOS/Linux — after US market close):
  0 21 * * 1-5 cd /path/to/nivesha-swing-trading-bot && \\
    CONGRESS_TRADES_CSV=/path/to/trades.csv ./venv/bin/python run_congress_daily.py
  (Adjust time zone: 21:00 UTC is ~4pm US Eastern during standard time.)
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.congress.orchestrator import run_daily_pipeline


def main() -> int:
    report = run_daily_pipeline(write_report=True)
    dest = report.output_path or "(not written)"
    print(f"Wrote {dest} — trades={report.trades_ingested}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
