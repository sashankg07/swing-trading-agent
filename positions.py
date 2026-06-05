import asyncio
import json
import math
import re
from pathlib import Path
import threading
import time
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ib_insync import IB, Stock
from config import (
    IB_HOST,
    IB_PORT,
    POSITION_IB_RETRY_SECS,
    POSITION_IB_SYNC_SECS,
    POSITION_LOSS_RED,
    POSITION_LOSS_ORANGE,
)
import trade_log
import position_store
import ib_connect
import market_calendar

# ── Shared state ──────────────────────────────────────────
_state = {
    "positions":        [],
    "last_updated":     None,
    "error":            None,
    "ib_raw_error":     None,
    "data_source":      "local",  # "ibkr" | "local"
    "sync_meta":        {},
    "last_ib_sync_at":  None,     # ISO datetime string
    "last_ib_sync_display": None,
    "ib_connected_port": None,
}
_lock = threading.Lock()
_sync_lock = threading.Lock()
_SYNC_STATE_PATH = Path(__file__).resolve().parent / "data" / "ib_sync_state.json"

# In-memory unrealized P&L trail per stable row key (survives server process only).
_PNL_HISTORY: dict[str, list[list]] = {}
_PNL_HISTORY_CAP = 3000
_DAY_BASELINE_PNL: dict[str, float] = {}
_DAY_BASELINE_DATE: date | None = None
_DAILY_BASELINE_PATH = Path(__file__).resolve().parent / "daily_pnl_baseline.json"
_OPEN_DAY_CACHE_PATH = Path(__file__).resolve().parent / "data" / "open_day_prices.json"
_BASELINE_LOADED = False
_open_day_cache: dict[str, float] = {}
_open_day_cache_loaded = False
_YAHOO_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _normalize_opened_display(opened_fmt: str | None) -> str:
    if not opened_fmt or opened_fmt == "N/A":
        return "N/A"
    fixed = market_calendar.normalize_opened_fmt(opened_fmt)
    return fixed or opened_fmt


def _earliest_opened_display(dates: list[str]) -> str:
    parsed: list[date] = []
    for raw in dates:
        fmt = _normalize_opened_display(raw)
        if fmt == "N/A":
            continue
        try:
            parsed.append(datetime.strptime(fmt, "%m/%d/%Y").date())
        except ValueError:
            continue
    if not parsed:
        return "N/A"
    return min(parsed).strftime("%m/%d/%Y")


def _canonical_strikes_key(stk_raw: str | None) -> str:
    """Stable strike segment for row keys (sorted ascending, e.g. 80/115 not 115/80)."""
    if not stk_raw or str(stk_raw) in ("", "N/A"):
        return ""
    parts = [p.strip() for p in str(stk_raw).split("/") if p.strip()]
    if len(parts) < 2:
        return str(stk_raw)
    try:
        nums = sorted(float(p) for p in parts)
        return "/".join(_format_strike_value(n) for n in nums)
    except (TypeError, ValueError):
        return str(stk_raw)


def _row_ui_key(p: dict) -> str:
    sym = str(p.get("symbol", ""))
    exp = str(p.get("expiry_date", "N/A"))
    typ = str(p.get("type", ""))
    stk_raw = p.get("strikes")
    if stk_raw is not None and str(stk_raw) not in ("", "N/A"):
        sk = _canonical_strikes_key(str(stk_raw))
    elif p.get("strike") is not None:
        sk = _format_strike_value(p.get("strike"))
    else:
        sk = ""
    return f"{sym}|{exp}|{typ}|{sk}".replace('"', "'")


def _append_pnl_history_locked(rows: list[dict]) -> None:
    now_ms = time.time() * 1000.0
    for p in rows:
        k = p.get("row_ui_key")
        if not k:
            continue
        lst = _PNL_HISTORY.setdefault(k, [])
        lst.append([now_ms, float(p.get("pnl", 0.0))])
        if len(lst) > _PNL_HISTORY_CAP:
            del lst[: len(lst) - _PNL_HISTORY_CAP]


def _load_daily_baseline_locked() -> None:
    global _BASELINE_LOADED, _DAY_BASELINE_DATE
    if _BASELINE_LOADED:
        return
    _BASELINE_LOADED = True
    try:
        if not _DAILY_BASELINE_PATH.exists():
            return
        raw = json.loads(_DAILY_BASELINE_PATH.read_text(encoding="utf-8"))
        ds = raw.get("date")
        entries = raw.get("entries")
        if not isinstance(ds, str) or not isinstance(entries, dict):
            return
        parsed_day = datetime.strptime(ds, "%Y-%m-%d").date()
        if parsed_day != date.today():
            return
        _DAY_BASELINE_DATE = parsed_day
        _DAY_BASELINE_PNL.clear()
        for k, v in entries.items():
            try:
                _DAY_BASELINE_PNL[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    except Exception:
        # Keep app resilient if file is malformed or unreadable.
        return


def _save_daily_baseline_locked() -> None:
    try:
        day_str = (_DAY_BASELINE_DATE or date.today()).strftime("%Y-%m-%d")
        payload = {"date": day_str, "entries": _DAY_BASELINE_PNL}
        _DAILY_BASELINE_PATH.write_text(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=True),
            encoding="utf-8",
        )
    except Exception:
        return


def get_pnl_history_for_keys(keys: set[str]) -> dict[str, list[list]]:
    """Position price-change time series from local SQLite (ms since epoch, $/unit)."""
    out: dict[str, list[list]] = {}
    for k in keys:
        series = position_store.get_chart_series(k).get("price_change") or []
        if series:
            out[k] = series
    return out


def get_chart_data_for_key(row_ui_key: str, position: dict | None = None) -> dict:
    """Underlying + P&L chart payload for one position (backfills from Yahoo if sparse)."""
    if position and not position.get("entry_underlying_price"):
        entry = _entry_underlying_for_position(position)
        if entry is not None:
            position["entry_underlying_price"] = entry
    if position:
        _maybe_backfill_chart_history(row_ui_key, position)
    data = position_store.get_chart_series(row_ui_key)
    if data.get("entry_underlying") is None and position:
        entry = position.get("entry_underlying_price") or _entry_underlying_for_position(position)
        if entry is not None:
            data["entry_underlying"] = entry
    if position and len(data.get("price_change") or []) < 2:
        _maybe_backfill_chart_history(row_ui_key, position, force=True)
        data = position_store.get_chart_series(row_ui_key)
        if data.get("entry_underlying") is None and position.get("entry_underlying_price"):
            data["entry_underlying"] = position["entry_underlying_price"]
    return data


