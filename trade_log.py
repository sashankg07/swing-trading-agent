import asyncio
import json
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from config import IB_HOST, IB_PORT, TRADE_LOG_IB_CLIENT_ID, TRADE_LOG_SYNC_SECS
from ib_insync import IB
import ib_connect

_DATA_DIR = Path(__file__).resolve().parent
_FILE_PREFIX = "daily_trade_log_"
_CACHE_BY_DAY: dict[str, dict] = {}
_ANALYSIS_STATE_PATH = _DATA_DIR / "trade_analysis_state.json"
_CLOSED_TRADES_PATH = _DATA_DIR / "closed_trades_log.json"
_ANALYSIS_STATE = {"open_lots": {}, "processed_exec_ids": []}
_CLOSED_TRADES = {"entries": []}
_ANALYSIS_LOADED = False

_SYNC_LOCK = threading.Lock()
_LAST_SYNC_STATUS: dict = {
    "at": None,
    "error": None,
    "fills": 0,
    "daily_log_new_rows": 0,
    "closed_trades_count": 0,
    "ok": None,
}

_SYNC_THREAD_STARTED = False


def _ensure_event_loop() -> None:
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


def _today_str() -> str:
    return date.today().strftime("%Y-%m-%d")


def _log_path(day_str: str) -> Path:
    return _DATA_DIR / f"{_FILE_PREFIX}{day_str}.json"


def _load_day(day_str: str) -> dict:
    if day_str in _CACHE_BY_DAY:
        return _CACHE_BY_DAY[day_str]
    p = _log_path(day_str)
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
                _CACHE_BY_DAY[day_str] = raw
                return raw
        except Exception:
            pass
    empty = {"date": day_str, "entries": []}
    _CACHE_BY_DAY[day_str] = empty
    return empty


def _save_day(day_str: str) -> None:
    payload = _CACHE_BY_DAY.get(day_str)
    if not payload:
        return
    p = _log_path(day_str)
    p.write_text(json.dumps(payload, ensure_ascii=True, separators=(",", ":")), encoding="utf-8")


def _fmt_ts(dt_value) -> str:
    if isinstance(dt_value, datetime):
        return dt_value.strftime("%Y-%m-%d %H:%M:%S")
    return str(dt_value or "")


def _date_part(ts: str) -> str:
    return (ts or "").split(" ")[0] if ts else ""


def _contract_type(contract) -> str:
    sec = (getattr(contract, "secType", "") or "").upper()
    if sec == "STK":
        return "stock"
    if sec == "OPT":
        return "option"
    if sec == "BAG":
        return "spread"
    return sec.lower() or "other"


def _option_label(contract) -> str:
    if (getattr(contract, "secType", "") or "").upper() != "OPT":
        return ""
    expiry = getattr(contract, "lastTradeDateOrContractMonth", "") or ""
    strike = getattr(contract, "strike", None)
    right = getattr(contract, "right", "") or ""
    cp = "Call" if right == "C" else "Put" if right == "P" else "Option"
    if strike is None:
        return f"{expiry} {cp}".strip()
    try:
        sf = float(strike)
        sdisp = str(int(sf)) if sf.is_integer() else f"{sf:.2f}"
    except (TypeError, ValueError):
        sdisp = str(strike)
    return f"{expiry} {cp} {sdisp}".strip()


def _contract_multiplier(contract) -> int:
    raw = getattr(contract, "multiplier", None)
    if raw in (None, "", 0):
        return 100 if (getattr(contract, "secType", "") or "").upper() == "OPT" else 1
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return 1


def _instrument_key(contract) -> str:
    con_id = getattr(contract, "conId", None)
    if con_id:
        return f"conid:{con_id}"
    symbol = getattr(contract, "symbol", "") or ""
    sec_type = getattr(contract, "secType", "") or ""
    detail = _option_label(contract)
    return f"{symbol}|{sec_type}|{detail}"


