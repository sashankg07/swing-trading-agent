"""Congressional trading agents: ingest → rank → narrate → daily report."""

from agents.congress.orchestrator import run_daily_pipeline

__all__ = ["run_daily_pipeline"]