def _enrich_and_persist_entry_underlying(rows: list[dict]) -> None:
    """Fetch open-day stock prices (Yahoo) and persist into SQLite snapshots."""
    _enrich_entry_underlying(rows)
    position_store.persist_entry_prices(rows)


def _entry_underlying_for_position(p: dict, cache: dict[tuple[str, str], float | None] | None = None) -> float | None:
    """Underlying stock price on the position open date (not option premium / cost basis)."""
    opened = str(p.get("date_opened") or "")
    sym = str(p.get("symbol") or "")
    if sym and opened and opened != "N/A":
        c = cache if cache is not None else {}
        px = _stock_price_on_open_day(sym, opened, c)
        if px is not None:
            return round(float(px), 4)
    return None


def _entry_position_price(p: dict) -> float | None:
    """Position mark at open ($/share or $/contract before multiplier)."""
    for field in ("cost_per_contract", "avg_cost", "buy_price"):
        try:
            v = float(p.get(field) or 0)
            if v > 0:
                return round(v, 4)
        except (TypeError, ValueError):
            continue
    return None


def _open_day_cache_key(symbol: str, opened_fmt: str) -> str | None:
    try:
        open_d = datetime.strptime(opened_fmt.strip()[:10], "%m/%d/%Y").date()
    except ValueError:
        return None
    return f"{str(symbol or '').upper()}|{open_d.strftime('%Y-%m-%d')}"


