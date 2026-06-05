"""Agent A: gather raw trades from free CSV/URL and/or optional Quiver API."""

from __future__ import annotations

import os

from agents.congress.bus import AgentBus
from agents.congress.sources.ingest_csv import load_trades_from_csv
from agents.congress.sources.ingest_quiver import load_trades_from_quiver
from agents.congress.types import Trade


def run_scraper(bus: AgentBus) -> list[Trade]:
    trades: list[Trade] = []
    csv_src = os.environ.get("CONGRESS_TRADES_CSV", "").strip()
    if csv_src:
        trades.extend(load_trades_from_csv(csv_src))

    quiver_trades = load_trades_from_quiver()
    if quiver_trades:
        trades.extend(quiver_trades)

    bus.publish("raw_trades", trades)
    bus.publish(
        "ingest_meta",
        {
            "csv_used": bool(csv_src),
            "quiver_used": bool(quiver_trades),
            "count": len(trades),
        },
    )
    return trades
