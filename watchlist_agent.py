"""
Hourly watchlist monitor: quotes (Yahoo Finance chart API), day vs prior close direction,
hour-over-hour direction from last poll, and breakout alerts when price crosses user levels.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from config import WATCHLIST_POLL_SECS
from symbol_exchange import tv_chart_symbol_for as symdir_tv_chart_symbol
from tv_symbols import listing_to_tv_prefix, tv_chart_symbol

_DATA_PATH = Path(__file__).resolve().parent / "watchlist_monitor.json"
_lock = threading.RLock()
_ALERT_CAP = 80
_DAY_FLAT_PCT = 0.12
_HOUR_FLAT_PCT = 0.06
_DEFAULT_SECTORS = [
    "Tech",
    "Semis",
    "Memory",
    "Space",
    "Energy",
    "Data Center",
    "Security",
]
_YAHOO_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_state: dict[str, Any] = {
    "entries": [],
    "sectors": list(_DEFAULT_SECTORS),
    "alerts": [],
    "last_poll_at": None,
    "last_poll_error": None,
}
_loop_started = False
_tv_symbol_cache: dict[str, str] = {}
_POLL_CHART_DELAY_SEC = 0.35


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _to_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _classify_pct_change(pct: float | None, flat_pct: float) -> str:
    if pct is None:
        return "sideways"
    if pct > flat_pct:
        return "up"
    if pct < -flat_pct:
        return "down"
    return "sideways"


def _pct_diff(from_p: float | None, to_p: float | None) -> float | None:
    if from_p is None or to_p is None or from_p == 0:
        return None
    return (to_p - from_p) / from_p * 100.0


_SYMBOL_OK = re.compile(r"^[A-Z0-9\.\-\^]{1,20}$")


def _normalize_symbol(raw: str) -> str | None:
    s = (raw or "").strip().upper()
    if not s or not _SYMBOL_OK.match(s):
        return None
    return s


def parse_symbol_list(raw: str | list | None) -> list[str]:
    """Split comma/semicolon/whitespace-separated tickers; dedupe preserving order."""
    if raw is None:
        return []
    if isinstance(raw, list):
        parts = [str(x) for x in raw]
    else:
        parts = re.split(r"[,;\s]+", str(raw).strip())
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        sym = _normalize_symbol(part)
        if sym and sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def _load_disk() -> dict[str, Any]:
    if not _DATA_PATH.exists():
        return {"entries": [], "alerts": [], "sectors": list(_DEFAULT_SECTORS)}
    try:
        raw = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"entries": [], "alerts": [], "sectors": list(_DEFAULT_SECTORS)}
        entries = raw.get("entries")
        alerts = raw.get("alerts")
        sectors = raw.get("sectors")
        if not isinstance(entries, list):
            entries = []
        if not isinstance(alerts, list):
            alerts = []
        if not isinstance(sectors, list):
            sectors = list(_DEFAULT_SECTORS)
        return {"entries": entries, "alerts": alerts, "sectors": sectors}
    except Exception:
        return {"entries": [], "alerts": [], "sectors": list(_DEFAULT_SECTORS)}


def _save_disk_locked() -> None:
    payload = {
        "entries": _state["entries"],
        "sectors": _state["sectors"],
        "alerts": _state["alerts"][-_ALERT_CAP:],
    }
    try:
        _DATA_PATH.write_text(
            json.dumps(payload, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
    except Exception:
        pass


def _append_alert_locked(symbol: str, message: str) -> None:
    alerts: list = _state["alerts"]
    alerts.append({"at": _now_str(), "symbol": symbol, "message": message})
    if len(alerts) > _ALERT_CAP:
        del alerts[: len(alerts) - _ALERT_CAP]


def _cache_tv_symbol(sym: str, tv_sym: str) -> str:
    s = _normalize_symbol(sym) or ""
    if s and tv_sym:
        _tv_symbol_cache[s] = tv_sym
    return tv_sym


def _stored_tv_symbol(sym: str) -> str | None:
    s = _normalize_symbol(sym) or ""
    if not s:
        return None
    cached = _tv_symbol_cache.get(s)
    if cached:
        return cached
    with _lock:
        for e in _state["entries"]:
            if (e.get("symbol") or "").upper() == s:
                tv = e.get("tv_chart_symbol")
                if tv:
                    _tv_symbol_cache[s] = str(tv)
                    return str(tv)
    return None


def _yahoo_search_tv_symbol(sym: str) -> str | None:
    url = (
        "https://query2.finance.yahoo.com/v1/finance/search"
        f"?q={sym}&quotesCount=6&newsCount=0"
    )
    req = Request(url, headers={"User-Agent": _YAHOO_UA})
    try:
        with urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    quotes = data.get("quotes") or []
    for q in quotes:
        if not isinstance(q, dict):
            continue
        if (q.get("symbol") or "").upper() != sym:
            continue
        prefix = listing_to_tv_prefix(
            str(q.get("exchDisp") or ""),
            str(q.get("exchange") or ""),
        )
        return tv_chart_symbol(sym, prefix)
    if quotes and isinstance(quotes[0], dict):
        q = quotes[0]
        prefix = listing_to_tv_prefix(
            str(q.get("exchDisp") or ""),
            str(q.get("exchange") or ""),
        )
        return tv_chart_symbol(sym, prefix)
    return None


def _yahoo_chart_meta_tv_symbol(sym: str) -> str | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=1d"
    req = Request(url, headers={"User-Agent": _YAHOO_UA})
    try:
        with urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    try:
        results = (data.get("chart") or {}).get("result") or []
        if not results:
            return None
        meta = results[0].get("meta") or {}
        prefix = listing_to_tv_prefix(
            str(meta.get("fullExchangeName") or ""),
            str(meta.get("exchangeName") or ""),
        )
        return tv_chart_symbol(sym, prefix)
    except Exception:
        return None


def persist_tv_chart_symbol(symbol: str, tv_sym: str) -> None:
    sym = _normalize_symbol(symbol)
    if not sym or not tv_sym:
        return
    _cache_tv_symbol(sym, tv_sym)
    with _lock:
        for e in _state["entries"]:
            if (e.get("symbol") or "").upper() == sym:
                e["tv_chart_symbol"] = tv_sym
        _save_disk_locked()


def _is_nasdaq_guess(tv: str, sym: str) -> bool:
    return tv == tv_chart_symbol(sym, "NASDAQ")


def resolve_tv_chart_symbol(symbol: str, refresh: bool = False) -> str:
    """Resolve TradingView EXCHANGE:SYMBOL; cached on disk and in memory."""
    sym = _normalize_symbol(symbol)
    if not sym:
        return tv_chart_symbol("?", "NASDAQ")
    if not refresh:
        stored = _stored_tv_symbol(sym)
        if stored and not _is_nasdaq_guess(stored, sym):
            return stored
    tv = symdir_tv_chart_symbol(sym)
    if not tv:
        tv = _yahoo_search_tv_symbol(sym)
    if not tv:
        tv = _yahoo_chart_meta_tv_symbol(sym)
    if not tv:
        stored = _stored_tv_symbol(sym)
        tv = stored if stored else tv_chart_symbol(sym, "NASDAQ")
    return _cache_tv_symbol(sym, tv)


def _yahoo_chart(symbol: str) -> tuple[float | None, float | None, str | None]:
    sym = _normalize_symbol(symbol)
    if not sym:
        return None, None, "Invalid symbol"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5d"
    req = Request(url, headers={"User-Agent": _YAHOO_UA})
    try:
        with urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        return None, None, f"HTTP {e.code}"
    except URLError as e:
        return None, None, str(e.reason or e)
    except Exception as e:
        return None, None, str(e)

    try:
        chart = data.get("chart") or {}
        results = chart.get("result")
        if not results:
            reason = (chart.get("error") or {}).get("description") or "No data"
            return None, None, str(reason)
        meta = results[0].get("meta") or {}
        prefix = listing_to_tv_prefix(
            str(meta.get("fullExchangeName") or ""),
            str(meta.get("exchangeName") or ""),
        )
        _cache_tv_symbol(sym, tv_chart_symbol(sym, prefix))
        price = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose")
        if price is None:
            q = results[0].get("indicators", {}).get("quote", [{}])[0]
            closes = q.get("close") or []
            for v in reversed(closes):
                if v is not None:
                    price = float(v)
                    break
        if price is not None:
            price = float(price)
        if prev is not None:
            prev = float(prev)
        return price, prev, None
    except Exception as e:
        return None, None, str(e)


def _normalize_sector(raw: str) -> str | None:
    s = " ".join(str(raw or "").strip().split())
    if not s:
        return None
    if len(s) > 40:
        s = s[:40].rstrip()
    return s


def _ensure_entry_shape(e: dict) -> dict:
    bid = str(e.get("id") or uuid.uuid4().hex)
    sym = _normalize_symbol(str(e.get("symbol", ""))) or ""
    bp = _to_float(e.get("breakout_price"))
    if bp is not None and bp <= 0:
        bp = None
    tv = e.get("tv_chart_symbol")
    row = {
        "id": bid,
        "symbol": sym,
        "sector": _normalize_sector(e.get("sector")) or _DEFAULT_SECTORS[0],
        "breakout_price": bp,
        "prev_poll_price": _to_float(e.get("prev_poll_price")),
        "was_above_breakout": bool(e.get("was_above_breakout")),
        "added_at": str(e.get("added_at") or _now_str()),
    }
    if tv:
        row["tv_chart_symbol"] = str(tv)
    return row


def _merge_loaded_entries(raw_list: list) -> None:
    seen: set[str] = set()
    merged: list[dict] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        row = _ensure_entry_shape(item)
        if not row["symbol"]:
            continue
        if row["id"] in seen:
            row["id"] = uuid.uuid4().hex
        seen.add(row["id"])
        merged.append(row)
    _state["entries"] = merged


def load_from_disk() -> None:
    with _lock:
        data = _load_disk()
        raw_sectors = data.get("sectors", [])
        sectors: list[str] = []
        seen: set[str] = set()
        for it in raw_sectors:
            sec = _normalize_sector(it)
            key = (sec or "").lower()
            if not sec or key in seen:
                continue
            seen.add(key)
            sectors.append(sec)
        for sec in _DEFAULT_SECTORS:
            k = sec.lower()
            if k not in seen:
                sectors.append(sec)
                seen.add(k)
        _state["sectors"] = sectors
        _merge_loaded_entries(data.get("entries", []))
        fixed_any = False
        for e in _state["entries"]:
            sym = (e.get("symbol") or "").upper()
            if not sym:
                continue
            tv = e.get("tv_chart_symbol")
            if not tv or _is_nasdaq_guess(str(tv), sym):
                better = symdir_tv_chart_symbol(sym)
                if better and not _is_nasdaq_guess(better, sym):
                    e["tv_chart_symbol"] = better
                    fixed_any = True
                    tv = better
            if tv:
                _tv_symbol_cache[sym] = str(tv)
        if fixed_any:
            _save_disk_locked()
        sector_names = {s.lower() for s in _state["sectors"]}
        for e in _state["entries"]:
            sec = _normalize_sector(e.get("sector")) or _DEFAULT_SECTORS[0]
            if sec.lower() not in sector_names:
                _state["sectors"].append(sec)
                sector_names.add(sec.lower())
            e["sector"] = sec
        alerts = data.get("alerts", [])
        if isinstance(alerts, list):
            _state["alerts"] = alerts[-_ALERT_CAP:]
        else:
            _state["alerts"] = []


def run_poll_now() -> dict[str, Any]:
    """Fetch quotes for all watchlist symbols; update directions and breakout flags."""
    global _state
    with _lock:
        entries = [dict(x) for x in _state["entries"]]
    if not entries:
        with _lock:
            _state["last_poll_at"] = _now_str()
            _state["last_poll_error"] = None
        return {"ok": True, "count": 0, "last_poll_at": _state["last_poll_at"]}

    batch_err: str | None = None
    now_ts = _now_str()

    for i, row in enumerate(entries):
        sym = row["symbol"]
        row["_tv_chart_symbol"] = resolve_tv_chart_symbol(sym)
        if i > 0:
            time.sleep(_POLL_CHART_DELAY_SEC)
        price, prev_close, err = _yahoo_chart(sym)
        row["_fetch_error"] = err
        row["_last_price"] = price
        row["_prev_close"] = prev_close
        if i < len(entries) - 1:
            time.sleep(_POLL_CHART_DELAY_SEC)

    with _lock:
        by_id = {e["id"]: e for e in _state["entries"]}
        for row in entries:
            eid = row["id"]
            if eid not in by_id:
                continue
            cur = by_id[eid]
            sym = cur["symbol"]
            price = row.get("_last_price")
            prev_close = row.get("_prev_close")
            err = row.get("_fetch_error")

            day_pct = _pct_diff(prev_close, price)
            day_dir = _classify_pct_change(day_pct, _DAY_FLAT_PCT)

            prev_poll = cur.get("prev_poll_price")
            if prev_poll is None or price is None:
                hour_dir = "sideways"
            else:
                hour_pct = _pct_diff(float(prev_poll), float(price))
                hour_dir = _classify_pct_change(hour_pct, _HOUR_FLAT_PCT)

            breakout = cur.get("breakout_price")
            was_above = bool(cur.get("was_above_breakout"))
            above = (
                breakout is not None
                and price is not None
                and float(price) >= float(breakout)
            )
            if breakout is not None and price is not None and above and not was_above:
                _append_alert_locked(
                    sym,
                    f"Price {float(price):.4g} crossed breakout level {float(breakout):.4g}.",
                )
            cur["was_above_breakout"] = bool(above and breakout is not None and price is not None)
            if price is not None:
                cur["prev_poll_price"] = float(price)
            cur["last_error"] = err
            cur["last_price"] = price
            cur["prev_close"] = prev_close
            cur["day_change_pct"] = day_pct
            cur["day_direction"] = day_dir if err is None else "sideways"
            cur["hour_direction"] = hour_dir if err is None else "sideways"
            cur["last_poll_at"] = now_ts
            tv_sym = row.get("_tv_chart_symbol") or resolve_tv_chart_symbol(sym)
            cur["tv_chart_symbol"] = tv_sym
            if err:
                batch_err = batch_err or err

        _state["last_poll_at"] = now_ts
        _state["last_poll_error"] = batch_err
        _save_disk_locked()

    return {
        "ok": True,
        "count": len(entries),
        "last_poll_at": now_ts,
        "error": batch_err,
    }


def _hourly_loop() -> None:
    while True:
        try:
            run_poll_now()
        except Exception:
            pass
        time.sleep(WATCHLIST_POLL_SECS)


def _warm_symbol_directory() -> None:
    try:
        from symbol_exchange import _ensure_map

        _ensure_map()
    except Exception:
        pass


def start_background() -> None:
    global _loop_started
    load_from_disk()
    threading.Thread(target=_warm_symbol_directory, daemon=True).start()
    if _loop_started:
        return
    _loop_started = True
    try:
        run_poll_now()
    except Exception:
        pass
    t = threading.Thread(target=_hourly_loop, daemon=True)
    t.start()


def get_snapshot() -> dict[str, Any]:
    with _lock:
        rows = []
        for e in _state["entries"]:
            rows.append(
                {
                    "id": e["id"],
                    "symbol": e["symbol"],
                    "sector": e.get("sector") or _DEFAULT_SECTORS[0],
                    "breakout_price": e.get("breakout_price"),
                    "added_at": e.get("added_at"),
                    "last_price": e.get("last_price"),
                    "prev_close": e.get("prev_close"),
                    "day_change_pct": e.get("day_change_pct"),
                    "day_direction": e.get("day_direction") or "sideways",
                    "hour_direction": e.get("hour_direction") or "sideways",
                    "was_above_breakout": bool(e.get("was_above_breakout")),
                    "last_poll_at": e.get("last_poll_at"),
                    "last_error": e.get("last_error"),
                    "tv_chart_symbol": e.get("tv_chart_symbol")
                    or _tv_symbol_cache.get((e.get("symbol") or "").upper())
                    or tv_chart_symbol(e.get("symbol") or "", "NASDAQ"),
                }
            )
        return {
            "entries": rows,
            "sectors": list(_state["sectors"]),
            "alerts": list(reversed(_state["alerts"][-30:])),
            "last_poll_at": _state["last_poll_at"],
            "last_poll_error": _state["last_poll_error"],
            "poll_interval_sec": WATCHLIST_POLL_SECS,
        }


def add_entry(
    symbol: str,
    breakout_price: Any,
    sector: str | None = None,
    *,
    poll_after: bool = True,
) -> tuple[dict | None, str | None]:
    sym = _normalize_symbol(symbol)
    if not sym:
        return None, "Invalid ticker"
    sec = _normalize_sector(sector) or _DEFAULT_SECTORS[0]
    bp = _to_float(breakout_price)
    if bp is not None and bp <= 0:
        bp = None
    tv_sym = resolve_tv_chart_symbol(sym, refresh=True)
    row = {
        "id": uuid.uuid4().hex,
        "symbol": sym,
        "sector": sec,
        "breakout_price": bp,
        "prev_poll_price": None,
        "was_above_breakout": False,
        "added_at": _now_str(),
        "tv_chart_symbol": tv_sym,
    }
    with _lock:
        sector_keys = {s.lower() for s in _state["sectors"]}
        if sec.lower() not in sector_keys:
            _state["sectors"].append(sec)
        for ex in _state["entries"]:
            if ex["symbol"] == sym and str(ex.get("sector", "")).lower() == sec.lower():
                return None, "Ticker already in this sector"
        _state["entries"].append(row)
        _save_disk_locked()
    if poll_after:
        try:
            run_poll_now()
        except Exception:
            pass
    with _lock:
        saved = next((dict(x) for x in _state["entries"] if x["id"] == row["id"]), row)
    return saved, None


def add_entries(
    symbols: list[str],
    breakout_price: Any,
    sector: str | None = None,
) -> dict[str, list[dict]]:
    """Add many tickers to one sector; poll quotes once at the end."""
    added: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    for sym in symbols:
        row, err = add_entry(sym, breakout_price, sector=sector, poll_after=False)
        if row:
            added.append(row)
        elif err and "already" in err.lower():
            skipped.append({"symbol": sym, "reason": err})
        else:
            errors.append({"symbol": sym, "reason": err or "Add failed"})
    if added:
        try:
            run_poll_now()
        except Exception:
            pass
        with _lock:
            by_id = {x["id"]: dict(x) for x in _state["entries"]}
            added = [by_id.get(r["id"], r) for r in added]
    return {"added": added, "skipped": skipped, "errors": errors}


def delete_entry(entry_id: str) -> bool:
    eid = (entry_id or "").strip()
    if not eid:
        return False
    with _lock:
        before = len(_state["entries"])
        _state["entries"] = [e for e in _state["entries"] if e["id"] != eid]
        changed = len(_state["entries"]) != before
        if changed:
            _save_disk_locked()
        return changed


def delete_entries(entry_ids: list[str]) -> int:
    ids = {str(x).strip() for x in entry_ids if str(x).strip()}
    if not ids:
        return 0
    with _lock:
        before = len(_state["entries"])
        _state["entries"] = [e for e in _state["entries"] if e["id"] not in ids]
        n = before - len(_state["entries"])
        if n:
            _save_disk_locked()
        return n


def clear_alerts() -> None:
    with _lock:
        _state["alerts"] = []
        _save_disk_locked()


def add_sector(name: str) -> tuple[list[str] | None, str | None]:
    sec = _normalize_sector(name)
    if not sec:
        return None, "Invalid sector name"
    with _lock:
        if any(str(s).lower() == sec.lower() for s in _state["sectors"]):
            return None, "Sector already exists"
        _state["sectors"].append(sec)
        _save_disk_locked()
        return list(_state["sectors"]), None


def delete_sector(name: str) -> tuple[bool, str | None]:
    sec = _normalize_sector(name)
    if not sec:
        return False, "Invalid sector name"
    with _lock:
        idx = next((i for i, s in enumerate(_state["sectors"]) if str(s).lower() == sec.lower()), -1)
        if idx < 0:
            return False, "Sector not found"
        if any(str(e.get("sector", "")).lower() == sec.lower() for e in _state["entries"]):
            return False, "Remove stocks from sector first"
        del _state["sectors"][idx]
        if not _state["sectors"]:
            _state["sectors"] = list(_DEFAULT_SECTORS)
        _save_disk_locked()
        return True, None