def earliest_open_dates_by_conid() -> dict[int, dict[str, str]]:
    """
    Earliest open date per contract from FIFO open lots (YYYY-MM-DD).
    Keys: conId → {'BUY': date, 'SELL': date}
    """
    _load_analysis_state()
    out: dict[int, dict[str, str]] = {}
    for key, lots in (_ANALYSIS_STATE.get("open_lots") or {}).items():
        if not str(key).startswith("conid:"):
            continue
        try:
            con_id = int(str(key).split(":", 1)[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not isinstance(lots, list):
            continue
        for lot in lots:
            if not isinstance(lot, dict):
                continue
            sign = int(lot.get("sign", 0) or 0)
            side = "BUY" if sign > 0 else "SELL"
            od = str(lot.get("open_date") or "").strip()[:10]
            if not od:
                continue
            prev = out.setdefault(con_id, {}).get(side)
            if not prev or od < prev:
                out[con_id][side] = od
    return out


def _load_analysis_state() -> None:
    global _ANALYSIS_LOADED, _ANALYSIS_STATE, _CLOSED_TRADES
    if _ANALYSIS_LOADED:
        return
    _ANALYSIS_LOADED = True

    try:
        if _ANALYSIS_STATE_PATH.exists():
            raw = json.loads(_ANALYSIS_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                open_lots = raw.get("open_lots", {})
                processed = raw.get("processed_exec_ids", [])
                if isinstance(open_lots, dict) and isinstance(processed, list):
                    _ANALYSIS_STATE = {"open_lots": open_lots, "processed_exec_ids": processed}
    except Exception:
        pass

    try:
        if _CLOSED_TRADES_PATH.exists():
            raw = json.loads(_CLOSED_TRADES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
                _CLOSED_TRADES = raw
    except Exception:
        pass


def _save_analysis_state() -> None:
    _ANALYSIS_STATE_PATH.write_text(
        json.dumps(_ANALYSIS_STATE, ensure_ascii=True, separators=(",", ":")),
        encoding="utf-8",
    )
    _CLOSED_TRADES_PATH.write_text(
        json.dumps(_CLOSED_TRADES, ensure_ascii=True, separators=(",", ":")),
        encoding="utf-8",
    )


def _side_sign(side: str) -> int:
    s = (side or "").upper()
    if s.startswith("B"):
        return 1
    if s.startswith("S"):
        return -1
    return 0


def _close_against_open_lots(
    lots: list[dict],
    close_sign: int,
    close_qty: int,
    close_price: float,
    close_ts: str,
    symbol: str,
    typ: str,
    detail: str,
    multiplier: int,
    close_exec_id: str,
) -> int:
    """
    FIFO match close quantity against opposite-side lots and emit closed trades.
    Returns matched quantity.
    """
    remaining = close_qty
    matched = 0
    i = 0
    while i < len(lots) and remaining > 0:
        lot = lots[i]
        lot_sign = int(lot.get("sign", 0))
        if lot_sign == 0 or lot_sign == close_sign:
            i += 1
            continue

        lot_qty = int(lot.get("qty", 0))
        if lot_qty <= 0:
            i += 1
            continue

        take = min(remaining, lot_qty)
        open_price = float(lot.get("price", 0.0))
        if lot_sign > 0 and close_sign < 0:
            pnl = (close_price - open_price) * take * multiplier
            direction = "long"
        elif lot_sign < 0 and close_sign > 0:
            pnl = (open_price - close_price) * take * multiplier
            direction = "short"
        else:
            pnl = 0.0
            direction = "unknown"

        _CLOSED_TRADES["entries"].append(
            {
                "symbol": symbol,
                "type": typ,
                "detail": detail,
                "direction": direction,
                "qty": take,
                "open_date": lot.get("open_date", ""),
                "open_ts": lot.get("open_ts", ""),
                "open_price": round(open_price, 4),
                "close_date": _date_part(close_ts),
                "close_ts": close_ts,
                "close_price": round(close_price, 4),
                "realized_pnl": round(pnl, 2),
                "open_exec_id": lot.get("exec_id", ""),
                "close_exec_id": close_exec_id,
                "multiplier": multiplier,
            }
        )

        lot["qty"] = lot_qty - take
        remaining -= take
        matched += take
        if lot["qty"] <= 0:
            lots.pop(i)
            continue
        i += 1
    return matched


def get_sync_status() -> dict:
    """Last IB sync outcome (in-memory); logs themselves are on disk."""
    return dict(_LAST_SYNC_STATUS)


def sync_from_ib() -> dict:
    """
    Connect to IB, fetch executions, run ingest_fills (idempotent).
    Writes daily log + FIFO ledger JSON on disk.

    Runs under one mutex end-to-end so backfill cannot overlap periodic sync / another clientId slam.
    """
    _ensure_event_loop()
    fills: list = []
    err: str | None = None
    inserted = 0

    with _SYNC_LOCK:
        ib = None
        try:
            ib, _port = ib_connect.connect_ib(TRADE_LOG_IB_CLIENT_ID, timeout=12, readonly=True)
            try:
                fills = ib.reqExecutions()
            except Exception as e:
                err = str(e)
        except Exception as e:
            err = str(e)
        finally:
            if ib and ib.isConnected():
                try:
                    ib.disconnect()
                except Exception:
                    pass

        if err is None:
            inserted = ingest_fills(fills)

    _load_analysis_state()
    closed_n = len(_CLOSED_TRADES.get("entries", []))

    global _LAST_SYNC_STATUS
    _LAST_SYNC_STATUS = {
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "error": err,
        "fills": len(fills) if fills else 0,
        "daily_log_new_rows": inserted,
        "closed_trades_count": closed_n,
        "ok": err is None,
    }
    out = dict(_LAST_SYNC_STATUS)
    return out


def start_background_trade_sync() -> None:
    """
    Periodic sync loop: run once immediately after start, then every TRADE_LOG_SYNC_SECS.
    Safe to call multiple times; only one daemon thread runs.
    """
    global _SYNC_THREAD_STARTED
    if _SYNC_THREAD_STARTED:
        return
    _SYNC_THREAD_STARTED = True

    def _loop() -> None:
        interval = max(60, TRADE_LOG_SYNC_SECS)
        while True:
            sync_from_ib()
            time.sleep(interval)

    threading.Thread(target=_loop, daemon=True, name="trade-log-ib-sync").start()


def ingest_fills(fills: list) -> int:
    """
    Persist today's IB executions with realized P&L (if available).
    De-duplicates by execution ID, so it is safe to call on each refresh.
    Returns number of newly inserted entries.
    """
    _load_analysis_state()
    day = _today_str()
    bucket = _load_day(day)
    entries = bucket["entries"]
    seen_exec_ids = {str(e.get("exec_id")) for e in entries if e.get("exec_id")}
    processed_exec_ids = set(str(x) for x in _ANALYSIS_STATE.get("processed_exec_ids", []))
    inserted = 0
    analysis_changed = False

    for fill in fills or []:
        contract = getattr(fill, "contract", None)
        execution = getattr(fill, "execution", None)
        if not contract or not execution:
            continue
        exec_id = str(getattr(execution, "execId", "") or "")
        if not exec_id:
            continue

        exec_time = getattr(execution, "time", None)
        ts = _fmt_ts(exec_time)

        side = str(getattr(execution, "side", "") or "").upper()
        shares = getattr(execution, "shares", 0) or 0
        price = getattr(execution, "price", 0.0) or 0.0
        sign = _side_sign(side)
        qty_abs = abs(int(shares))

        comm = getattr(fill, "commissionReport", None)
        realized = getattr(comm, "realizedPNL", None) if comm is not None else None
        try:
            realized_val = float(realized) if realized is not None else 0.0
        except (TypeError, ValueError):
            realized_val = 0.0

        if ts.startswith(day) and exec_id not in seen_exec_ids:
            entry = {
                "exec_id": exec_id,
                "timestamp": ts,
                "symbol": getattr(contract, "symbol", "") or "",
                "type": _contract_type(contract),
                "detail": _option_label(contract),
                "side": side,
                "qty": int(shares),
                "price": round(float(price), 4),
                "realized_pnl": round(realized_val, 2),
            }
            entries.append(entry)
            seen_exec_ids.add(exec_id)
            inserted += 1

        # Build long-term open/close ledger once per unique execution.
        if exec_id in processed_exec_ids:
            continue
        processed_exec_ids.add(exec_id)
        if sign == 0 or qty_abs <= 0:
            continue
        key = _instrument_key(contract)
        symbol = getattr(contract, "symbol", "") or ""
        typ = _contract_type(contract)
        detail = _option_label(contract)
        mult = _contract_multiplier(contract)
        lots = _ANALYSIS_STATE["open_lots"].setdefault(key, [])

        matched = _close_against_open_lots(
            lots=lots,
            close_sign=sign,
            close_qty=qty_abs,
            close_price=float(price),
            close_ts=ts,
            symbol=symbol,
            typ=typ,
            detail=detail,
            multiplier=mult,
            close_exec_id=exec_id,
        )
        leftover = qty_abs - matched
        if leftover > 0:
            lots.append(
                {
                    "sign": sign,
                    "qty": leftover,
                    "price": round(float(price), 4),
                    "open_ts": ts,
                    "open_date": _date_part(ts),
                    "exec_id": exec_id,
                }
            )
        analysis_changed = True

    if inserted:
        entries.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        _save_day(day)
    if analysis_changed:
        _ANALYSIS_STATE["processed_exec_ids"] = sorted(processed_exec_ids)
        _save_analysis_state()
    return inserted


def get_day(day_str: str | None = None) -> dict:
    day = day_str or _today_str()
    bucket = _load_day(day)
    entries = list(bucket.get("entries", []))
    total = round(sum(float(e.get("realized_pnl", 0.0)) for e in entries), 2)
    return {"date": day, "entries": entries, "realized_total": total, "count": len(entries)}


def get_closed_trades(limit: int = 300) -> dict:
    _load_analysis_state()
    rows = list(_CLOSED_TRADES.get("entries", []))
    rows.sort(key=lambda x: x.get("close_ts", ""), reverse=True)
    if limit > 0:
        rows = rows[:limit]
    total = round(sum(float(e.get("realized_pnl", 0.0)) for e in rows), 2)
    return {"entries": rows, "count": len(rows), "realized_total": total}


def _parse_day(day_str: str | None) -> date | None:
    if not day_str:
        return None
    try:
        return datetime.strptime(day_str, "%Y-%m-%d").date()
    except ValueError:
        return None


def get_closed_trades_sections(limit_each: int = 300) -> dict:
    _load_analysis_state()
    all_rows = list(_CLOSED_TRADES.get("entries", []))
    all_rows.sort(key=lambda x: x.get("close_ts", ""), reverse=True)
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)

    today_rows = []
    week_rows = []
    month_rows = []
    for row in all_rows:
        d = _parse_day(row.get("close_date"))
        if not d:
            continue
        if d == today:
            today_rows.append(row)
        if d >= week_start:
            week_rows.append(row)
        if d >= month_start:
            month_rows.append(row)

    def _pack(rows: list[dict]) -> dict:
        if limit_each > 0:
            rows = rows[:limit_each]
        total = round(sum(float(e.get("realized_pnl", 0.0)) for e in rows), 2)
        return {"entries": rows, "count": len(rows), "realized_total": total}

    return {
        "today": _pack(today_rows),
        "week": _pack(week_rows),
        "month": _pack(month_rows),
    }


def _open_position_trade_row(position: dict) -> dict | None:
    """Map current IBKR portfolio row → unified trades table dict (still open)."""
    qty_raw = position.get("qty")
    try:
        qty = int(qty_raw)
    except (TypeError, ValueError):
        return None
    if qty == 0:
        return None

    typ = position.get("type") or ""
    detail = ""
    if typ == "option":
        sk = position.get("strike")
        sr = ""
        try:
            if sk is not None:
                sf = float(sk)
                sr = str(int(sf)) if sf.is_integer() else f"{sf:.2f}"
        except (TypeError, ValueError):
            sr = str(sk or "")
        oright = position.get("option_right") or ""
        detail = " ".join(
            str(x)
            for x in (position.get("expiry_date", ""), oright, f"${sr}".strip("$") if sr else "")
            if x not in ("", None, "N/A")
        ).strip()
    elif typ == "spread":
        detail = (
            position.get("contracts_detail")
            or position.get("strikes")
            or position.get("spread_structure")
            or ""
        )
        if position.get("expiry_date"):
            detail = (detail + (" · " + str(position["expiry_date"])) if detail else str(position["expiry_date"]))
    elif typ == "stock":
        detail = ""

    open_px = float(position.get("cost_per_contract", position.get("avg_cost", 0)) or 0)
    close_px_live = float(position.get("last_price", 0) or 0)
    unreal = float(position.get("pnl", 0) or 0)

    od = position.get("date_opened") or "—"

    return {
        "row_kind": "open",
        "symbol": position.get("symbol") or "",
        "type": typ,
        "detail": detail,
        "direction": "long" if qty > 0 else "short",
        "qty": abs(qty),
        "open_date": od if od != "N/A" else "—",
        "open_price": round(open_px, 4),
        "close_date": "—",
        "close_price": round(close_px_live, 4) if close_px_live else 0,
        # Column header says realized — for open legs we surface unreal here (see page note).
        "realized_pnl": round(unreal, 2),
    }


def _closed_row_with_kind(entry: dict) -> dict:
    out = dict(entry)
    out["row_kind"] = "closed"
    return out


def _infer_bitx_closed_from_today_execs(entries: list[dict]) -> list[dict]:
    """Pair today's BITX executions (same detail) BOT vs SLD → synthetic closed rows if missing from FIFO."""
    by_key: dict[str, list[dict]] = {}
    for e in entries:
        if (str(e.get("symbol", ""))).upper() != "BITX":
            continue
        if str(e.get("type")) != "option":
            continue
        dkey = str(e.get("detail") or "")
        ts = str(e.get("timestamp") or "")
        if not ts:
            continue
        by_key.setdefault(dkey, []).append(e)

    synthetic: list[dict] = []
    mult_opt = 100

    for dkey, grp in by_key.items():
        grp = sorted(grp, key=lambda x: x.get("timestamp", ""))
        long_queue: list[dict] = []
        short_queue: list[dict] = []

        for ev in grp:
            side_raw = str(ev.get("side", "")).upper()
            qty = abs(int(ev.get("qty") or ev.get("shares") or 0))
            if qty <= 0:
                continue
            px = float(ev.get("price") or 0)
            ts = ev.get("timestamp") or ""

            if side_raw in ("BOT", "BUY", "B"):
                long_queue.append({"ev": ev, "qty_remaining": qty, "price": px, "ts": ts})
                continue
            if side_raw in ("SLD", "SELL", "S", "SLD"):  # SLD typo safety
                # Close longs FIFO
                rem_s = qty
                while rem_s > 0 and long_queue:
                    lot = long_queue[0]
                    take = min(rem_s, lot["qty_remaining"])
                    open_px = lot["price"]
                    close_px = px
                                        # long: buy open, sell close
                    pnl = (close_px - open_px) * take * mult_opt
                    ots = lot["ts"]
                    synthetic.append(
                        {
                            "row_kind": "closed",
                            "symbol": "BITX",
                            "type": "option",
                            "detail": dkey,
                            "direction": "long",
                            "qty": take,
                            "open_date": _date_part(str(ots)),
                            "open_price": round(open_px, 4),
                            "close_date": _date_part(str(ts)),
                            "close_ts": str(ts),
                            "close_price": round(close_px, 4),
                            "realized_pnl": round(pnl, 2),
                            "open_exec_id": str(lot["ev"].get("exec_id", "")),
                            "close_exec_id": str(ev.get("exec_id", "")),
                            "multiplier": mult_opt,
                            "sync_source": "paired_daily_exec_bitx",
                        }
                    )
                    lot["qty_remaining"] -= take
                    rem_s -= take
                    if lot["qty_remaining"] <= 0:
                        long_queue.pop(0)
                if rem_s > 0:
                    short_queue.append({"ev": ev, "qty_remaining": rem_s, "price": px, "ts": ts})
                continue

        # Optionally close shorts with buys — rare for user flow
        pass

    return synthetic


def _dedupe_closed_vs_existing(new_rows: list[dict], existing: list[dict]) -> list[dict]:
    sigs = set()
    for x in existing:
        key = (
            str(x.get("symbol", "")),
            str(x.get("detail", "")),
            str(x.get("close_exec_id") or ""),
            str(x.get("close_ts") or ""),
            int(x.get("qty") or 0),
        )
        sigs.add(key)

    out = []
    for r in new_rows:
        sig = (
            str(r.get("symbol", "")),
            str(r.get("detail", "")),
            str(r.get("close_exec_id") or ""),
            str(r.get("close_ts") or ""),
            int(r.get("qty") or 0),
        )
        if sig in sigs:
            continue
        sigs.add(sig)
        out.append(r)
    return out


def build_traded_log_dashboard(ib_positions: list[dict]) -> dict:
    """
    Three unified sections for /trades: daily / weekly / monthly.
    Same table shape: SYMBOL … REALIZED column (opens show unrealized in that slot).
    """
    _load_analysis_state()
    open_rows = sorted(
        [_r for p in ib_positions if (_r := _open_position_trade_row(p))],
        key=lambda r: ((r["symbol"] or "").lower()),
    )

    closed_sections_src = get_closed_trades_sections(limit_each=9999)
    day_exec = get_day()

    bitx_syn = _infer_bitx_closed_from_today_execs(day_exec["entries"])

    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)

    def augment_closed(primary: list[dict]) -> list[dict]:
        extra = []
        ds = {_parse_day(c.get("close_date")) for c in primary}
        ds.discard(None)
        if today in ds or any(bitx_syn):
            extra.extend(_dedupe_closed_vs_existing(bitx_syn, primary))
        return [_closed_row_with_kind(x) for x in primary + extra]

    closed_today = augment_closed(list(closed_sections_src["today"]["entries"]))
    closed_week = augment_closed(list(closed_sections_src["week"]["entries"]))
    closed_month = augment_closed(list(closed_sections_src["month"]["entries"]))

    closed_today.sort(key=lambda x: (x.get("close_ts") or ""), reverse=True)
    closed_week.sort(key=lambda x: (x.get("close_ts") or ""), reverse=True)
    closed_month.sort(key=lambda x: (x.get("close_ts") or ""), reverse=True)

    def finalize(label: str, closed_list: list[dict]) -> dict:
        rows = [*open_rows, *closed_list]
        c_only = [r for r in closed_list]
        unreal_open = round(sum(float(r.get("realized_pnl") or 0) for r in open_rows), 2)
        real_closed = round(sum(float(r.get("realized_pnl") or 0) for r in c_only), 2)
        return {
            "label": label,
            "entries": rows,
            "open_count": len(open_rows),
            "closed_count": len(c_only),
            "unreal_open_total": unreal_open,
            "realized_closed_total": real_closed,
        }

    return {
        "trades_log_daily": finalize("daily", closed_today),
        "trades_log_weekly": finalize("weekly", closed_week),
        "trades_log_monthly": finalize("monthly", closed_month),
    }
