"""Agent B: aggregate by ticker; optional market returns for ranking."""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import date

from agents.congress.bus import AgentBus
from agents.congress.types import TickerScore, Trade


def _is_buy(tx: str) -> bool:
    t = tx.lower()
    return "purchase" in t or "buy" in t or t == "p"


def _is_sell(tx: str) -> bool:
    t = tx.lower()
    return "sale" in t or "sell" in t or t == "s"


def _yfinance_returns(tickers: list[str]) -> dict[str, tuple[float | None, float | None]]:
    try:
        import yfinance as yf  # type: ignore
    except ImportError:
        return {t: (None, None) for t in tickers}

    out: dict[str, tuple[float | None, float | None]] = {}
    today = date.today()
    year_start = date(today.year, 1, 1)

    for sym in tickers:
        ytd: float | None = None
        one_y: float | None = None
        try:
            hist = yf.Ticker(sym).history(period="1y", auto_adjust=True)
            if hist is None or hist.empty or "Close" not in hist.columns:
                out[sym] = (None, None)
                continue
            closes = hist["Close"].dropna()
            if len(closes) < 2:
                out[sym] = (None, None)
                continue
            last = float(closes.iloc[-1])
            first = float(closes.iloc[0])
            one_y = ((last / first) - 1.0) * 100.0 if first else None

            mask = closes.index.map(lambda ts: ts.date() >= year_start)
            sub = closes.loc[mask]
            if len(sub) >= 1:
                first_ytd = float(sub.iloc[0])
                ytd = ((last / first_ytd) - 1.0) * 100.0 if first_ytd else None
        except Exception:
            ytd, one_y = None, None
        out[sym] = (ytd, one_y)

    return out


def run_analytics(bus: AgentBus) -> list[TickerScore]:
    trades: list[Trade] = bus.require("raw_trades")
    by_ticker: dict[str, list[Trade]] = defaultdict(list)
    for tr in trades:
        by_ticker[tr.ticker].append(tr)

    tickers = sorted(by_ticker.keys())
    use_yf = os.environ.get("CONGRESS_USE_YFINANCE", "1").strip() not in ("0", "false", "False")
    yf_map = _yfinance_returns(tickers) if use_yf and tickers else {t: (None, None) for t in tickers}

    scores: list[TickerScore] = []
    for sym, lst in by_ticker.items():
        pols = {t.politician for t in lst}
        buys = sum(1 for t in lst if _is_buy(t.transaction))
        sells = sum(1 for t in lst if _is_sell(t.transaction))
        ytd, one_y = yf_map.get(sym, (None, None))
        scores.append(
            TickerScore(
                ticker=sym,
                member_count=len(pols),
                buy_count=buys,
                sell_count=sells,
                trade_count=len(lst),
                ytd_return_pct=ytd,
                one_year_return_pct=one_y,
                sample_politicians=sorted(pols)[:5],
            )
        )

    def sort_key(s: TickerScore) -> tuple[float, float, float]:
        ret = s.one_year_return_pct if s.one_year_return_pct is not None else s.ytd_return_pct
        if ret is None:
            ret = -1e9
        activity = s.buy_count * (s.member_count**0.5)
        return (ret, activity, s.trade_count)

    scores.sort(key=sort_key, reverse=True)
    top_n = int(os.environ.get("CONGRESS_TOP_N", "15"))
    top = scores[: max(1, top_n)]
    bus.publish("ranked_tickers", top)
    bus.publish("analytics_meta", {"total_tickers": len(scores), "yf_used": use_yf})
    return top
