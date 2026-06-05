"""Optional Quiver Quantitative API (requires QUIVER_API_KEY — typically paid)."""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from agents.congress.types import Trade

# Documented live feed pattern (verify against current Quiver docs if this changes).
_DEFAULT_ENDPOINT = "https://api.quiverquant.com/beta/live/congresstrading"


def load_trades_from_quiver(
    api_key: str | None = None,
    endpoint: str | None = None,
) -> list[Trade]:
    key = api_key or os.environ.get("QUIVER_API_KEY", "").strip()
    if not key:
        return []

    url = (endpoint or os.environ.get("QUIVER_CONGRESS_ENDPOINT", _DEFAULT_ENDPOINT)).strip()
    req = Request(
        url,
        headers={
            "Authorization": f"Token {key}",
            "Accept": "application/json",
            "User-Agent": "nivesha-congress-agent/1.0",
        },
    )
    try:
        with urlopen(req, timeout=90) as resp:
            body = resp.read()
    except HTTPError as e:
        raise RuntimeError(f"Quiver HTTP {e.code}: {e.reason}") from e
    except URLError as e:
        raise RuntimeError(f"Quiver request failed: {e}") from e

    data = json.loads(body.decode("utf-8", errors="replace"))
    rows: list[dict[str, Any]]
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = data.get("data") or data.get("results") or []
        if not isinstance(rows, list):
            rows = []
    else:
        rows = []

    out: list[Trade] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        ticker = str(r.get("Ticker") or r.get("ticker") or "").strip().upper()
        if not ticker:
            continue
        politician = str(r.get("Representative") or r.get("Politician") or r.get("Name") or "Unknown")
        transaction = str(r.get("Transaction") or r.get("TransactionType") or r.get("type") or "Unknown")
        chamber = str(r.get("House") or r.get("Chamber") or "") or None
        filed: date | None = None
        for k in ("Date", "TransactionDate", "FilingDate", "filed_date"):
            if r.get(k):
                try:
                    filed = datetime.strptime(str(r[k])[:10], "%Y-%m-%d").date()
                except ValueError:
                    filed = None
                if filed:
                    break
        out.append(
            Trade(
                ticker=ticker,
                politician=politician,
                transaction=transaction,
                filed_date=filed,
                chamber=chamber,
                raw=r,
            )
        )
    return out
