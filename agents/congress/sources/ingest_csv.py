"""Load trades from a local CSV path or URL (no API key)."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime
from pathlib import Path
from typing import Iterable
from urllib.request import Request, urlopen

from agents.congress.types import Trade

_ALIASES = {
    "ticker": ("ticker", "symbol", "asset", "stock", "issuer_ticker"),
    "politician": ("politician", "member", "representative", "senator", "name", "politician_name"),
    "transaction": ("transaction", "type", "tx_type", "trade_type"),
    "filed_date": ("filed_date", "date", "disclosure_date", "filed", "published"),
    "chamber": ("chamber", "house_senate", "body"),
}


def _pick(row: dict[str, str], keys: tuple[str, ...]) -> str:
    lower = {k.lower().strip(): v for k, v in row.items() if k is not None}
    for k in keys:
        if k in lower and lower[k] is not None:
            return str(lower[k]).strip()
    return ""


def _parse_date(s: str) -> date | None:
    s = (s or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def load_trades_from_csv(source: str) -> list[Trade]:
    """source is a filesystem path or http(s) URL."""
    text: str
    if source.startswith("http://") or source.startswith("https://"):
        req = Request(source, headers={"User-Agent": "nivesha-congress-agent/1.0"})
        with urlopen(req, timeout=60) as resp:
            raw = resp.read()
        text = raw.decode("utf-8", errors="replace")
    else:
        path = Path(source)
        text = path.read_text(encoding="utf-8", errors="replace")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return []

    rows: Iterable[dict[str, str]] = reader
    out: list[Trade] = []
    for row in rows:
        norm = {k: (v or "").strip() if v is not None else "" for k, v in row.items()}
        ticker = _pick(norm, _ALIASES["ticker"]).upper()
        if not ticker or len(ticker) > 12:
            continue
        politician = _pick(norm, _ALIASES["politician"]) or "Unknown"
        transaction = _pick(norm, _ALIASES["transaction"]) or "Unknown"
        d = _parse_date(_pick(norm, _ALIASES["filed_date"]))
        chamber = _pick(norm, _ALIASES["chamber"]) or None
        out.append(
            Trade(
                ticker=ticker,
                politician=politician,
                transaction=transaction,
                filed_date=d,
                chamber=chamber,
                raw=dict(norm),
            )
        )
    return out