def _load_open_day_cache() -> None:
    global _open_day_cache, _open_day_cache_loaded
    if _open_day_cache_loaded:
        return
    _open_day_cache_loaded = True
    try:
        if _OPEN_DAY_CACHE_PATH.exists():
            raw = json.loads(_OPEN_DAY_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                _open_day_cache = {
                    str(k): round(float(v), 4)
                    for k, v in raw.items()
                    if v is not None
                }
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        _open_day_cache = {}


def _save_open_day_cache() -> None:
    try:
        _OPEN_DAY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _OPEN_DAY_CACHE_PATH.write_text(
            json.dumps(_open_day_cache, separators=(",", ":"), sort_keys=True),
            encoding="utf-8",
        )
    except OSError:
        pass


def _cached_open_day_price(symbol: str, opened_fmt: str) -> float | None:
    _load_open_day_cache()
    key = _open_day_cache_key(symbol, opened_fmt)
    if not key:
        return None
    val = _open_day_cache.get(key)
    return float(val) if val is not None else None


def _store_open_day_price(symbol: str, opened_fmt: str, price: float, *, persist: bool = False) -> None:
    key = _open_day_cache_key(symbol, opened_fmt)
    if not key:
        return
    _open_day_cache[key] = round(float(price), 4)
    if persist:
        _save_open_day_cache()


def _close_on_open_day(
    closes: list[tuple[str, float]],
    opened_fmt: str,
) -> float | None:
    try:
        open_d = datetime.strptime(opened_fmt.strip()[:10], "%m/%d/%Y").date()
    except ValueError:
        return None
    if not closes:
        return None
    open_iso = open_d.strftime("%Y-%m-%d")
    by_day = {d: c for d, c in closes}
    if open_iso in by_day:
        return float(by_day[open_iso])
    for d, c in reversed(closes):
        if d <= open_iso:
            return float(c)
    return float(closes[0][1])


def _enrich_entry_underlying(rows: list[dict]) -> None:
    """One Yahoo request per symbol; uses disk cache to avoid rate limits."""
    from collections import defaultdict

    _load_open_day_cache()
    by_sym: dict[str, list[dict]] = defaultdict(list)
    for p in rows:
        if p.get("entry_underlying_price"):
            continue
        sym = str(p.get("symbol") or "").upper()
        opened = str(p.get("date_opened") or "")
        if not sym or not opened or opened == "N/A":
            continue
        cached = _cached_open_day_price(sym, opened)
        if cached is not None:
            p["entry_underlying_price"] = cached
            continue
        by_sym[sym].append(p)

    ib_conn = None
    try:
        ib_conn, _ = ib_connect.connect_ib(89, timeout=12)
    except Exception:
        ib_conn = None

    try:
        for sym, group in by_sym.items():
            open_dates: list[date] = []
            for p in group:
                try:
                    open_dates.append(datetime.strptime(p["date_opened"], "%m/%d/%Y").date())
                except ValueError:
                    continue
            if not open_dates:
                continue
            start = min(open_dates) - timedelta(days=10)
            end = max(max(open_dates), min(date.today(), max(open_dates) + timedelta(days=5)))
            closes = _daily_closes(sym, start, end, ib=ib_conn)
            for p in group:
                price = _close_on_open_day(closes, p.get("date_opened", ""))
                if price is not None:
                    rounded = round(price, 4)
                    p["entry_underlying_price"] = rounded
                    _store_open_day_price(sym, p.get("date_opened", ""), rounded)
    finally:
        if ib_conn is not None and ib_conn.isConnected():
            ib_conn.disconnect()

    _save_open_day_cache()

    for p in rows:
        pos_entry = _entry_position_price(p)
        if pos_entry is not None:
            p["entry_position_price"] = pos_entry


def _yahoo_daily_closes(symbol: str, start: date, end: date) -> list[tuple[str, float]]:
    sym = str(symbol or "").upper()
    if not sym:
        return []
    span = max(1, (end - start).days)
    if span <= 33:
        range_param = "1mo"
    elif span <= 95:
        range_param = "3mo"
    elif span <= 185:
        range_param = "6mo"
    else:
        range_param = "1y"
    start_iso = start.strftime("%Y-%m-%d")
    end_iso = end.strftime("%Y-%m-%d")
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
        f"?range={range_param}&interval=1d"
    )
    for attempt in range(4):
        req = Request(url, headers={"User-Agent": _YAHOO_UA})
        try:
            with urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            res = ((data.get("chart") or {}).get("result") or [{}])[0]
            ts = res.get("timestamp") or []
            closes = (((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
            out: list[tuple[str, float]] = []
            for t, c in zip(ts, closes):
                if c is None:
                    continue
                day = datetime.fromtimestamp(int(t), tz=timezone.utc).strftime("%Y-%m-%d")
                if start_iso <= day <= end_iso:
                    out.append((day, float(c)))
            return out
        except HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            return []
        except (URLError, TimeoutError, ValueError, TypeError, json.JSONDecodeError, IndexError, KeyError):
            return []
    return []


def _ib_bar_day(bar) -> str:
    d = bar.date
    if hasattr(d, "strftime"):
        return d.strftime("%Y-%m-%d")
    return str(d)[:10]


def _ib_daily_closes(symbol: str, start: date, end: date, *, ib=None) -> list[tuple[str, float]]:
    """Daily closes from IB historical bars (fallback when Yahoo is unavailable)."""
    from ib_insync import Stock

    sym = str(symbol or "").upper()
    if not sym:
        return []
    start_iso = start.strftime("%Y-%m-%d")
    end_iso = end.strftime("%Y-%m-%d")
    span = max(7, (end - start).days + 14)
    if span <= 33:
        duration = "1 M"
    elif span <= 95:
        duration = "3 M"
    elif span <= 185:
        duration = "6 M"
    else:
        duration = "1 Y"

    own_ib = ib is None
    if own_ib:
        try:
            ib, _ = ib_connect.connect_ib(89, timeout=12)
        except Exception:
            return []
    try:
        contract = Stock(sym, "SMART", "USD")
        ib.qualifyContracts(contract)
        bars = ib.reqHistoricalData(
            contract,
            endDateTime="",
            durationStr=duration,
            barSizeSetting="1 day",
            whatToShow="TRADES",
            useRTH=True,
            formatDate=1,
        )
        out: list[tuple[str, float]] = []
        for bar in bars:
            day = _ib_bar_day(bar)
            if start_iso <= day <= end_iso:
                out.append((day, float(bar.close)))
        return out
    except Exception:
        return []
    finally:
        if own_ib and ib is not None and ib.isConnected():
            ib.disconnect()


def _daily_closes(symbol: str, start: date, end: date, *, ib=None) -> list[tuple[str, float]]:
    closes = _yahoo_daily_closes(symbol, start, end)
    if closes:
        return closes
    return _ib_daily_closes(symbol, start, end, ib=ib)


def _maybe_backfill_chart_history(row_ui_key: str, p: dict, *, force: bool = False) -> None:
    existing = position_store.get_chart_series(row_ui_key)
    if not force and len(existing.get("price_change") or []) >= 2:
        return
    opened = str(p.get("date_opened") or "")
    sym = str(p.get("symbol") or "")
    if not sym or not opened or opened == "N/A":
        return
    try:
        start = datetime.strptime(opened[:10], "%m/%d/%Y").date()
    except ValueError:
        return
    end = date.today()
    if start > end:
        return
    closes = _daily_closes(sym, start, end)
    if len(closes) < 2:
        return

    entry_und = _entry_underlying_for_position(p)
    entry_pos = _entry_position_price(p)
    typ = p.get("type")
    points: list[dict] = []
    for day, px in closes:
        pos_mark = round(px, 4) if typ == "stock" else None
        points.append(
            {
                "recorded_at": f"{day}T16:00:00",
                "underlying_price": round(px, 4),
                "position_mark": pos_mark,
                "unrealized_pnl": None,
                "entry_underlying": entry_und,
                "entry_position_price": entry_pos,
            }
        )
    position_store.insert_price_points(row_ui_key, sym, points)


def _apply_intraday_daily_pnl_locked(rows: list[dict]) -> None:
    """
    Derive per-row intraday P&L from today's first seen unrealized P&L baseline.
    This avoids IB's realizedPNL often being 0 for currently open positions.
    """
    global _DAY_BASELINE_DATE

    _load_daily_baseline_locked()
    today = date.today()
    if _DAY_BASELINE_DATE != today:
        _DAY_BASELINE_DATE = today
        _DAY_BASELINE_PNL.clear()

    seen_keys = set()
    for p in rows:
        k = p.get("row_ui_key")
        if not k:
            continue
        seen_keys.add(k)
        current_pnl = float(p.get("pnl", 0.0))
        if k not in _DAY_BASELINE_PNL:
            _DAY_BASELINE_PNL[k] = current_pnl
        p["daily_pnl"] = round(current_pnl - _DAY_BASELINE_PNL[k], 2)

    # Remove baselines for rows no longer present.
    stale = [k for k in _DAY_BASELINE_PNL.keys() if k not in seen_keys]
    for k in stale:
        _DAY_BASELINE_PNL.pop(k, None)

    _save_daily_baseline_locked()

# ── Public API ────────────────────────────────────────────

def get_state() -> dict:
    """Return a snapshot of current position state."""
    with _lock:
        return dict(_state)

def start_background_refresh():
    """Start a daemon thread that refreshes positions every N seconds."""
    t = threading.Thread(target=_refresh_loop, daemon=True)
    t.start()

def force_refresh():
    """Manually trigger a position refresh (called from /refresh route)."""
    connect_and_sync()


def pending_close_count() -> int:
    return position_store.pending_close_count()


def _format_sync_display(iso_ts: str | None) -> str | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.strftime("%b %d, %Y %I:%M %p")
    except (TypeError, ValueError):
        return iso_ts


def _load_persisted_sync_time() -> None:
    try:
        if not _SYNC_STATE_PATH.exists():
            return
        raw = json.loads(_SYNC_STATE_PATH.read_text(encoding="utf-8"))
        iso = raw.get("last_ib_sync_at")
        if not iso:
            return
        with _lock:
            _state["last_ib_sync_at"] = iso
            _state["last_ib_sync_display"] = _format_sync_display(iso)
    except Exception:
        return


def _persist_sync_time(iso_ts: str) -> None:
    try:
        _SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SYNC_STATE_PATH.write_text(
            json.dumps({"last_ib_sync_at": iso_ts}, separators=(",", ":")),
            encoding="utf-8",
        )
    except Exception:
        pass


def get_sync_status() -> dict:
    """Public sync metadata for API / templates."""
    with _lock:
        return {
            "data_source": _state.get("data_source", "local"),
            "last_ib_sync_at": _state.get("last_ib_sync_at"),
            "last_ib_sync_display": _state.get("last_ib_sync_display"),
            "ib_raw_error": _state.get("ib_raw_error"),
            "error": _state.get("error"),
            "last_updated": _state.get("last_updated"),
            "ib_connected": _state.get("data_source") == "ibkr",
            "ib_port": IB_PORT,
            "ib_host": IB_HOST,
            "ib_port": IB_PORT,
            "ib_connected_port": _state.get("ib_connected_port"),
        }


def connect_and_sync() -> dict:
    """Connect to IBKR, sync positions, return status (no server restart)."""
    with _sync_lock:
        _update_cache()
    st = get_sync_status()
    ok = st["ib_connected"]
    return {
        "ok": ok,
        "message": "Sync completed successfully." if ok else (st.get("ib_raw_error") or st.get("error") or "Connection failed"),
        **st,
        "position_count": len(get_state().get("positions", [])),
        "sync_meta": get_state().get("sync_meta", {}),
    }

# ── Internal ──────────────────────────────────────────────

def _get_color(pct: float) -> str:
    if pct > POSITION_LOSS_ORANGE:  return "green"
    if pct <= POSITION_LOSS_RED:    return "red"
    return "orange"

def _ensure_event_loop():
    """
    ib_insync expects an asyncio event loop in the current thread.
    Background refresh runs in a daemon thread, so provision one if missing.
    """
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

def _parse_expiry(raw_expiry: str) -> date | None:
    """Parse IBKR option expiry formats like YYYYMMDD / YYYYMM."""
    if not raw_expiry:
        return None
    try:
        if len(raw_expiry) == 8:
            return datetime.strptime(raw_expiry, "%Y%m%d").date()
        if len(raw_expiry) == 6:
            return datetime.strptime(raw_expiry, "%Y%m").date()
    except ValueError:
        return None
    return None

def _format_expiry(raw_expiry: str) -> str:
    expiry = _parse_expiry(raw_expiry)
    if not expiry:
        return "N/A"
    return expiry.strftime("%m/%d/%Y")

def _days_left(raw_expiry: str) -> int | None:
    expiry = _parse_expiry(raw_expiry)
    if not expiry:
        return None
    return (expiry - date.today()).days


def _stock_price_on_open_day(symbol: str, opened_fmt: str, cache: dict[tuple[str, str], float | None]) -> float | None:
    key = (str(symbol or "").upper(), str(opened_fmt or ""))
    if key in cache:
        return cache[key]
    if not symbol or not opened_fmt or opened_fmt == "N/A":
        cache[key] = None
        return None

    cached = _cached_open_day_price(symbol, opened_fmt)
    if cached is not None:
        cache[key] = cached
        return cached

    try:
        open_d = datetime.strptime(opened_fmt.strip()[:10], "%m/%d/%Y").date()
    except ValueError:
        cache[key] = None
        return None

    start = open_d - timedelta(days=10)
    end = max(open_d, min(date.today(), open_d + timedelta(days=5)))
    closes = _daily_closes(symbol, start, end)
    price = _close_on_open_day(closes, opened_fmt)
    if price is not None:
        price = round(float(price), 4)
        _store_open_day_price(symbol, opened_fmt, price, persist=True)
    cache[key] = price
    return price

def _normalize_exec_side(side: str) -> str:
    """Normalize IB side strings into BUY/SELL."""
    s = (side or "").upper()
    if s.startswith("B"):
        return "BUY"
    if s.startswith("S"):
        return "SELL"
    return s

def _build_open_date_map(fills: list) -> dict[int, dict[str, datetime]]:
    """
    Build a map keyed by conId with earliest BUY/SELL execution times.
    Merges IB fills (often empty on Gateway) with persisted trade-log open lots.
    """
    open_date_map: dict[int, dict[str, datetime]] = {}
    for fill in fills:
        contract = getattr(fill, "contract", None)
        execution = getattr(fill, "execution", None)
        if not contract or not execution:
            continue

        con_id = getattr(contract, "conId", 0) or 0
        if not con_id:
            continue

        exec_time = getattr(execution, "time", None)
        side = _normalize_exec_side(getattr(execution, "side", ""))
        if not isinstance(exec_time, datetime) or side not in ("BUY", "SELL"):
            continue

        if con_id not in open_date_map:
            open_date_map[con_id] = {}

        prev = open_date_map[con_id].get(side)
        if not prev or exec_time < prev:
            open_date_map[con_id][side] = exec_time

    for con_id, sides in trade_log.earliest_open_dates_by_conid().items():
        if con_id not in open_date_map:
            open_date_map[con_id] = {}
        for side, iso_day in sides.items():
            try:
                dt = datetime.strptime(iso_day[:10], "%Y-%m-%d")
            except ValueError:
                continue
            prev = open_date_map[con_id].get(side)
            if not prev or dt < prev:
                open_date_map[con_id][side] = dt

    return open_date_map

def _format_strike_value(strike) -> str:
    if strike is None:
        return "N/A"
    try:
        f = float(strike)
        if f.is_integer():
            return str(int(f))
        return f"{f:.2f}"
    except (TypeError, ValueError):
        return str(strike)

def _strike_float_safe(strike) -> float | None:
    try:
        return float(strike)
    except (TypeError, ValueError):
        return None

def _gcd_abs(vals: list[int]) -> int:
    if not vals:
        return 1
    g = abs(vals[0]) or abs(vals[-1])
    if g == 0:
        return 1
    for z in vals[1:]:
        z = abs(z)
        if z == 0:
            continue
        g = math.gcd(g, z)
    return g if g > 0 else 1

def _strike_sort_tuple(leg_or_snap: dict) -> tuple[float, int]:
    s = leg_or_snap.get("strike_float")
    if s is None:
        s = leg_or_snap.get("strike")
    try:
        val = float(s) if s is not None else 0.0
    except (TypeError, ValueError):
        val = 0.0
    oc = leg_or_snap.get("option_right") or ""
    put_first = 0 if oc == "Put" else 1
    return (val, put_first)


def _strike_float_for_sort(leg_or_snap: dict) -> float:
    s = leg_or_snap.get("strike_float")
    if s is None:
        s = leg_or_snap.get("strike")
    try:
        return float(s) if s is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _sort_legs_for_display(legs: list[dict]) -> list[dict]:
    """Put spreads: higher strike on top; calls/other: low→high."""
    if not legs:
        return legs
    rights = {leg.get("option_right") for leg in legs}
    if rights == {"Put"}:
        return sorted(legs, key=_strike_float_for_sort, reverse=True)
    return sorted(legs, key=_strike_sort_tuple)


def normalize_structure_label(label: str) -> str:
    """Drop redundant lot counts; legacy name fixes (also for cached DB rows)."""
    if not label:
        return label
    s = re.sub(r"\s*\(~\d+\s*(lot|unit)s?\)", "", label, flags=re.IGNORECASE)
    s = s.replace("Bull put spread", "Credit put spread")
    return s.strip()


_normalize_structure_label = normalize_structure_label


def _strike_segments_from_snaps(snaps: list[dict]) -> list[dict]:
    """Per-strike display slice with optional P&amp;L % for the strikes column chips."""
    segs = []
    for s in _sort_legs_for_display(snaps):
        raw_pct = s.get("pct")
        pct_f = float(raw_pct) if raw_pct is not None else None
        q = int(s.get("qty", 0))
        segs.append({
            "strike": s.get("strike_disp", "N/A"),
            "pct":    pct_f,
            "suffix": "P" if s.get("option_right") == "Put" else "C" if s.get("option_right") == "Call" else "?",
            "side":   "long" if q > 0 else "short",
        })
    return segs

def _contracts_detail_line(snaps: list[dict]) -> str:
    """Formatted contract counts per strike, e.g. +2×$620P / −1×$675C"""
    cp = lambda r: ("P" if r.get("option_right") == "Put" else "C" if r.get("option_right") == "Call" else "?")
    parts = []
    for s in _sort_legs_for_display(snaps):
        q = int(s.get("qty", 0))
        disp = s.get("strike_disp", "N/A")
        parts.append(f"{q:+d}×${disp}{cp(s)}")
    return " / ".join(parts)

def _spread_structure_capital(snaps: list[dict]) -> tuple[str, float]:
    """
    Lightweight spread taxonomy + nominal capital heuristic (not broker margin).

    capital_tied ~= full strike-span ×100×lot-count (gcd of absolute contract qtys).

    Classification is heuristic for typical US equity-option vertical structures.
    """
    if len(snaps) < 2:
        return "", 0.0

    floats = []
    for s in snaps:
        sf = s.get("strike_float")
        if sf is None:
            continue
        try:
            floats.append(float(sf))
        except (TypeError, ValueError):
            continue
    strikes_known = sorted(floats)
    qty_abs = [abs(int(s["qty"])) for s in snaps]
    n_lot = _gcd_abs(qty_abs)
    mult = 100.0

    if len(strikes_known) >= 2:
        span_pts = strikes_known[-1] - strikes_known[0]
        nominal = round(span_pts * mult * n_lot, 2)
    else:
        nominal = 0.0

    rights = sorted({s.get("option_right") for s in snaps})
    if len(snaps) == 2 and len(rights) == 1 and rights[0] in ("Put", "Call"):
        a = min(snaps, key=_strike_sort_tuple)
        b = max(snaps, key=_strike_sort_tuple)
        k1, q1 = a["strike_float"], int(a["qty"])
        k2, q2 = b["strike_float"], int(b["qty"])
        if None in (k1, k2):
            pass
        elif rights[0] == "Put" and q1 != 0 and q2 != 0 and q1 * q2 < 0:
            if q1 > 0 and q2 < 0 and k2 > k1:
                return ("Credit put spread", nominal)
            if q1 < 0 and q2 > 0 and k2 > k1:
                return ("Debit put spread", nominal)
        elif rights[0] == "Call" and q1 != 0 and q2 != 0 and q1 * q2 < 0:
            if q1 > 0 and q2 < 0 and k2 > k1:
                return ("Bull call spread", nominal)
            if q1 < 0 and q2 > 0 and k2 > k1:
                return ("Bear call spread", nominal)

    puts = sum(1 for s in snaps if s.get("option_right") == "Put")
    calls = sum(1 for s in snaps if s.get("option_right") == "Call")
    mixed = puts and calls

    tag = ""
    if len(snaps) == 4 and mixed:
        tag = "four-leg mixed (possible condor/IC — est.) "
    elif len(snaps) == 3 and mixed:
        tag = "mixed call/put (butterfly/uneven — est.) "
    elif len(snaps) > 3:
        tag = "multi-leg combo (est.) "
    elif puts and calls:
        tag = "mixed call/put (est.) "

    return (f"{tag}Vertical span risk", nominal if nominal > 0 else 0.0)

def _annotate_row_caps_and_labels(pos: dict) -> None:
    """Fill spread_structure / capital_tied / contracts_detail for dashboard rows."""

    def _set_structure(label: str) -> None:
        pos["spread_structure"] = _normalize_structure_label(label)

    qty = int(pos.get("qty", 0))
    snaps_raw = pos.get("spread_legs")
    snaps = snaps_raw if isinstance(snaps_raw, list) else None

    # Options / spreads grouped under type option or spread
    if pos.get("type") == "stock":
        _set_structure("Equity")
        pos["capital_tied"] = round(abs(float(pos.get("market_value", 0))), 2)
        pos["contracts_detail"] = f"{qty:+d} shares"
        pos["strike_segments"] = []
        return

    # IB-native combo/BAG positions (single portfolio line — no expandable legs modeled)
    if pos.get("type") == "spread" and snaps is None:
        _set_structure("IB multi-leg line")
        pos["capital_tied"] = round(abs(float(pos.get("market_value", 0))), 2)
        pos["contracts_detail"] = f"{qty:+d} (broker line)"
        pos["strike_segments"] = []
        return

    # Multi-leg aggregated spread rows
    if pos.get("type") == "spread" and snaps is not None and len(snaps) > 1:
        lbl, nominal = _spread_structure_capital(snaps)
        _set_structure(lbl if lbl else "Option spread")
        pos["capital_tied"] = nominal
        pos["contracts_detail"] = pos.get("contracts_detail") or _contracts_detail_line(snaps)
        pos["strike_segments"] = _strike_segments_from_snaps(snaps)
        return

    # Single-leg options (either standalone or after grouping)
    if pos.get("type") == "option":
        oright = pos.get("option_right") or "Opt"
        sk = pos.get("strike")
        sdf = _format_strike_value(sk)
        suf = {"Put": "P", "Call": "C", "Option": "?"}.get(oright or "", "?")
        pos["contracts_detail"] = f"{qty:+d}×${sdf}{suf}"
        _set_structure(f"Single {('Put' if oright=='Put' else 'Call' if oright=='Call' else 'option')}")
        pos["capital_tied"] = round(float(pos.get("total_cost", 0)), 2)
        pos["strike_segments"] = [{
            "strike": sdf,
            "pct":    float(pos.get("pct", 0)),
            "suffix": suf,
            "side":   "long" if qty > 0 else "short",
        }]
        return

    if "spread_structure" not in pos:
        _set_structure(pos.get("type", "").title())
    else:
        _set_structure(str(pos.get("spread_structure", "")))
    pos.setdefault(
        "capital_tied",
        round(abs(float(pos.get("market_value", 0))), 2),
    )
    pos.setdefault("contracts_detail", str(abs(qty)))
    pos.setdefault("strike_segments", [])


def _tv_prefix_from_contract(c) -> str:
    from tv_symbols import listing_to_tv_prefix

    pe = (getattr(c, "primaryExchange", None) or getattr(c, "exchange", None) or "") or ""
    return listing_to_tv_prefix(pe, pe)


def _ticker_price_from_ticker(t) -> float | None:
    if not t:
        return None
    mp = getattr(t, "marketPrice", None)
    if callable(mp):
        try:
            v = float(mp())
            if not math.isnan(v) and v > 0:
                return v
        except (TypeError, ValueError):
            pass
    for attr in ("last", "close"):
        v = getattr(t, attr, None)
        if v is None:
            continue
        try:
            fv = float(v)
            if not math.isnan(fv) and fv > 0:
                return fv
        except (TypeError, ValueError):
            continue
    try:
        bid = float(getattr(t, "bid", 0) or 0)
        ask = float(getattr(t, "ask", 0) or 0)
        if bid > 0 and ask > 0:
            return (bid + ask) / 2.0
    except (TypeError, ValueError):
        pass
    return None


def _fetch_underlying_snapshots(ib: IB, symbols: set[str]) -> dict[str, dict]:
    """
    Bulk snapshot prices for underlyings; also pick a TradingView routing prefix.
    """
    out: dict[str, dict] = {}
    if not symbols:
        return out
    contracts: list = []
    for sym in sorted(symbols):
        c = Stock(sym, "SMART", "USD")
        try:
            q = ib.qualifyContracts(c)
            if q:
                contracts.append(q[0])
        except Exception:
            continue
    for sym in symbols:
        out[sym] = {"price": None, "tv_prefix": "NASDAQ", "tv_chart_symbol": f"NASDAQ:{sym}"}
    if not contracts:
        return out
    tickers: list = []
    try:
        tickers = list(ib.reqTickers(*contracts))
    except Exception:
        tickers = []
    if len(tickers) != len(contracts):
        tickers = []
        for c in contracts:
            t = None
            try:
                t = ib.reqMktData(c, "", False, False)
                ib.sleep(0.35)
                tickers.append(t)
            except Exception:
                tickers.append(None)
            finally:
                if t is not None:
                    try:
                        ib.cancelMktData(c)
                    except Exception:
                        pass
        ib.sleep(0.2)
    else:
        ib.sleep(1.2)
    for c, tk in zip(contracts, tickers):
        sym = getattr(c, "symbol", "") or ""
        px = _ticker_price_from_ticker(tk)
        pref = _tv_prefix_from_contract(c)
        out[sym] = {
            "price":           px,
            "tv_prefix":       pref,
            "tv_chart_symbol": f"{pref}:{sym}",
        }
    return out


def _enrich_potential_max_loss(pos: dict) -> None:
    """Expiry-side max loss estimate (defined-risk heuristics; not broker margin)."""
    t = pos.get("type")
    tc = float(pos.get("total_cost", 0.0))
    qty = int(pos.get("qty", 0))
    snaps = pos.get("spread_legs") if isinstance(pos.get("spread_legs"), list) else None
    cap = float(pos.get("capital_tied") or 0.0)

    if t == "stock":
        pos["potential_max_loss"] = None
        pos["potential_max_loss_fmt"] = "—"
        pos["potential_max_loss_note"] = ""
        return

    if t == "option":
        if qty > 0:
            loss = max(0.0, abs(tc))
            pos["potential_max_loss"] = round(loss, 2)
            pos["potential_max_loss_fmt"] = f"${loss:,.0f}"
            pos["potential_max_loss_note"] = "long — premium at risk"
        else:
            pos["potential_max_loss"] = None
            pos["potential_max_loss_fmt"] = "—"
            pos["potential_max_loss_note"] = "short — not modeled"
        return

    if t == "spread" and snaps is None:
        pos["potential_max_loss"] = None
        pos["potential_max_loss_fmt"] = "—"
        pos["potential_max_loss_note"] = ""
        return

    if t == "spread" and snaps is not None and len(snaps) >= 2 and cap > 1e-6:
        if tc < -1e-6:
            loss = max(0.0, cap + tc)
            pos["potential_max_loss"] = round(loss, 2)
            pos["potential_max_loss_fmt"] = f"${loss:,.0f}"
            pos["potential_max_loss_note"] = "defined-risk credit (est.)"
        elif tc > 1e-6:
            loss = max(0.0, min(tc, cap) if cap > 0 else tc)
            pos["potential_max_loss"] = round(loss, 2)
            pos["potential_max_loss_fmt"] = f"${loss:,.0f}"
            pos["potential_max_loss_note"] = "debit / premium at risk"
        else:
            pos["potential_max_loss"] = None
            pos["potential_max_loss_fmt"] = "—"
            pos["potential_max_loss_note"] = ""
        return

    pos["potential_max_loss"] = None
    pos["potential_max_loss_fmt"] = "—"
    pos["potential_max_loss_note"] = ""


def _spread_leg_snapshots(legs: list[dict]) -> list[dict]:
    """Flatten each option leg into a row-friendly snapshot for expansion UI."""
    ordered = _sort_legs_for_display(legs)
    snaps: list[dict] = []
    for leg in ordered:
        strike = leg.get("strike")
        strike_f = leg.get("_strike_float")
        if strike_f is None:
            strike_f = _strike_float_safe(strike)

        snaps.append({
            "option_right": leg.get("option_right") or "N/A",
            "strike_disp":  _format_strike_value(strike),
            "strike_float": strike_f,
            "pct": float(leg["pct"]) if "pct" in leg else None,
            "qty":              leg["qty"],
            "contracts":        abs(int(leg.get("qty", 0))),
            "expiry_date":      leg.get("expiry_date", "N/A"),
            "date_opened":      leg.get("date_opened", "N/A"),
            "days_left":        leg.get("days_left"),
            "cost_per_contract": float(leg.get("cost_per_contract", 0.0)),
            "last_price":        float(leg.get("last_price", 0.0)),
            "total_cost":        float(leg.get("total_cost", 0.0)),
            "total_current_price": float(leg.get("total_current_price", 0.0)),
            "pnl":               float(leg.get("pnl", 0.0)),
            "daily_pnl":         float(leg.get("daily_pnl", 0.0)),
            "mv_signed":         float(leg.get("market_value", 0.0)),
            "desc":              leg.get("desc", ""),
        })
    return snaps

def _combine_option_spreads(positions: list[dict]) -> list[dict]:
    """
    Combine option legs into a single spread row when same ticker/expiry has
    multiple strikes. Keep non-option rows unchanged.
    """
    grouped: dict[tuple[str, str], list[dict]] = {}
    passthrough: list[dict] = []

    for p in positions:
        if p.get("type") != "option":
            passthrough.append(p)
            continue
        key = (p["symbol"], p.get("expiry_date", "N/A"))
        grouped.setdefault(key, []).append(p)

    combined: list[dict] = []
    for (_, _), legs in grouped.items():
        strikes = {leg.get("strike") for leg in legs if leg.get("strike") is not None}
        if len(legs) < 2 or len(strikes) < 2:
            for leg in legs:
                strike = leg.get("strike")
                leg["_strike_float"] = _strike_float_safe(strike)
                leg["strikes"] = _format_strike_value(strike)
                leg["spread_legs"] = []
                leg_sn = _spread_leg_snapshots([leg])
                leg["contracts_detail"] = _contracts_detail_line(leg_sn)
                _annotate_row_caps_and_labels(leg)
            combined.extend(legs)
            continue

        qty_abs_vals = [abs(int(leg.get("qty", 0))) for leg in legs]
        n_standard_lots = _gcd_abs(qty_abs_vals)
        total_pnl = sum(float(leg.get("pnl", 0.0)) for leg in legs)
        total_daily_pnl = sum(float(leg.get("daily_pnl", 0.0)) for leg in legs)
        net_qty = sum(int(leg.get("qty", 0)) for leg in legs)
        days_left_vals = [leg.get("days_left") for leg in legs if leg.get("days_left") is not None]
        opened_dates = [leg.get("date_opened") for leg in legs if leg.get("date_opened") and leg.get("date_opened") != "N/A"]

        premium_sum_signed = sum(float(leg.get("premium_signed_basis", 0.0)) for leg in legs)
        mv_sum_signed = sum(float(leg.get("market_value", 0.0)) for leg in legs)

        premium_per_lot_signed = premium_sum_signed / n_standard_lots if n_standard_lots else premium_sum_signed
        mark_per_lot_signed = mv_sum_signed / n_standard_lots if n_standard_lots else mv_sum_signed

        net_underlying_px_equiv = premium_per_lot_signed / 100.0
        net_mark_underlying_sh = mark_per_lot_signed / 100.0

        denom = abs(premium_sum_signed)
        pct = (total_pnl / denom * 100.0) if denom > 1e-9 else 0.0

        for leg in legs:
            leg["_strike_float"] = _strike_float_safe(leg.get("strike"))

        all_puts = all(leg.get("option_right") == "Put" for leg in legs)
        sorted_strikes = sorted(strikes, reverse=all_puts)
        strike_text = "/".join(_format_strike_value(s) for s in sorted_strikes)
        snapshots = _spread_leg_snapshots(legs)

        combined.append({
            "symbol": legs[0]["symbol"],
            "type": "spread",
            "qty": net_qty,
            "contracts": sum(qty_abs_vals),
            "expiry_date": legs[0].get("expiry_date", "N/A"),
            "date_opened": _earliest_opened_display(opened_dates) if opened_dates else "N/A",
            "days_left": min(days_left_vals) if days_left_vals else None,
            "avg_cost": round(net_underlying_px_equiv, 4),
            "last_price": round(net_mark_underlying_sh, 4),
            "cost_per_contract": round(net_underlying_px_equiv, 4),
            "premium_signed_lot": round(premium_per_lot_signed, 2),
            "total_cost": round(premium_sum_signed, 2),
            "total_current_price": round(mv_sum_signed, 2),
            "market_value": round(mv_sum_signed, 2),
            "pnl": round(total_pnl, 2),
            "daily_pnl": round(total_daily_pnl, 2),
            "pct": round(pct, 2),
            "desc": f"Spread with {len(legs)} legs",
            "color": _get_color(pct),
            "strike": None,
            "strikes": strike_text,
            "spread_legs": snapshots,
            "contracts_detail": _contracts_detail_line(snapshots),
        })
        _annotate_row_caps_and_labels(combined[-1])

    out = passthrough + combined
    # Passthrough combos / stock lines that never touched option-branch annotations
    for row in passthrough:
        if "capital_tied" not in row:
            _annotate_row_caps_and_labels(row)

    return sorted(out, key=lambda x: x["symbol"])

def _fetch_from_ib() -> tuple[list, str | None, int | None]:
    """Connect to IB Gateway and pull portfolio positions."""
    ib = None
    used_port: int | None = None
    try:
        ib, used_port = ib_connect.connect_ib(2, timeout=12, readonly=True)
        portfolio  = ib.portfolio()
        try:
            fills = ib.reqExecutions()
        except Exception:
            fills = []
        trade_log.ingest_fills(fills)
        open_date_map = _build_open_date_map(fills)
        positions  = []

        day_price_cache: dict[tuple[str, str], float | None] = {}
        for item in portfolio:
            contract = item.contract
            symbol   = contract.symbol
            sec_type = contract.secType
            expiry_raw = getattr(contract, "lastTradeDateOrContractMonth", "") or ""

            if sec_type == "STK":
                pos_type   = "stock"
                multiplier = 1
                desc = f"{contract.symbol} — {int(item.position)} shares"

            elif sec_type == "OPT":
                pos_type   = "option"
                multiplier = 100
                right = "Call" if contract.right == "C" else ("Put" if contract.right == "P" else "Option")
                desc  = (f"{contract.symbol} {right} "
                         f"{contract.lastTradeDateOrContractMonth} "
                         f"${contract.strike} — {int(item.position)} contracts")
            else:
                pos_type   = "spread"
                multiplier = 100
                desc = f"{symbol} — {int(item.position)} contracts"

            avg_cost   = item.averageCost / multiplier if multiplier > 1 else item.averageCost
            cost_basis = abs(avg_cost * item.position * multiplier)
            pct        = (item.unrealizedPNL / cost_basis * 100) if cost_basis else 0.0
            total_current_price = abs(item.marketValue)
            con_id = getattr(contract, "conId", 0) or 0
            open_side = "BUY" if item.position >= 0 else "SELL"
            opened_dt = open_date_map.get(con_id, {}).get(open_side)
            if opened_dt:
                opened_fmt = _normalize_opened_display(opened_dt.strftime("%m/%d/%Y"))
            else:
                opened_fmt = "N/A"

            strike_numeric = getattr(contract, "strike", None)
            premium_signed_basis = round(float(item.averageCost) * float(item.position), 4)

            buy_price = round(avg_cost, 2) if avg_cost else None
            if pos_type == "stock" and (buy_price is None or buy_price <= 0):
                buy_price = _stock_price_on_open_day(symbol, opened_fmt, day_price_cache)
                if buy_price is not None:
                    buy_price = round(float(buy_price), 2)

            positions.append({
                "symbol":       symbol,
                "type":         pos_type,
                "qty":          int(item.position),
                "contracts":    abs(int(item.position)) if pos_type == "option" else int(item.position),
                "expiry_date":  _format_expiry(expiry_raw) if pos_type == "option" else "N/A",
                "date_opened":  opened_fmt,
                "days_left":    _days_left(expiry_raw) if pos_type == "option" else None,
                "avg_cost":     round(avg_cost, 2),
                "buy_price":    buy_price,
                "last_price":   round(item.marketPrice, 2),
                "cost_per_contract": round(avg_cost, 2),
                "total_cost":   round(cost_basis, 2),
                "total_current_price": round(total_current_price, 2),
                "market_value": round(float(item.marketValue), 2),
                "pnl":          round(item.unrealizedPNL, 2),
                "daily_pnl":    round(item.realizedPNL, 2),
                "pct":          round(pct, 2),
                "desc":         desc,
                "color":        _get_color(pct),
                "strike":       strike_numeric,
                "_strike_float": _strike_float_safe(strike_numeric),
                "option_right": right if sec_type == "OPT" else None,
                "premium_signed_basis": premium_signed_basis,
            })

        combined = _combine_option_spreads(positions)
        sym_set = {p["symbol"] for p in combined}
        snap = _fetch_underlying_snapshots(ib, sym_set)
        for p in combined:
            sym = p["symbol"]
            u = snap.get(sym, {})
            if p.get("type") == "stock":
                try:
                    lp = float(p.get("last_price", 0))
                    p["underlying_price"] = lp if lp else u.get("price")
                except (TypeError, ValueError):
                    p["underlying_price"] = u.get("price")
            else:
                p["underlying_price"] = u.get("price")
            p["tv_chart_symbol"] = u.get("tv_chart_symbol") or f"NASDAQ:{sym}"
            _enrich_potential_max_loss(p)
            p["row_ui_key"] = _row_ui_key(p)

        ib.disconnect()
        return combined, None, used_port

    except Exception as e:
        if ib and ib.isConnected():
            ib.disconnect()
        return [], str(e), None

def _assign_tab_categories(rows: list[dict]) -> None:
    for p in rows:
        p["tab_category"] = position_store.tab_category_for_position(p)


def _finalize_row_display(rows: list[dict]) -> None:
    """Normalize labels and strike order (incl. cached SQLite snapshots)."""
    for p in rows:
        if p.get("spread_structure"):
            p["spread_structure"] = normalize_structure_label(str(p["spread_structure"]))
        legs = p.get("spread_legs")
        if isinstance(legs, list) and len(legs) > 1:
            ordered = _sort_legs_for_display(legs)
            p["spread_legs"] = ordered
            if p.get("strike_segments"):
                p["strike_segments"] = _strike_segments_from_snaps(ordered)


def _update_cache():
    position_store.init_db()
    ib_rows, ib_error, ib_port = _fetch_from_ib()
    sync_meta: dict = {}

    if ib_error:
        positions = position_store.list_open_snapshots()
        _assign_tab_categories(positions)
        data_source = "local"
        if not positions:
            display_error = ib_error
        else:
            display_error = None
    else:
        sync_meta = position_store.sync_from_ib_positions(ib_rows)
        # Always display open dates from SQLite (sync writes IB snapshot fields only).
        positions = position_store.list_open_snapshots()
        _assign_tab_categories(positions)
        data_source = "ibkr"
        display_error = None

    _finalize_row_display(positions)
    _enrich_and_persist_entry_underlying(positions)

    with _lock:
        _apply_intraday_daily_pnl_locked(positions)
        _append_pnl_history_locked(positions)
        _state["positions"]    = positions
        _state["ib_raw_error"]   = ib_error
        _state["error"]        = display_error
        _state["data_source"]  = data_source
        _state["sync_meta"]    = sync_meta
        _state["ib_connected_port"] = ib_port
        _state["last_updated"] = datetime.now().strftime("%H:%M:%S")
        if data_source == "ibkr":
            now_iso = datetime.now().isoformat(timespec="seconds")
            _state["last_ib_sync_at"] = now_iso
            _state["last_ib_sync_display"] = _format_sync_display(now_iso)
            _persist_sync_time(now_iso)

    if positions:
        position_store.record_price_snapshots(positions)


def _refresh_sleep_secs() -> int:
    with _lock:
        connected = _state.get("data_source") == "ibkr"
    return POSITION_IB_SYNC_SECS if connected else POSITION_IB_RETRY_SECS


def _refresh_loop():
    while True:
        with _sync_lock:
            _update_cache()
        time.sleep(_refresh_sleep_secs())

# ── Startup helper ────────────────────────────────────────

def initialize() -> dict:
    """
    Called once at startup. Loads cached SQLite positions immediately, then
    starts background IB refresh so the web UI is available without waiting.
    """
    position_store.init_db()
    _load_persisted_sync_time()
    with _lock:
        positions = position_store.list_open_snapshots()
        _assign_tab_categories(positions)
        _finalize_row_display(positions)
        _state["positions"] = positions
        _state["last_updated"] = datetime.now().strftime("%H:%M:%S")
        _state["data_source"] = "local"
        _state["error"] = None
        _state["ib_raw_error"] = None
    start_background_refresh()
    def _bg_enrich() -> None:
        _enrich_and_persist_entry_underlying(positions)
        with _lock:
            _state["last_updated"] = datetime.now().strftime("%H:%M:%S")

    threading.Thread(target=_bg_enrich, daemon=True).start()
    return get_state()
