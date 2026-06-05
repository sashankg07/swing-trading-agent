"""
Local SQLite persistence for open and closed positions.

Why SQLite:
- Zero extra infrastructure (fits this single-process Flask app)
- ACID transactions for sync reconcile (open/close on IB pull)
- Simple date-range queries for history filters
- Stdlib sqlite3 — no new dependencies
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import market_calendar

_DB_PATH = Path(__file__).resolve().parent / "data" / "positions.db"
_MIGRATIONS_PATH = Path(__file__).resolve().parent / "data" / "position_store_migrations.json"
_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(_DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _today_str() -> str:
    return date.today().strftime("%Y-%m-%d")


def _opened_fmt_to_iso(opened_fmt: str | None) -> str | None:
    if not opened_fmt or opened_fmt == "N/A":
        return None
    try:
        d = datetime.strptime(str(opened_fmt).strip()[:10], "%m/%d/%Y").date()
        return market_calendar.normalize_market_open_date(d).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _normalize_open_iso(iso: str | None) -> str | None:
    return market_calendar.normalize_iso(iso)


def _default_new_open_iso() -> str:
    return market_calendar.previous_market_open_iso()


def _earliest_iso_date(*candidates: str | None) -> str | None:
    parsed: list[date] = []
    for raw in candidates:
        if not raw:
            continue
        try:
            parsed.append(datetime.strptime(str(raw)[:10], "%Y-%m-%d").date())
        except ValueError:
            continue
    if not parsed:
        return None
    return min(parsed).strftime("%Y-%m-%d")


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


def _canonical_strikes_key(stk_raw: str | None) -> str:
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


def _position_signature(p: dict) -> tuple[str, str, str, str]:
    sym = str(p.get("symbol") or "")
    exp = str(p.get("expiry_date") or "N/A")
    typ = str(p.get("position_type") or p.get("type") or "")
    stk = _canonical_strikes_key(str(p.get("strikes") or ""))
    if not stk and p.get("strike") is not None:
        stk = _format_strike_value(p.get("strike"))
    return sym, exp, typ, stk


def _find_legacy_open_date(conn: sqlite3.Connection, p: dict, *, exclude_key: str | None = None) -> str | None:
    """Match prior DB row for same instrument when row_ui_key format changed."""
    sym, exp, typ, stk = _position_signature(p)
    rows = conn.execute(
        """
        SELECT open_date, created_at, snapshot_json, row_ui_key
        FROM positions
        WHERE symbol = ? AND open_date IS NOT NULL
        ORDER BY open_date ASC
        """,
        (sym,),
    ).fetchall()
    for r in rows:
        if exclude_key and r["row_ui_key"] == exclude_key:
            continue
        try:
            snap = json.loads(r["snapshot_json"])
        except (TypeError, json.JSONDecodeError):
            snap = {}
        if not isinstance(snap, dict):
            continue
        rsym, rexp, rtyp, rstk = _position_signature(
            {
                "symbol": snap.get("symbol", r["row_ui_key"].split("|")[0] if r["row_ui_key"] else sym),
                "expiry_date": snap.get("expiry_date", exp),
                "type": snap.get("type", typ),
                "strikes": snap.get("strikes", ""),
                "strike": snap.get("strike"),
            }
        )
        if rsym == sym and rexp == exp and rtyp == typ and rstk == stk:
            return _resolve_open_iso(
                ib_iso=None,
                db_open=r["open_date"],
                db_created=r["created_at"],
            )
    return None


def _resolve_open_iso(
    *,
    ib_iso: str | None,
    db_open: str | None,
    db_created: str | None,
) -> str | None:
    """
    Pick best open date. Never invent today when the row was first tracked earlier.
    IB Gateway often returns no executions; created_at is the fallback floor.
    """
    created_iso = (db_created or "")[:10] or None
    candidates = [c for c in (ib_iso, db_open, created_iso) if c]
    resolved = _earliest_iso_date(*candidates)
    if not resolved:
        return None
    today = _today_str()
    if (
        created_iso
        and created_iso < today
        and resolved >= today
        and (db_open is None or db_open >= today)
    ):
        return _earliest_iso_date(created_iso, ib_iso) or created_iso
    return resolved


def _run_migrations(conn: sqlite3.Connection) -> None:
    try:
        conn.execute(
            "ALTER TABLE positions ADD COLUMN prompt_close_price INTEGER NOT NULL DEFAULT 0"
        )
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute(
            "ALTER TABLE price_history ADD COLUMN entry_position_price REAL"
        )
    except sqlite3.OperationalError:
        pass

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            row_ui_key TEXT NOT NULL,
            symbol TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            underlying_price REAL,
            position_mark REAL,
            unrealized_pnl REAL,
            entry_underlying REAL,
            UNIQUE(row_ui_key, recorded_at)
        );
        CREATE INDEX IF NOT EXISTS idx_ph_key_time ON price_history(row_ui_key, recorded_at);
        """
    )

    flags: dict = {}
    try:
        if _MIGRATIONS_PATH.exists():
            flags = json.loads(_MIGRATIONS_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        flags = {}

    if not flags.get("cleared_legacy_close_prompts_v1"):
        conn.execute(
            """
            UPDATE positions
            SET prompt_close_price = 0
            WHERE needs_close_price = 1
            """
        )
        flags["cleared_legacy_close_prompts_v1"] = True
        _MIGRATIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _MIGRATIONS_PATH.write_text(
            json.dumps(flags, separators=(",", ":"), ensure_ascii=True),
            encoding="utf-8",
        )

    if not flags.get("repaired_open_dates_v1"):
        rows = conn.execute(
            """
            SELECT row_ui_key, open_date, created_at, snapshot_json
            FROM positions
            WHERE status = 'open'
            """
        ).fetchall()
        for r in rows:
            created_day = (r["created_at"] or "")[:10]
            open_day = (r["open_date"] or "")[:10]
            ib_iso = None
            try:
                snap = json.loads(r["snapshot_json"])
                if isinstance(snap, dict):
                    ib_iso = _opened_fmt_to_iso(snap.get("date_opened"))
            except (TypeError, json.JSONDecodeError):
                snap = {}
            candidate = _earliest_iso_date(ib_iso, open_day if open_day != created_day else ib_iso)
            if candidate and candidate != open_day:
                conn.execute(
                    "UPDATE positions SET open_date = ? WHERE row_ui_key = ?",
                    (candidate, r["row_ui_key"]),
                )
        flags["repaired_open_dates_v1"] = True
        _MIGRATIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _MIGRATIONS_PATH.write_text(
            json.dumps(flags, separators=(",", ":"), ensure_ascii=True),
            encoding="utf-8",
        )

    if not flags.get("repaired_open_dates_v2"):
        today = _today_str()
        rows = conn.execute(
            """
            SELECT row_ui_key, open_date, created_at
            FROM positions
            WHERE status = 'open'
            """
        ).fetchall()
        for r in rows:
            created = (r["created_at"] or "")[:10]
            open_d = (r["open_date"] or "")[:10]
            if not created:
                continue
            fix = None
            if open_d and open_d > created:
                fix = created
            elif open_d == today and created < today:
                fix = created
            elif not open_d:
                fix = created
            if fix and fix != open_d:
                conn.execute(
                    "UPDATE positions SET open_date = ? WHERE row_ui_key = ?",
                    (fix, r["row_ui_key"]),
                )
        flags["repaired_open_dates_v2"] = True
        _MIGRATIONS_PATH.write_text(
            json.dumps(flags, separators=(",", ":"), ensure_ascii=True),
            encoding="utf-8",
        )

    if not flags.get("repaired_open_dates_v3"):
        rows = conn.execute(
            """
            SELECT row_ui_key, symbol, open_date, created_at, snapshot_json, status
            FROM positions
            """
        ).fetchall()
        for r in rows:
            try:
                snap = json.loads(r["snapshot_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(snap, dict):
                continue
            legacy = _find_legacy_open_date(conn, snap)
            if not legacy:
                continue
            open_d = (r["open_date"] or "")[:10]
            if not open_d or legacy < open_d:
                conn.execute(
                    "UPDATE positions SET open_date = ? WHERE row_ui_key = ?",
                    (legacy, r["row_ui_key"]),
                )
        flags["repaired_open_dates_v3"] = True
        _MIGRATIONS_PATH.write_text(
            json.dumps(flags, separators=(",", ":"), ensure_ascii=True),
            encoding="utf-8",
        )

    if not flags.get("repaired_open_dates_v4"):
        rows = conn.execute(
            """
            SELECT row_ui_key, open_date, snapshot_json
            FROM positions
            WHERE open_date IS NOT NULL
            """
        ).fetchall()
        for r in rows:
            open_d = (r["open_date"] or "")[:10]
            try:
                d = datetime.strptime(open_d, "%Y-%m-%d").date()
            except ValueError:
                continue
            if market_calendar.is_us_market_open_day(d):
                continue
            fixed = market_calendar.normalize_market_open_date(d).strftime("%Y-%m-%d")
            snap: dict = {}
            try:
                raw = json.loads(r["snapshot_json"])
                if isinstance(raw, dict):
                    snap = raw
            except (TypeError, json.JSONDecodeError):
                pass
            snap["date_opened"] = _format_open_date_display(fixed)
            conn.execute(
                "UPDATE positions SET open_date = ?, snapshot_json = ? WHERE row_ui_key = ?",
                (
                    fixed,
                    json.dumps(snap, separators=(",", ":"), ensure_ascii=True),
                    r["row_ui_key"],
                ),
            )
        flags["repaired_open_dates_v4"] = True
        _MIGRATIONS_PATH.write_text(
            json.dumps(flags, separators=(",", ":"), ensure_ascii=True),
            encoding="utf-8",
        )


def init_db() -> None:
    with _lock:
        conn = _conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    row_ui_key TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'open',
                    symbol TEXT NOT NULL,
                    position_type TEXT NOT NULL,
                    tab_category TEXT NOT NULL,
                    con_ids TEXT,
                    open_date TEXT,
                    close_date TEXT,
                    close_price REAL,
                    needs_close_price INTEGER NOT NULL DEFAULT 0,
                    snapshot_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_ib_sync_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_pos_status ON positions(status);
                CREATE INDEX IF NOT EXISTS idx_pos_close_date ON positions(close_date);
                CREATE INDEX IF NOT EXISTS idx_pos_tab ON positions(tab_category);
                """
            )
            _run_migrations(conn)
            conn.commit()
        finally:
            conn.close()


def tab_category_for_position(p: dict) -> str:
    """UI tab bucket: stock | put | call | spread (mixed legs)."""
    t = p.get("type") or ""
    if t == "stock":
        return "stock"
    if t == "option":
        r = (p.get("option_right") or "").lower()
        if r == "put":
            return "put"
        if r == "call":
            return "call"
        return "spread"
    if t == "spread":
        legs = p.get("spread_legs") or []
        rights = {str(leg.get("option_right", "")).lower() for leg in legs}
        if rights == {"put"}:
            return "put"
        if rights == {"call"}:
            return "call"
        return "spread"
    return "spread"


def _format_open_date_display(iso_date: str | None) -> str:
    if not iso_date:
        return "N/A"
    try:
        d = datetime.strptime(iso_date[:10], "%Y-%m-%d").date()
        return d.strftime("%m/%d/%Y")
    except ValueError:
        return iso_date


def _snapshot_from_row(row: sqlite3.Row) -> dict:
    try:
        data = json.loads(row["snapshot_json"])
    except (TypeError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if row["open_date"]:
        data["date_opened"] = _format_open_date_display(row["open_date"])
    data["row_ui_key"] = row["row_ui_key"]
    data["_db_status"] = row["status"]
    data["_needs_close_price"] = bool(row["needs_close_price"])
    return data


def list_open_snapshots() -> list[dict]:
    """All open positions as display dicts (offline / IB-down path)."""
    init_db()
    with _lock:
        conn = _conn()
        try:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status = 'open' ORDER BY symbol"
            ).fetchall()
            return [_snapshot_from_row(r) for r in rows]
        finally:
            conn.close()


def persist_entry_prices(positions: list[dict]) -> None:
    """Save entry_underlying_price into snapshot_json so restarts keep open-day stock prices."""
    if not positions:
        return
    init_db()
    with _lock:
        conn = _conn()
        try:
            for p in positions:
                key = p.get("row_ui_key")
                if not key:
                    continue
                entry = p.get("entry_underlying_price")
                if entry is None:
                    continue
                try:
                    entry_f = round(float(entry), 4)
                except (TypeError, ValueError):
                    continue
                row = conn.execute(
                    "SELECT snapshot_json FROM positions WHERE row_ui_key = ?",
                    (key,),
                ).fetchone()
                if not row:
                    continue
                try:
                    snap = json.loads(row["snapshot_json"])
                except (TypeError, json.JSONDecodeError):
                    snap = {}
                if not isinstance(snap, dict):
                    snap = {}
                prev = snap.get("entry_underlying_price")
                try:
                    if prev is not None and round(float(prev), 4) == entry_f:
                        continue
                except (TypeError, ValueError):
                    pass
                snap["entry_underlying_price"] = entry_f
                conn.execute(
                    "UPDATE positions SET snapshot_json = ?, updated_at = ? WHERE row_ui_key = ?",
                    (
                        json.dumps(snap, separators=(",", ":"), ensure_ascii=True),
                        _now_iso(),
                        key,
                    ),
                )
            conn.commit()
        finally:
            conn.close()


def list_pending_close() -> list[dict]:
    init_db()
    with _lock:
        conn = _conn()
        try:
            rows = conn.execute(
                """
                SELECT * FROM positions
                WHERE status = 'pending_close'
                  AND needs_close_price = 1
                  AND prompt_close_price = 1
                ORDER BY close_date DESC, symbol
                """
            ).fetchall()
            out = []
            for r in rows:
                snap = _snapshot_from_row(r)
                snap["close_date"] = r["close_date"]
                snap["close_price"] = r["close_price"]
                snap["id"] = r["id"]
                out.append(snap)
            return out
        finally:
            conn.close()


def get_open_keys() -> set[str]:
    init_db()
    with _lock:
        conn = _conn()
        try:
            rows = conn.execute(
                "SELECT row_ui_key FROM positions WHERE status = 'open'"
            ).fetchall()
            return {r["row_ui_key"] for r in rows}
        finally:
            conn.close()


def get_open_record(row_ui_key: str) -> dict | None:
    init_db()
    with _lock:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT * FROM positions WHERE row_ui_key = ? AND status = 'open'",
                (row_ui_key,),
            ).fetchone()
            if not row:
                return None
            return dict(row)
        finally:
            conn.close()


def get_record_by_key(row_ui_key: str) -> dict | None:
    """Any-status row by stable key (open, closed, or pending_close)."""
    init_db()
    with _lock:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT * FROM positions WHERE row_ui_key = ?",
                (row_ui_key,),
            ).fetchone()
            if not row:
                return None
            return dict(row)
        finally:
            conn.close()


def upsert_open(
    position: dict,
    *,
    open_date: str | None = None,
    con_ids: list[int] | None = None,
    ib_synced: bool = True,
) -> None:
    init_db()
    key = position.get("row_ui_key") or ""
    if not key:
        return
    now = _now_iso()
    od = _normalize_open_iso(open_date) or _default_new_open_iso()
    tab = tab_category_for_position(position)
    con_json = json.dumps(con_ids or [])
    with _lock:
        conn = _conn()
        try:
            existing = conn.execute(
                "SELECT id, open_date, snapshot_json FROM positions WHERE row_ui_key = ?",
                (key,),
            ).fetchone()
            sync_at = now if ib_synced else None
            if existing:
                try:
                    prev_snap = json.loads(existing["snapshot_json"] or "{}")
                    if isinstance(prev_snap, dict):
                        prev_entry = prev_snap.get("entry_underlying_price")
                        if prev_entry is not None and not position.get("entry_underlying_price"):
                            position["entry_underlying_price"] = prev_entry
                except (TypeError, json.JSONDecodeError):
                    pass
                snap = json.dumps(position, separators=(",", ":"), ensure_ascii=True)
                if existing["open_date"]:
                    # open_date is immutable once stored — column and snapshot never change.
                    position["date_opened"] = _format_open_date_display(existing["open_date"])
                    snap = json.dumps(position, separators=(",", ":"), ensure_ascii=True)
                    conn.execute(
                        """
                        UPDATE positions SET
                            status = 'open',
                            symbol = ?,
                            position_type = ?,
                            tab_category = ?,
                            con_ids = ?,
                            snapshot_json = ?,
                            updated_at = ?,
                            last_ib_sync_at = COALESCE(?, last_ib_sync_at),
                            needs_close_price = 0,
                            prompt_close_price = 0
                        WHERE row_ui_key = ?
                        """,
                        (
                            position.get("symbol", ""),
                            position.get("type", ""),
                            tab,
                            con_json,
                            snap,
                            now,
                            sync_at,
                            key,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE positions SET
                            status = 'open',
                            symbol = ?,
                            position_type = ?,
                            tab_category = ?,
                            con_ids = ?,
                            open_date = ?,
                            snapshot_json = ?,
                            updated_at = ?,
                            last_ib_sync_at = COALESCE(?, last_ib_sync_at),
                            needs_close_price = 0,
                            prompt_close_price = 0
                        WHERE row_ui_key = ?
                        """,
                        (
                            position.get("symbol", ""),
                            position.get("type", ""),
                            tab,
                            con_json,
                            od,
                            snap,
                            now,
                            sync_at,
                            key,
                        ),
                    )
            else:
                snap = json.dumps(position, separators=(",", ":"), ensure_ascii=True)
                conn.execute(
                    """
                    INSERT INTO positions (
                        row_ui_key, status, symbol, position_type, tab_category,
                        con_ids, open_date, snapshot_json, created_at, updated_at,
                        last_ib_sync_at
                    ) VALUES (?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        position.get("symbol", ""),
                        position.get("type", ""),
                        tab,
                        con_json,
                        od,
                        snap,
                        now,
                        now,
                        sync_at,
                    ),
                )
            conn.commit()
        finally:
            conn.close()


def mark_closed(
    row_ui_key: str,
    *,
    close_date: str | None = None,
    close_price: float | None = None,
    needs_close_price: bool = False,
) -> None:
    init_db()
    cd = close_date or _today_str()
    now = _now_iso()
    status = "pending_close" if needs_close_price else "closed"
    prompt = 1 if needs_close_price else 0
    with _lock:
        conn = _conn()
        try:
            conn.execute(
                """
                UPDATE positions SET
                    status = ?,
                    close_date = ?,
                    close_price = ?,
                    needs_close_price = ?,
                    prompt_close_price = ?,
                    updated_at = ?
                WHERE row_ui_key = ? AND status = 'open'
                """,
                (
                    status,
                    cd,
                    close_price,
                    1 if needs_close_price else 0,
                    prompt,
                    now,
                    row_ui_key,
                ),
            )
            conn.commit()
        finally:
            conn.close()


def save_close_prices(entries: list[dict]) -> int:
    """
    entries: [{ row_ui_key or id, close_price }]
    Returns count updated.
    """
    init_db()
    updated = 0
    with _lock:
        conn = _conn()
        try:
            for e in entries:
                price = e.get("close_price")
                if price is None:
                    continue
                try:
                    fp = float(price)
                except (TypeError, ValueError):
                    continue
                key = e.get("row_ui_key")
                pid = e.get("id")
                if key:
                    cur = conn.execute(
                        """
                        UPDATE positions SET
                            close_price = ?,
                            needs_close_price = 0,
                            prompt_close_price = 0,
                            status = 'closed',
                            updated_at = ?
                        WHERE row_ui_key = ? AND needs_close_price = 1
                        """,
                        (fp, _now_iso(), key),
                    )
                elif pid is not None:
                    cur = conn.execute(
                        """
                        UPDATE positions SET
                            close_price = ?,
                            needs_close_price = 0,
                            prompt_close_price = 0,
                            status = 'closed',
                            updated_at = ?
                        WHERE id = ? AND needs_close_price = 1
                        """,
                        (fp, _now_iso(), int(pid)),
                    )
                else:
                    continue
                updated += cur.rowcount
            conn.commit()
            return updated
        finally:
            conn.close()


def _period_start(period: str) -> date | None:
    today = date.today()
    if period == "today":
        return today
    if period == "3d":
        return today - timedelta(days=3)
    if period == "week":
        return today - timedelta(days=today.weekday())
    if period == "month":
        return today.replace(day=1)
    if period == "year":
        return today.replace(month=1, day=1)
    return None


def list_closed_history(
    *,
    period: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 500,
) -> dict:
    init_db()
    clauses = ["status IN ('closed', 'pending_close')", "close_date IS NOT NULL"]
    params: list[Any] = []

    if start_date:
        clauses.append("close_date >= ?")
        params.append(start_date[:10])
    elif period:
        ps = _period_start(period)
        if ps:
            clauses.append("close_date >= ?")
            params.append(ps.strftime("%Y-%m-%d"))

    if end_date:
        clauses.append("close_date <= ?")
        params.append(end_date[:10])

    where = " AND ".join(clauses)
    sql = f"""
        SELECT * FROM positions
        WHERE {where}
        ORDER BY close_date DESC, symbol
        LIMIT ?
    """
    params.append(limit)

    with _lock:
        conn = _conn()
        try:
            rows = conn.execute(sql, params).fetchall()
            entries = []
            total_pnl = 0.0
            for r in rows:
                snap = _snapshot_from_row(r)
                cp = r["close_price"]
                pnl_est = _estimate_realized_pnl(snap, cp)
                total_pnl += pnl_est
                entries.append(
                    {
                        "row_ui_key": r["row_ui_key"],
                        "symbol": r["symbol"],
                        "position_type": r["position_type"],
                        "tab_category": r["tab_category"],
                        "open_date": r["open_date"],
                        "close_date": r["close_date"],
                        "close_price": cp,
                        "needs_close_price": bool(r["needs_close_price"]),
                        "open_date_display": _format_open_date_display(r["open_date"]),
                        "close_date_display": _format_open_date_display(r["close_date"]),
                        "desc": snap.get("desc", ""),
                        "pnl_est": round(pnl_est, 2),
                        "snapshot": snap,
                    }
                )
            return {
                "entries": entries,
                "count": len(entries),
                "realized_total": round(total_pnl, 2),
                "period": period,
                "start_date": start_date,
                "end_date": end_date,
            }
        finally:
            conn.close()


def _estimate_realized_pnl(snap: dict, close_price: float | None) -> float:
    """Rough P&L from cost basis and user/broker close price when available."""
    if close_price is None:
        return float(snap.get("pnl", 0.0))
    try:
        cp = float(close_price)
    except (TypeError, ValueError):
        return float(snap.get("pnl", 0.0))
    t = snap.get("type")
    qty = abs(int(snap.get("qty", 0) or 0))
    if t == "stock":
        avg = float(snap.get("avg_cost", 0) or 0)
        sign = 1 if int(snap.get("qty", 0) or 0) >= 0 else -1
        return round((cp - avg) * qty * sign, 2)
    # Options: close_price treated as $/share mark; cost_per_contract is $/share
    cost_sh = float(snap.get("cost_per_contract", 0) or 0)
    net_qty = int(snap.get("qty", 0) or 0)
    mult = 100.0
    return round((cp - cost_sh) * net_qty * mult, 2)


def pending_close_count() -> int:
    """Positions closed via IB sync that still need a user-entered close price."""
    init_db()
    with _lock:
        conn = _conn()
        try:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM positions
                WHERE status = 'pending_close'
                  AND needs_close_price = 1
                  AND prompt_close_price = 1
                """
            ).fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()


def sync_from_ib_positions(ib_rows: list[dict]) -> dict:
    """
    Reconcile IB snapshot with local open rows.
    - New keys (not in SQLite) → open_date from IB if available (trading day), else previous session; set once
    - Existing keys → keep stored open_date forever; only refresh snapshot fields
    - Missing keys → closed (pending if no close price)
    """
    init_db()
    today = _today_str()
    ib_keys = {p["row_ui_key"] for p in ib_rows if p.get("row_ui_key")}
    db_keys = get_open_keys()

    new_count = 0
    closed_count = 0
    newly_closed_needing_price: list[dict] = []

    for p in ib_rows:
        key = p.get("row_ui_key")
        if not key:
            continue
        any_rec = get_record_by_key(key)
        ib_iso = _opened_fmt_to_iso(p.get("date_opened"))
        if not ib_iso or p.get("date_opened") == "N/A":
            ib_iso = None

        if any_rec and any_rec.get("open_date"):
            open_iso = any_rec["open_date"]
        elif any_rec is None:
            open_iso = _normalize_open_iso(ib_iso) or _default_new_open_iso()
            new_count += 1
        else:
            open_iso = _normalize_open_iso(ib_iso) or _default_new_open_iso()

        p["date_opened"] = _format_open_date_display(open_iso)
        upsert_open(p, open_date=open_iso, ib_synced=True)

    for key in db_keys - ib_keys:
        rec = get_open_record(key)
        if not rec:
            continue
        try:
            snap = json.loads(rec["snapshot_json"])
        except json.JSONDecodeError:
            snap = {}
        close_price = _infer_close_price(snap)
        needs_price = close_price is None
        mark_closed(
            key,
            close_date=today,
            close_price=close_price,
            needs_close_price=needs_price,
        )
        closed_count += 1
        if needs_price:
            newly_closed_needing_price.append(
                {
                    "row_ui_key": key,
                    "symbol": rec.get("symbol") or snap.get("symbol", ""),
                    "position_type": rec.get("position_type") or snap.get("type", ""),
                    "close_date": today,
                    "desc": snap.get("desc", ""),
                }
            )

    return {
        "new": new_count,
        "closed": closed_count,
        "open": len(ib_keys),
        "pending_close_prices": pending_close_count(),
        "newly_closed_needing_price": newly_closed_needing_price,
        "newly_closed_needing_price_count": len(newly_closed_needing_price),
    }


def _infer_close_price(snap: dict) -> float | None:
    """Best-effort close mark from last known snapshot."""
    for field in ("last_price", "avg_cost"):
        try:
            v = float(snap.get(field, 0) or 0)
            if v > 0:
                return round(v, 4)
        except (TypeError, ValueError):
            continue
    if snap.get("type") == "stock":
        try:
            v = float(snap.get("underlying_price") or 0)
            if v > 0:
                return round(v, 4)
        except (TypeError, ValueError):
            pass
    return None


def record_price_snapshots(positions: list[dict]) -> None:
    """Append one price/P&L snapshot per open position (local DB history)."""
    if not positions:
        return
    init_db()
    now = _now_iso()
    with _lock:
        conn = _conn()
        try:
            for p in positions:
                key = p.get("row_ui_key")
                if not key:
                    continue
                sym = str(p.get("symbol") or "")
                try:
                    und = float(p.get("underlying_price") or 0) or None
                except (TypeError, ValueError):
                    und = None
                try:
                    mark = float(p.get("last_price") or 0) or None
                except (TypeError, ValueError):
                    mark = None
                try:
                    pnl = float(p.get("pnl") or 0)
                except (TypeError, ValueError):
                    pnl = 0.0
                entry = _entry_underlying_from_position(p)
                entry_pos = _entry_position_price_from_position(p)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO price_history (
                        row_ui_key, symbol, recorded_at,
                        underlying_price, position_mark, unrealized_pnl,
                        entry_underlying, entry_position_price
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (key, sym, now, und, mark, pnl, entry, entry_pos),
                )
            conn.commit()
        finally:
            conn.close()


def _entry_underlying_from_position(p: dict) -> float | None:
    try:
        v = float(p.get("entry_underlying_price") or 0)
        if v > 0:
            return round(v, 4)
    except (TypeError, ValueError):
        pass
    return None


def _entry_position_price_from_position(p: dict) -> float | None:
    for field in ("entry_position_price", "cost_per_contract", "avg_cost", "buy_price"):
        try:
            v = float(p.get(field) or 0)
            if v > 0:
                return round(v, 4)
        except (TypeError, ValueError):
            continue
    return None


def get_entry_underlying(row_ui_key: str) -> float | None:
    init_db()
    with _lock:
        conn = _conn()
        try:
            row = conn.execute(
                """
                SELECT entry_underlying FROM price_history
                WHERE row_ui_key = ? AND entry_underlying IS NOT NULL
                ORDER BY recorded_at ASC LIMIT 1
                """,
                (row_ui_key,),
            ).fetchone()
            if row and row["entry_underlying"] is not None:
                return float(row["entry_underlying"])
            open_row = conn.execute(
                "SELECT snapshot_json FROM positions WHERE row_ui_key = ?",
                (row_ui_key,),
            ).fetchone()
            if not open_row:
                return None
            try:
                snap = json.loads(open_row["snapshot_json"])
            except (TypeError, json.JSONDecodeError):
                return None
            return _entry_underlying_from_position(snap)
        finally:
            conn.close()


def get_entry_position_price(row_ui_key: str) -> float | None:
    init_db()
    with _lock:
        conn = _conn()
        try:
            row = conn.execute(
                """
                SELECT entry_position_price FROM price_history
                WHERE row_ui_key = ? AND entry_position_price IS NOT NULL
                ORDER BY recorded_at ASC LIMIT 1
                """,
                (row_ui_key,),
            ).fetchone()
            if row and row["entry_position_price"] is not None:
                return float(row["entry_position_price"])
            open_row = conn.execute(
                "SELECT snapshot_json FROM positions WHERE row_ui_key = ?",
                (row_ui_key,),
            ).fetchone()
            if not open_row:
                return None
            try:
                snap = json.loads(open_row["snapshot_json"])
            except (TypeError, json.JSONDecodeError):
                return None
            return _entry_position_price_from_position(snap)
        finally:
            conn.close()


def insert_price_points(row_ui_key: str, symbol: str, points: list[dict]) -> int:
    """Bulk insert chart points: [{recorded_at, underlying_price, unrealized_pnl, entry_underlying}]"""
    if not points:
        return 0
    init_db()
    inserted = 0
    with _lock:
        conn = _conn()
        try:
            for pt in points:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO price_history (
                        row_ui_key, symbol, recorded_at,
                        underlying_price, position_mark, unrealized_pnl,
                        entry_underlying, entry_position_price
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row_ui_key,
                        symbol,
                        pt.get("recorded_at"),
                        pt.get("underlying_price"),
                        pt.get("position_mark"),
                        pt.get("unrealized_pnl"),
                        pt.get("entry_underlying"),
                        pt.get("entry_position_price"),
                    ),
                )
                inserted += cur.rowcount
            conn.commit()
            return inserted
        finally:
            conn.close()


def get_chart_series(row_ui_key: str) -> dict:
    """Underlying and position price-change time series for flyout charts."""
    init_db()
    with _lock:
        conn = _conn()
        try:
            rows = conn.execute(
                """
                SELECT recorded_at, underlying_price, position_mark, unrealized_pnl,
                       entry_underlying, entry_position_price
                FROM price_history
                WHERE row_ui_key = ?
                ORDER BY recorded_at ASC
                """,
                (row_ui_key,),
            ).fetchall()
        finally:
            conn.close()

    underlying: list[list] = []
    price_change: list[list] = []
    entry: float | None = None
    entry_pos: float | None = None
    for r in rows:
        ts = r["recorded_at"]
        try:
            ms = datetime.fromisoformat(str(ts)).timestamp() * 1000.0
        except (TypeError, ValueError):
            continue
        if r["entry_underlying"] is not None and entry is None:
            entry = float(r["entry_underlying"])
        if r["entry_position_price"] is not None and entry_pos is None:
            entry_pos = float(r["entry_position_price"])
        if r["underlying_price"] is not None:
            underlying.append([ms, float(r["underlying_price"])])
        if r["position_mark"] is not None and entry_pos is not None:
            price_change.append([ms, round(float(r["position_mark"]) - entry_pos, 4)])

    if entry is None:
        entry = get_entry_underlying(row_ui_key)
    if entry_pos is None:
        entry_pos = get_entry_position_price(row_ui_key)

    return {
        "entry_underlying": entry,
        "entry_position_price": entry_pos,
        "underlying": underlying,
        "price_change": price_change,
        "pnl": price_change,
    }
