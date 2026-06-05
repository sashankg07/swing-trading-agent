"""Agent C: build narrative (Claude if configured, else deterministic text)."""

from __future__ import annotations

import os
from datetime import datetime

from agents.congress.bus import AgentBus
from agents.congress.subscriptions import COMMON_CAUSE_NOTE, FREE_PATH_NOTE, QUIVER_NOTE
from agents.congress.types import DailyReport, TickerScore


def _template_narrative(top: list[TickerScore], ingest_meta: dict, analytics_meta: dict) -> str:
    if not top:
        return (
            "## Summary\n\nNo trades were ingested. Set **CONGRESS_TRADES_CSV** to a CSV path or URL, "
            "or set **QUIVER_API_KEY** for Quiver’s API. See the subscriptions section in the report footer."
        )

    lines = [
        "## Summary",
        "",
        "Tickers below are ranked using **observed market returns** (approx. 1 year via Yahoo Finance) "
        "when available, then by **congressional buying activity** (buy count weighted by how many "
        "distinct members appeared). This is **not** the same as a member's personal portfolio return "
        "(that would require full position history and timing).",
        "",
        f"- Trades ingested: {ingest_meta.get('count', 0)}",
        f"- Distinct tickers: {analytics_meta.get('total_tickers', 0)}",
        f"- Market returns layer: {'enabled' if analytics_meta.get('yf_used') else 'disabled'}",
        "",
        "## Top tickers",
        "",
    ]
    for i, s in enumerate(top, 1):
        ret = s.one_year_return_pct
        if ret is None:
            ret = s.ytd_return_pct
        ret_s = f"{ret:.1f}%" if ret is not None else "n/a (install yfinance or set CONGRESS_USE_YFINANCE=0)"
        pols = ", ".join(s.sample_politicians) if s.sample_politicians else "—"
        lines.append(
            f"{i}. **{s.ticker}** — ~return {ret_s}; "
            f"buys {s.buy_count}, sells {s.sell_count}, members {s.member_count}; "
            f"sample names: {pols}"
        )
        lines.append("")
    lines.append("### Why these names")
    lines.append("")
    lines.append(
        "Each line ties the ticker to **how often disclosed congressional activity leaned bullish** "
        "(purchases) and how many **different filers** touched the name. When return data exists, "
        "it reflects **the stock's** price change, not verified P&L of any office."
    )
    return "\n".join(lines)


def _claude_narrative(top: list[TickerScore], ingest_meta: dict, analytics_meta: dict) -> str | None:
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        return None
    try:
        from anthropic import Anthropic
    except ImportError:
        return None

    client = Anthropic(api_key=api_key)
    model = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-20250514")
    payload = {
        "ingest": ingest_meta,
        "analytics": analytics_meta,
        "top": [
            {
                "ticker": s.ticker,
                "member_count": s.member_count,
                "buy_count": s.buy_count,
                "sell_count": s.sell_count,
                "ytd_return_pct": s.ytd_return_pct,
                "one_year_return_pct": s.one_year_return_pct,
                "sample_politicians": s.sample_politicians,
            }
            for s in top
        ],
    }
    import json

    user = (
        "You are a research assistant. Given JSON with top congressional-trade-related tickers, "
        "write a concise daily brief (markdown): executive summary, bullet list of tickers with "
        "1–2 sentences each explaining why they surfaced (returns vs. breadth of member buys), "
        "and a short disclaimer that this is not financial advice and disclosures lag trades.\n\n"
        f"JSON:\n{json.dumps(payload, indent=2)}"
    )
    msg = client.messages.create(
        model=model,
        max_tokens=1200,
        system="Be factual; cite only fields present in JSON.",
        messages=[{"role": "user", "content": user}],
    )
    return msg.content[0].text.strip()


def run_writer(bus: AgentBus) -> DailyReport:
    top: list[TickerScore] = bus.require("ranked_tickers")
    ingest_meta = bus.get("ingest_meta") or {}
    analytics_meta = bus.get("analytics_meta") or {}

    narrative = _claude_narrative(top, ingest_meta, analytics_meta) or _template_narrative(
        top, ingest_meta, analytics_meta
    )

    src_bits = []
    if ingest_meta.get("csv_used"):
        src_bits.append("CSV/URL (CONGRESS_TRADES_CSV)")
    if ingest_meta.get("quiver_used"):
        src_bits.append("Quiver API")
    if not src_bits:
        src_bits.append("No data source produced trades (set CONGRESS_TRADES_CSV or QUIVER_API_KEY)")

    data_note = "Data sources used: " + ", ".join(src_bits) + ". " + FREE_PATH_NOTE
    sub_note = QUIVER_NOTE + " " + COMMON_CAUSE_NOTE

    report = DailyReport(
        generated_at=datetime.now(),
        trades_ingested=int(ingest_meta.get("count", 0)),
        top_tickers=top,
        narrative=narrative,
        data_source_note=data_note,
        subscription_note=sub_note,
    )
    bus.publish("daily_report", report)
    return report
