"""Chain scraper → analytics → writer; optionally persist markdown report."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from agents.congress.agents.analytics import run_analytics
from agents.congress.agents.scrape import run_scraper
from agents.congress.agents.writer import run_writer
from agents.congress.bus import AgentBus
from agents.congress.types import DailyReport


def run_daily_pipeline(*, write_report: bool = True) -> DailyReport:
    bus = AgentBus()
    trades = run_scraper(bus)
    if not trades:
        bus.publish("ranked_tickers", [])
        bus.publish("ingest_meta", bus.get("ingest_meta") or {"count": 0, "csv_used": False, "quiver_used": False})
        bus.publish("analytics_meta", {"total_tickers": 0, "yf_used": False})
        report = run_writer(bus)
    else:
        run_analytics(bus)
        report = run_writer(bus)

    if write_report:
        out_dir = Path(os.environ.get("CONGRESS_REPORT_DIR", "congress_reports"))
        out_dir.mkdir(parents=True, exist_ok=True)
        day = report.generated_at.strftime("%Y-%m-%d")
        path = out_dir / f"report_{day}.md"
        path.write_text(_render_markdown(report), encoding="utf-8")
        report.output_path = str(path.resolve())
        bus.publish("report_path", report.output_path)

    return report


def _render_markdown(r: DailyReport) -> str:
    lines = [
        f"# Congressional activity report — {r.generated_at.strftime('%Y-%m-%d %H:%M')}",
        "",
        r.narrative,
        "",
        "---",
        "",
        "**Data**",
        "",
        r.data_source_note,
        "",
        "**Subscriptions / paid services**",
        "",
        r.subscription_note,
        "",
        "_Not financial advice. Disclosures can be delayed (e.g. STOCK Act windows); verify filings._",
    ]
    return "\n".join(lines)
