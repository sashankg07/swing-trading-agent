"""
Multi-agent registry for trading-domain features.

Each agent owns a slice of the product (positions, signals, options, congress, …).
The orchestrator routes work to registered agents without coupling Flask routes to
every implementation detail.

Registered agents today:
- positions_monitor  → agent_orchestrator (hourly stance / chat)
- trade_log          → trade_log (IB executions FIFO)
- watchlist          → watchlist_agent
- options            → options_agent
- congress           → agents.congress.orchestrator (daily report pipeline)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class TradingAgent:
    id: str
    name: str
    description: str
    domain: str
    start_background: Callable[[], None] | None = None
    health: Callable[[], dict[str, Any]] | None = None


_registry: dict[str, TradingAgent] = {}


def register(agent: TradingAgent) -> None:
    _registry[agent.id] = agent


def get(agent_id: str) -> TradingAgent | None:
    return _registry.get(agent_id)


def list_agents() -> list[TradingAgent]:
    return list(_registry.values())


def start_all_background() -> None:
    for agent in _registry.values():
        if agent.start_background:
            try:
                agent.start_background()
            except Exception:
                pass


def health_snapshot() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for agent in _registry.values():
        if agent.health:
            try:
                out[agent.id] = agent.health()
            except Exception as exc:
                out[agent.id] = {"ok": False, "error": str(exc)}
        else:
            out[agent.id] = {"ok": True, "note": "no health hook"}
    return out


def bootstrap_default_agents() -> None:
    """Register built-in agents (idempotent)."""
    if _registry:
        return

    import agent_orchestrator
    import options_agent
    import positions
    import position_store
    import trade_log
    import watchlist_agent

    register(
        TradingAgent(
            id="positions_monitor",
            name="Position monitor",
            description="Technical / macro / decision pipeline for open positions.",
            domain="positions",
            health=lambda: {
                "open": len(positions.get_state().get("positions", [])),
                "data_source": positions.get_state().get("data_source"),
                "pending_close_prices": position_store.pending_close_count(),
            },
        )
    )
    register(
        TradingAgent(
            id="trade_log",
            name="Trade log",
            description="IB execution ingest and FIFO closed-trade ledger.",
            domain="executions",
            start_background=trade_log.start_background_trade_sync,
            health=trade_log.get_sync_status,
        )
    )
    register(
        TradingAgent(
            id="watchlist",
            name="Watchlist",
            description="Yahoo quotes, breakout alerts.",
            domain="watchlist",
            start_background=watchlist_agent.start_background,
            health=lambda: {"entries": len(watchlist_agent.get_snapshot().get("entries", []))},
        )
    )
    register(
        TradingAgent(
            id="options",
            name="Options",
            description="Expected move and chain summaries.",
            domain="options",
            health=lambda: {"status": "on_demand"},
        )
    )
    register(
        TradingAgent(
            id="congress",
            name="Congress trades",
            description="Scrape → analytics → writer report pipeline.",
            domain="research",
            health=lambda: {"status": "on_demand"},
        )
    )
