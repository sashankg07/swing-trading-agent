from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass
class Trade:
    """Normalized congressional-style trade row."""

    ticker: str
    politician: str
    transaction: str  # e.g. Purchase, Sale, Exchange
    filed_date: date | None
    chamber: str | None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class TickerScore:
    ticker: str
    member_count: int
    buy_count: int
    sell_count: int
    trade_count: int
    ytd_return_pct: float | None
    one_year_return_pct: float | None
    sample_politicians: list[str]


@dataclass
class DailyReport:
    generated_at: datetime
    trades_ingested: int
    top_tickers: list[TickerScore]
    narrative: str
    data_source_note: str
    subscription_note: str
    output_path: str | None = None
