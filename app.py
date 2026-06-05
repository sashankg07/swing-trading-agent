from flask import Flask, request, jsonify, render_template, render_template_string
import positions
import position_store
import signals
from claude_client import analyze_position
import agent_orchestrator
import trade_log
import watchlist_agent
import options_agent
import gex_agent
from agents.registry import bootstrap_default_agents, health_snapshot as agents_health
from config import (
    DASHBOARD_REFRESH_SECS,
    IB_HOST,
    IB_PORT,
    OPTIONS_AGENT_SYMBOLS,
    POSITION_IB_SYNC_SECS,
    POSITIONS_PAGE_POLL_SECS,
)

app = Flask(__name__)
app.jinja_env.filters["structure_label"] = positions.normalize_structure_label

# ── Routes: Dashboards ────────────────────────────────────

def _positions_totals(pos):
    total_value = sum(p.get("market_value", 0) for p in pos)
    total_pnl = sum(p.get("pnl", 0) for p in pos)
    daily_pnl = sum(p.get("daily_pnl", 0) for p in pos)
    winners = sum(1 for p in pos if p.get("pnl", 0) > 0)
    return total_value, total_pnl, daily_pnl, winners


def _capital_locked_bucket(pos: dict) -> str | None:
    """Map a position row to one of the dashboard capital-locked categories."""
    struct = (pos.get("spread_structure") or "").strip()
    typ = pos.get("type")
    qty = int(pos.get("qty", 0) or 0)

    if typ == "stock" or struct == "Equity":
        return "stocks"
    if "Credit put spread" in struct:
        return "credit_put_spreads"
    if "Bull call spread" in struct:
        return "debit_call_spreads"
    if "Bear call spread" in struct:
        return "credit_call_spreads"
    if struct == "Single Call":
        return "debit_calls" if qty > 0 else "credit_calls"
    return None


def _capital_locked_by_category(pos: list) -> dict[str, float]:
    keys = (
        "credit_put_spreads",
        "debit_call_spreads",
        "credit_call_spreads",
        "stocks",
        "debit_calls",
        "credit_calls",
    )
    buckets = {k: 0.0 for k in keys}
    for p in pos:
        key = _capital_locked_bucket(p)
        if not key:
            continue
        buckets[key] += float(p.get("capital_tied") or 0)
    return {k: round(v, 0) for k, v in buckets.items()}


def _fmt_capital_locked(buckets: dict[str, float]) -> dict[str, str]:
    return {k: f"{int(v):,}" for k, v in buckets.items()}


def _ib_ui_status(st: dict, sync: dict | None = None) -> dict:
    """Nav banner state: connected, offline with cache, or hard error."""
    sync = sync or positions.get_sync_status()
    connected = bool(sync.get("ib_connected"))
    ib_raw = st.get("ib_raw_error")
    has_cache = bool(st.get("positions")) or bool(sync.get("last_ib_sync_display"))
    if connected and not ib_raw:
        return {"mode": "connected", "has_cache": has_cache}
    if has_cache and ib_raw:
        return {
            "mode": "offline_cached",
            "has_cache": True,
            "ib_raw_error": ib_raw,
        }
    if ib_raw:
        return {"mode": "error", "has_cache": False, "ib_raw_error": ib_raw}
    return {"mode": "offline", "has_cache": has_cache}


@app.route("/", methods=["GET"])
def positions_dashboard():
    s = positions.get_state()
    tab = (request.args.get("tab") or "all").strip().lower()
    if tab not in ("all", "puts", "calls", "stocks"):
        tab = "all"
    pos = _filter_positions_by_tab(s["positions"], tab)
    total_value, total_pnl, daily_pnl, winners = _positions_totals(pos)
    portfolio_total_pnl = sum(p.get("pnl", 0) for p in s["positions"])
    capital_locked = _capital_locked_by_category(pos)
    capital_locked_fmt = _fmt_capital_locked(capital_locked)

    sync = positions.get_sync_status()
    ib_ui = _ib_ui_status(s, sync)
    return render_template(
        "positions.html",
        active="positions",
        title="Positions",
        refresh=0,
        poll_interval_sec=POSITIONS_PAGE_POLL_SECS,
        ib_port=IB_PORT,
        ib_host=IB_HOST,
        ib_sync_interval_min=POSITION_IB_SYNC_SECS // 60,
        positions=pos,
        active_tab=tab,
        error=s["error"],
        ib_raw_error=s.get("ib_raw_error"),
        ib_ui=ib_ui,
        data_source=s.get("data_source", "local"),
        ib_connected=sync.get("ib_connected"),
        ib_connected_port=sync.get("ib_connected_port"),
        last_ib_sync_display=sync.get("last_ib_sync_display"),
        pending_close_count=position_store.pending_close_count(),
        newly_closed_needing_price_count=position_store.pending_close_count(),
        last_updated=s["last_updated"],
        total_value=f"{total_value:,.2f}",
        total_pnl=total_pnl,
        daily_pnl=daily_pnl,
        total_pnl_fmt=f"{float(total_pnl):+,.2f}",
        daily_pnl_fmt=f"{float(daily_pnl):+,.2f}",
        winners=winners,
        portfolio_total_pnl=portfolio_total_pnl,
        capital_locked=capital_locked,
        capital_locked_fmt=capital_locked_fmt,
    )


@app.route("/positions/history", methods=["GET"])
def positions_history():
    period = (request.args.get("period") or "").strip().lower() or None
    start = (request.args.get("start") or "").strip() or None
    end = (request.args.get("end") or "").strip() or None
    if period and period not in ("today", "3d", "week", "month", "year"):
        period = None
    data = position_store.list_closed_history(
        period=period,
        start_date=start,
        end_date=end,
    )
    return render_template(
        "positions_history.html",
        active="history",
        title="Position History",
        refresh=0,
        history=data,
        period=period or "",
        start_date=start or "",
        end_date=end or "",
    )


@app.route("/positions/close-prices", methods=["GET"])
def positions_close_prices():
    pending = position_store.list_pending_close()
    return render_template(
        "positions_close_prices.html",
        active="positions",
        title="Enter Close Prices",
        refresh=0,
        pending=pending,
    )


@app.route("/api/positions/connect", methods=["POST"])
def api_positions_connect():
    """Connect to IB Gateway/TWS and sync positions immediately."""
    result = positions.connect_and_sync()
    body = request.get_json(silent=True) or {}
    tab = (body.get("tab") or request.args.get("tab") or "all").strip().lower()
    if tab not in ("all", "puts", "calls", "stocks"):
        tab = "all"
    payload = _positions_dashboard_payload(tab)
    payload.update(
        {
            "ok": result.get("ok"),
            "message": result.get("message"),
            "last_ib_sync_at": result.get("last_ib_sync_at"),
            "last_ib_sync_display": result.get("last_ib_sync_display"),
            "ib_raw_error": result.get("ib_raw_error"),
            "data_source": result.get("data_source"),
            "ib_connected": result.get("ib_connected"),
            "position_count": result.get("position_count"),
            "sync_meta": result.get("sync_meta"),
        }
    )
    status = 200 if result.get("ok") else 503
    return jsonify(payload), status


def _positions_dashboard_payload(tab: str) -> dict:
    st = positions.get_state()
    pos = st["positions"]
    pos_filtered = _filter_positions_by_tab(pos, tab)
    total_value, total_pnl, daily_pnl, winners = _positions_totals(pos_filtered)
    portfolio_total_pnl = sum(p.get("pnl", 0) for p in pos)
    capital_locked = _capital_locked_by_category(pos_filtered)
    keys = {p.get("row_ui_key") for p in pos_filtered if p.get("row_ui_key")}
    sync = positions.get_sync_status()
    ib_ui = _ib_ui_status(st, sync)
    return {
        "portfolio_total_pnl": portfolio_total_pnl,
        "last_updated": st["last_updated"],
        "error": st["error"],
        "ib_raw_error": st.get("ib_raw_error"),
        "ib_ui": ib_ui,
        "data_source": st.get("data_source"),
        "ib_connected": sync.get("ib_connected"),
        "last_ib_sync_at": sync.get("last_ib_sync_at"),
        "last_ib_sync_display": sync.get("last_ib_sync_display"),
        "ib_port": IB_PORT,
        "ib_connected_port": sync.get("ib_connected_port"),
        "pending_close_count": position_store.pending_close_count(),
        "newly_closed_needing_price_count": position_store.pending_close_count(),
        "sync_meta": st.get("sync_meta") or {},
        "tbody_html": render_template(
            "_positions_tbody.html",
            positions=pos_filtered,
            error=st["error"],
            portfolio_total_pnl=portfolio_total_pnl,
        ),
        "pnl_history": positions.get_pnl_history_for_keys(keys),
        "totals": {
            "total_value": f"{total_value:,.2f}",
            "total_pnl_fmt": f"{float(total_pnl):+,.2f}",
            "daily_pnl_fmt": f"{float(daily_pnl):+,.2f}",
            "total_pnl_raw": float(total_pnl),
            "daily_pnl_raw": float(daily_pnl),
            "winners": winners,
            "count": len(pos_filtered),
            "capital_locked": _fmt_capital_locked(capital_locked),
        },
    }


@app.route("/api/positions/close-prices", methods=["POST"])
def api_positions_close_prices():
    payload = request.get_json(silent=True) or {}
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return jsonify({"error": "entries must be a JSON array"}), 400
    n = position_store.save_close_prices(entries)
    return jsonify({"updated": n, "pending": position_store.pending_close_count()}), 200


@app.route("/api/positions/chart-data")
def api_positions_chart_data():
    key = (request.args.get("key") or "").strip()
    if not key:
        return jsonify({"error": "key required"}), 400
    st = positions.get_state()
    pos = next((p for p in st.get("positions", []) if p.get("row_ui_key") == key), None)
    data = positions.get_chart_data_for_key(key, pos)
    return jsonify(data)


@app.route("/api/positions-dashboard")
def positions_dashboard_api():
    """JSON + HTML fragment for soft refresh without full page reload."""
    tab = (request.args.get("tab") or "all").strip().lower()
    if tab not in ("all", "puts", "calls", "stocks"):
        tab = "all"
    return jsonify(_positions_dashboard_payload(tab))


def _filter_positions_by_tab(pos: list, tab: str) -> list:
    if tab == "all":
        return pos
    want = {"puts": "put", "calls": "call", "stocks": "stock"}.get(tab)
    if not want:
        return pos
    return [p for p in pos if p.get("tab_category") == want or (want == "put" and p.get("tab_category") == "spread" and _spread_has_puts(p)) or (want == "call" and p.get("tab_category") == "spread" and _spread_has_calls(p))]


def _spread_has_puts(p: dict) -> bool:
    legs = p.get("spread_legs") or []
    return any(leg.get("option_right") == "Put" for leg in legs)


def _spread_has_calls(p: dict) -> bool:
    legs = p.get("spread_legs") or []
    return any(leg.get("option_right") == "Call" for leg in legs)

@app.route("/signals", methods=["GET"])
def signals_dashboard():
    return render_template(
        "signals.html",
        active="signals",
        title="Signals",
        refresh=DASHBOARD_REFRESH_SECS,
        signals=signals.get_signals(),
    )


@app.route("/options", methods=["GET"])
def options_dashboard():
    raw = (request.args.get("symbol") or "QQQ").strip().upper()
    allowed = set(OPTIONS_AGENT_SYMBOLS)
    symbol = raw if raw in allowed else "QQQ"
    return render_template(
        "options.html",
        active="options",
        title="Options agent",
        refresh=0,
        option_symbols=list(OPTIONS_AGENT_SYMBOLS),
        initial_symbol=symbol,
    )


@app.route("/api/options/summary", methods=["GET"])
def api_options_summary():
    return jsonify(options_agent.get_multi_spot_summary(list(OPTIONS_AGENT_SYMBOLS)))


@app.route("/api/options/expected-move", methods=["GET"])
def api_options_expected_move():
    sym = (request.args.get("symbol") or "").strip()
    data = options_agent.get_expected_move_bundle(sym, use_cache=True)
    if data.get("error") and not data.get("expiries"):
        return jsonify(data), 503
    return jsonify(data), 200


@app.route("/watchlist", methods=["GET"])
def watchlist_dashboard():
    # NOTE: The watchlist template is generated inline to avoid file/template corruption.
    # Frontend uses the same API endpoints as before.
    tpl = """
{% extends "base.html" %}
{% block content %}
<div class="wl-wrap">
  <h1>Watchlist monitor</h1>
  <p class="sub">Sector watchlist · Click a symbol to open charts (15m / 1h / 4h / 1d)</p>
  <p class="wl-meta">Last agent poll: <strong id="wlLastPoll">—</strong><span id="wlPollErr" class="neg" style="display:none"></span> · UI refresh every {{ ui_poll_sec }}s</p>
  <div class="wl-layout">
    <aside class="wl-card wl-side">
      <div class="wl-title">Sectors</div>
      <div id="wlSectorList" class="wl-sector-list"></div>
      <div class="wl-add-sector">
        <input id="wlSectorInput" type="text" placeholder="Add sector">
        <button id="wlSectorAddBtn" type="button" class="wl-btn secondary" style="padding:8px 10px">Add</button>
      </div>
      <div id="wlSectorMsg" class="wl-msg"></div>
    </aside>
    <section class="wl-card wl-main">
      <div style="font-size:14px;font-weight:700;margin-bottom:8px" id="wlSelectedSectorLabel">Selected sector: —</div>
      <form id="wlAddForm" class="wl-toolbar" autocomplete="off">
        <div>
          <label for="wlSymbol">Ticker(s)</label>
          <input id="wlSymbol" type="text" placeholder="e.g. AAPL, MSFT, TSLA" maxlength="200" spellcheck="false">
        </div>
        <div>
          <label for="wlBreak">Breakout price <span style="font-weight:400;color:#94a3b8">(optional)</span></label>
          <input id="wlBreak" type="number" step="any" placeholder="Resistance level">
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <button id="wlAddBtn" type="submit" class="wl-btn">Add stock to sector</button>
          <button id="wlPollNow" type="button" class="wl-btn secondary">Refresh quotes now</button>
        </div>
        <div style="flex:1 1 100%"><p id="wlFormMsg" class="wl-msg"></p></div>
      </form>
      <div style="display:flex;gap:10px;align-items:center;margin:0 0 8px;flex-wrap:wrap">
        <button type="button" class="wl-btn danger" id="wlBulkDelete" disabled>Delete selected in sector</button>
        <span class="sub" style="margin:0">Select rows with checkboxes for bulk delete.</span>
      </div>
      <div class="wl-table-wrap">
        <table class="wl-table">
          <thead>
            <tr>
              <th style="width:36px">Sel</th>
              <th style="width:88px">Day / hour</th>
              <th>Symbol</th>
              <th>Last</th>
              <th>Prev close</th>
              <th>Day Δ%</th>
              <th>Breakout</th>
              <th>Status</th>
              <th>Updated</th>
              <th style="width:88px"></th>
            </tr>
          </thead>
          <tbody id="wlTbody"></tbody>
        </table>
      </div>
    </section>
  </div>
</div>

<aside id="wlFly" class="wl-fly" aria-label="Watchlist multi-timeframe chart panel">
  <div class="wl-fly-resize" id="wlFlyResize" role="separator" aria-orientation="vertical" title="Drag horizontally: widen toward page center, narrow toward screen edge. Drag narrow to collapse to a slim bar.">
    <span class="wl-fly-resize-grip" aria-hidden="true"></span>
  </div>
  <div class="wl-fly-inner">
    <header class="wl-f-head">
      <div class="wl-f-title" id="wlFlyTitle">—</div>
      <button class="wl-f-close" id="wlFlyClose" aria-label="Close chart panel">×</button>
    </header>
    <div class="wl-f-body">
      <div id="wlFocusLayout" class="wl-focus-layout">
        <div id="wlGrid" class="wl-grid">
          <section class="wl-pane" data-int="15"><div class="wl-pane-h"><span>15 min</span><button type="button" class="wlExp">Expand</button></div><iframe loading="lazy"></iframe></section>
          <section class="wl-pane" data-int="60"><div class="wl-pane-h"><span>1 hour</span><button type="button" class="wlExp">Expand</button></div><iframe loading="lazy"></iframe></section>
          <section class="wl-pane" data-int="240"><div class="wl-pane-h"><span>4 hour</span><button type="button" class="wlExp">Expand</button></div><iframe loading="lazy"></iframe></section>
          <section class="wl-pane wl-pane-1d" data-int="D"><div class="wl-pane-h"><span>1 day</span><button type="button" class="wlExp">Expand</button></div><iframe loading="lazy"></iframe></section>
        </div>
        <aside id="wlGex" class="wl-gex" aria-label="Gamma exposure by strike" hidden>
          <div class="wl-gex-h">Gamma exposure (GEX)</div>
          <div id="wlGexMeta" class="wl-gex-meta">Expand the 1 day chart to load GEX.</div>
          <div class="wl-gex-canvas-wrap"><canvas id="wlGexCanvas" aria-label="GEX by strike chart"></canvas></div>
          <p class="wl-gex-note">Dealer-style estimate from OI × gamma (nearest expiries). Not live flow/OI adjustments.</p>
        </aside>
      </div>
    </div>
  </div>
</aside>

<style>
.wl-wrap{max-width:1280px}
.wl-layout{display:grid;grid-template-columns:260px minmax(0,1fr);gap:12px;align-items:start}
.wl-card{background:#fff;border:1px solid #cbd5e1;border-radius:10px;box-shadow:0 2px 8px rgba(15,23,42,.04)}
.wl-side{padding:10px;position:sticky;top:12px}
.wl-title{font-size:12px;color:#475569;font-weight:700;margin-bottom:8px;text-transform:uppercase;letter-spacing:.04em}
.wl-sector-list{display:flex;flex-direction:column;gap:6px;max-height:420px;overflow:auto}
.wl-sector{display:flex;gap:6px;align-items:center}
.wl-sector button{border-radius:8px;border:1px solid #cbd5e1;padding:8px 10px;font-size:13px;cursor:pointer}
.wl-sector .pick{flex:1;background:#f8fafc;color:#334155;text-align:left}
.wl-sector .pick.active{background:#0d9488;color:#ecfeff;border-color:#0f766e}
.wl-sector .del{background:#fff1f2;color:#b91c1c;border-color:#fecaca;font-size:11px;padding:7px 8px}
.wl-add-sector{display:flex;gap:6px;margin-top:10px}
.wl-add-sector input{flex:1;min-width:0;border:1px solid #cbd5e1;border-radius:8px;padding:8px 10px;font-size:13px}
.wl-msg{font-size:11px;min-height:1.2em;margin-top:6px}
.wl-main{min-width:0;padding:12px}
.wl-meta{font-size:12px;color:#64748b;margin:6px 0 10px}
.wl-toolbar{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end;margin-bottom:12px}
.wl-toolbar label{font-size:11px;color:#64748b;font-weight:600;display:block;margin-bottom:4px}
.wl-toolbar input{border:1px solid #cbd5e1;border-radius:8px;padding:8px 10px;font-size:14px;min-width:140px}
.wl-btn{border-radius:8px;padding:8px 14px;font-size:13px;font-weight:600;cursor:pointer;border:1px solid #0f766e;background:#0d9488;color:#ecfeff}
.wl-btn.secondary{background:#fff;color:#334155;border-color:#cbd5e1}
.wl-btn.danger{background:#fef2f2;color:#b91c1c;border-color:#fca5a5}
.wl-btn:disabled{opacity:.55;cursor:not-allowed}
.wl-table-wrap{border:1px solid #cbd5e1;border-radius:10px;overflow:auto}
.wl-table{width:100%;border-collapse:collapse;font-size:13px;min-width:860px}
.wl-table th,.wl-table td{padding:10px;border-bottom:1px solid #e2e8f0;text-align:left;vertical-align:middle}
.wl-table thead th{background:#eef6f8;color:#475569;font-size:11px;text-transform:uppercase;letter-spacing:.03em;position:sticky;top:0;z-index:1}
.wl-sym{font-weight:700;font-size:15px;color:#0f172a;text-decoration:underline dotted;text-underline-offset:2px;cursor:pointer}
.wl-sym:hover{color:#0f766e}
.wl-num{font-variant-numeric:tabular-nums}
.chk{width:16px;height:16px;cursor:pointer}
.wl-dir{font-family:system-ui,sans-serif;font-size:15px;font-weight:700;letter-spacing:2px;white-space:nowrap}
.wl-dir .up{color:#059669}.wl-dir .down{color:#dc2626}.wl-dir .flat{color:#64748b}
.wl-badge{font-size:10px;padding:2px 8px;border-radius:999px;font-weight:700;display:inline-block}
.wl-badge.ok{background:#dcfce7;color:#166534}
.wl-badge.hot{background:#fef3c7;color:#92400e;border:1px solid #fcd34d}
.wl-badge.err{background:#fee2e2;color:#991b1b}
.wl-fly{position:fixed;top:0;right:0;height:100vh;width:min(60vw,980px);max-width:96vw;min-width:0;background:#f8fafc;border-left:1px solid #cbd5e1;box-shadow:-6px 0 28px rgba(15,23,42,.12);z-index:240;display:flex;flex-direction:row;align-items:stretch;transform:translateX(100%);transition:transform .22s ease,visibility .22s;visibility:hidden}
.wl-fly.open{transform:translateX(0);visibility:visible}
.wl-fly.open:not(.wl-fly--collapsed){min-width:320px}
.wl-fly.open.wl-fly--collapsed{width:56px!important;min-width:56px!important;max-width:56px!important;box-shadow:-2px 0 12px rgba(15,23,42,.1)}
.wl-fly.open.wl-fly--collapsed .wl-fly-inner{display:none}
.wl-fly-inner{flex:1;min-width:0;display:flex;flex-direction:column;min-height:0;position:relative;z-index:1}
.wl-fly-resize{flex-shrink:0;width:16px;cursor:ew-resize;touch-action:none;position:relative;z-index:30;background:linear-gradient(90deg,rgba(15,23,42,.06),rgba(13,148,136,.22));display:flex;align-items:center;justify-content:center;border-left:1px solid #cbd5e1}
.wl-fly-resize:hover{background:linear-gradient(90deg,rgba(15,23,42,.08),rgba(13,148,136,.35))}
.wl-fly-resize-grip{width:4px;height:48px;border-radius:3px;background:#94a3b8;opacity:0.85}
.wl-fly.open.wl-fly--collapsed .wl-fly-resize{width:100%;min-width:56px;border-left:none;background:linear-gradient(180deg,#0d9488,#0f766e)}
.wl-fly.open.wl-fly--collapsed .wl-fly-resize-grip{width:5px;height:72px;background:rgba(255,255,255,.9)}
.wl-fly--dragging{transition:none!important}
.wl-f-head{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 12px;background:#eef6f8;border-bottom:1px solid #cbd5e1;flex-shrink:0}
.wl-f-title{font-size:15px;font-weight:700;color:#0f172a}
.wl-f-close{border:none;background:transparent;font-size:22px;cursor:pointer;color:#64748b;line-height:1}
.wl-f-body{flex:1;display:flex;flex-direction:column;min-height:0;padding:10px 12px;overflow:hidden}
.wl-focus-layout{display:flex;flex:1;min-height:0;gap:8px;align-items:stretch}
.wl-focus-layout.gex-split .wl-grid{flex:1.15;min-width:0;height:100%}
.wl-gex{display:none;flex-direction:column;flex:0 0 min(360px,36%);max-width:420px;min-width:240px;border:1px solid #cbd5e1;border-radius:8px;background:#fff;overflow:hidden}
.wl-focus-layout.gex-split .wl-gex{display:flex}
.wl-gex-h{padding:8px 10px;font-size:12px;font-weight:700;color:#0f172a;background:#eef6f8;border-bottom:1px solid #e2e8f0}
.wl-gex-meta{padding:8px 10px;font-size:11px;color:#475569;line-height:1.45;border-bottom:1px solid #f1f5f9}
.wl-gex-meta .pos{color:#059669;font-weight:600}.wl-gex-meta .neg{color:#dc2626;font-weight:600}
.wl-gex-canvas-wrap{flex:1;min-height:200px;padding:6px 8px 4px;position:relative}
.wl-gex-canvas-wrap canvas{width:100%;height:100%;display:block}
.wl-gex-note{margin:0;padding:6px 10px 8px;font-size:10px;color:#94a3b8;line-height:1.35;border-top:1px solid #f1f5f9}
.wl-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;height:100%;flex:1;min-width:0}
.wl-pane{border:1px solid #cbd5e1;border-radius:8px;overflow:hidden;background:#fff;display:flex;flex-direction:column;min-height:220px}
.wl-pane.focus{grid-column:1/-1;grid-row:1/-1}
.wl-pane-h{display:flex;align-items:center;justify-content:space-between;padding:6px 8px;font-size:11px;color:#475569;background:#f8fafc;border-bottom:1px solid #e2e8f0}
.wl-pane-h button{border:1px solid #cbd5e1;background:#fff;border-radius:6px;padding:3px 7px;font-size:11px;cursor:pointer}
.wl-pane iframe{width:100%;border:0;flex:1;min-height:180px}
.wl-grid.focus-mode .wl-pane{display:none}
.wl-grid.focus-mode .wl-pane.focus{display:flex}
@media (max-width:1040px){.wl-layout{grid-template-columns:1fr}.wl-side{position:static}.wl-fly{width:min(94vw,980px)}}
</style>

<script>
(function(){
  const UI_POLL_MS = {{ ui_poll_sec|int }} * 1000;
  const els = (id) => document.getElementById(id);
  const tbody = els('wlTbody');
  const lastPollEl = els('wlLastPoll');
  const pollErrEl = els('wlPollErr');
  const sectorListEl = els('wlSectorList');
  const sectorInput = els('wlSectorInput');
  const sectorMsg = els('wlSectorMsg');
  const sectorAddBtn = els('wlSectorAddBtn');
  const selectedSectorLabel = els('wlSelectedSectorLabel');
  const form = els('wlAddForm');
  const formMsg = els('wlFormMsg');
  const bulkBtn = els('wlBulkDelete');
  const pollNowBtn = els('wlPollNow');
  const fly = els('wlFly');
  const flyTitle = els('wlFlyTitle');
  const flyClose = els('wlFlyClose');
  const grid = els('wlGrid');
  const focusLayout = els('wlFocusLayout');
  const gexPanel = els('wlGex');
  const gexMeta = els('wlGexMeta');
  const gexCanvas = els('wlGexCanvas');
  let state = {entries:[], sectors:[]};
  let selectedSector = '';
  let activeSymbol = '';
  let gexReqId = 0;
  const esc = (s) => String(s==null?'':s).replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;');
  const fmtPrice = (x) => (x==null||x==='')?'—':(isFinite(+x)?(+x>=1000?Number(x).toFixed(2):(+x>=1?Number(x).toFixed(4):Number(x).toPrecision(4))):'—');
  const fmtPct = (x) => (x==null||x==='')?'—':(isFinite(+x)?('<span class="'+(+x>0?'pos':(+x<0?'neg':'neu'))+'">'+((+x>=0?'+':'')+Number(x).toFixed(2)+'%')+'</span>'):'—');
  const arrow = (d) => d==='up'?'<span class="up">↑</span>':d==='down'?'<span class="down">↓</span>':'<span class="flat">↔</span>';
  function isNasdaqGuess(tv, sym){
    const s = (sym||'').toUpperCase();
    return !tv || tv === 'NASDAQ:' + s;
  }
  function chartSymbolFor(sym){
    const s = (sym||'').toUpperCase();
    const hit = (state.entries||[]).find(e => (e.symbol||'').toUpperCase() === s);
    const tv = hit && hit.tv_chart_symbol;
    return (tv && !isNasdaqGuess(tv, s)) ? tv : ('NASDAQ:' + s);
  }
  function resolveTvSymbol(sym){
    return fetch('/api/watchlist/tv-symbol?symbol=' + encodeURIComponent(sym))
      .then(r => r.json())
      .then(j => j.tv_chart_symbol || chartSymbolFor(sym))
      .catch(() => chartSymbolFor(sym));
  }
  function chartUrl(tvSymbol, interval){
    return 'https://www.tradingview.com/widgetembed/?frameElementId=tv_embed&symbol='+encodeURIComponent(tvSymbol)+
      '&interval='+encodeURIComponent(interval)+'&hidesidetoolbar=1&symboledit=0&saveimage=0&hideideas=1&theme=light&style=1&timezone=exchange';
  }
  function fmtGexM(n){
    if(n==null||!isFinite(+n)) return '—';
    const a = Math.abs(+n);
    if(a>=1e9) return ((+n)/1e9).toFixed(2)+'B';
    if(a>=1e6) return ((+n)/1e6).toFixed(2)+'M';
    if(a>=1e3) return ((+n)/1e3).toFixed(1)+'K';
    return String(Math.round(+n));
  }
  function hideGexPanel(){
    if(focusLayout) focusLayout.classList.remove('gex-split');
    if(gexPanel) gexPanel.hidden = true;
  }
  function showGexPanel(){
    if(focusLayout) focusLayout.classList.add('gex-split');
    if(gexPanel) gexPanel.hidden = false;
  }
  function drawGexChart(bundle){
    if(!gexCanvas) return;
    gexCanvas._lastBundle = bundle;
    const ctx = gexCanvas.getContext('2d');
    const strikes = bundle.strikes || [];
    const dpr = window.devicePixelRatio || 1;
    const wrap = gexCanvas.parentElement;
    const w = Math.max(220, (wrap && wrap.clientWidth) ? wrap.clientWidth - 4 : 300);
    const h = Math.max(240, (wrap && wrap.clientHeight) ? wrap.clientHeight - 4 : 360);
    gexCanvas.width = Math.floor(w * dpr);
    gexCanvas.height = Math.floor(h * dpr);
    gexCanvas.style.width = w + 'px';
    gexCanvas.style.height = h + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    if(!strikes.length){
      ctx.fillStyle = '#64748b';
      ctx.font = '12px system-ui,sans-serif';
      ctx.fillText('No GEX data for this symbol.', 12, 24);
      return;
    }
    const spot = +bundle.spot || 0;
    const padL = 44, padR = 12, padT = 14, padB = 28;
    const chartW = w - padL - padR;
    const chartH = h - padT - padB;
    const n = strikes.length;
    const rowH = Math.max(6, Math.min(14, chartH / n));
    const maxAbs = Math.max.apply(null, strikes.map(s => Math.abs(+s.net_gex || 0)).concat([1]));
    const midX = padL + chartW / 2;
    ctx.strokeStyle = '#e2e8f0';
    ctx.beginPath(); ctx.moveTo(midX, padT); ctx.lineTo(midX, padT + chartH); ctx.stroke();
    strikes.forEach((s, i) => {
      const gex = +s.net_gex || 0;
      const y = padT + i * rowH + rowH * 0.15;
      const barH = rowH * 0.7;
      const half = (chartW / 2) - 4;
      const len = (Math.abs(gex) / maxAbs) * half;
      ctx.fillStyle = gex >= 0 ? 'rgba(5,150,105,0.75)' : 'rgba(220,38,38,0.75)';
      if(gex >= 0) ctx.fillRect(midX + 1, y, len, barH);
      else ctx.fillRect(midX - 1 - len, y, len, barH);
      ctx.fillStyle = '#64748b';
      ctx.font = '10px system-ui,sans-serif';
      ctx.textAlign = 'right';
      ctx.fillText(String(s.strike), padL - 4, y + barH * 0.85);
      if(Math.abs(+s.strike - spot) < rowH * 0.6){
        ctx.fillStyle = '#0f766e';
        ctx.fillRect(padL, y - 1, chartW, 1);
      }
    });
    if(spot > 0){
      ctx.fillStyle = '#0f766e';
      ctx.font = '10px system-ui,sans-serif';
      ctx.textAlign = 'left';
      ctx.fillText('Spot ' + spot.toFixed(2), padL, h - 8);
    }
    const flip = bundle.gamma_flip;
    if(flip != null){
      ctx.fillStyle = '#7c3aed';
      ctx.fillText('Flip ' + (+flip).toFixed(2), padL + 72, h - 8);
    }
  }
  function loadGex(sym){
    if(!sym || !gexMeta) return;
    const req = ++gexReqId;
    gexMeta.textContent = 'Loading GEX for ' + sym + '…';
    showGexPanel();
    fetch('/api/watchlist/gex?symbol=' + encodeURIComponent(sym))
      .then(r => r.json().then(j => ({ok: r.ok, j})))
      .then(x => {
        if(req !== gexReqId) return;
        const b = x.j || {};
        if(!x.ok || b.error){
          const hint = b.hint ? (' ' + b.hint) : '';
          gexMeta.textContent = (b.error || 'Could not load gamma exposure.') + hint;
          drawGexChart({strikes:[]});
          return;
        }
        const regime = b.net_gex_label === 'positive' ? 'pos' : 'neg';
        const ex = (b.expiries_used || []).join(', ') || '—';
        gexMeta.innerHTML =
          '<div><strong>' + esc(b.symbol) + '</strong> · spot ' + esc(b.spot) +
          ' · net GEX <span class="' + regime + '">' + fmtGexM(b.net_gex) + '</span></div>' +
          '<div>Flip <strong>' + esc(b.gamma_flip) + '</strong> · Call wall <strong>' + esc(b.call_wall) +
          '</strong> · Put wall <strong>' + esc(b.put_wall) + '</strong></div>' +
          '<div class="sub" style="margin-top:4px">Expiries: ' + esc(ex) + '</div>';
        drawGexChart(b);
      })
      .catch(() => {
        if(req !== gexReqId) return;
        gexMeta.textContent = 'GEX request failed.';
        drawGexChart({strikes:[]});
      });
  }
  function setFocus(pane){
    grid.querySelectorAll('.wl-pane').forEach(p => { p.classList.remove('focus'); p.querySelector('.wlExp').textContent='Expand'; });
    if(pane){
      grid.classList.add('focus-mode');
      pane.classList.add('focus');
      pane.querySelector('.wlExp').textContent='Collapse';
      if(pane.getAttribute('data-int') === 'D' && activeSymbol){
        loadGex(activeSymbol);
      } else {
        hideGexPanel();
      }
    } else {
      grid.classList.remove('focus-mode');
      hideGexPanel();
    }
  }
  const FLY_W_KEY = 'wlFlyoutWidthPx';
  const FLY_COLLAPSED_KEY = 'wlFlyoutCollapsed';
  const STRIP_W = 56;
  const COLLAPSE_AT = 96;
  const MIN_EXPANDED = 320;
  function applySavedFlyoutWidth(){
    try {
      if(localStorage.getItem(FLY_COLLAPSED_KEY) === '1'){
        fly.classList.add('wl-fly--collapsed');
        fly.style.width = STRIP_W + 'px';
        return;
      }
      fly.classList.remove('wl-fly--collapsed');
      const w = parseInt(localStorage.getItem(FLY_W_KEY), 10);
      if(w >= MIN_EXPANDED && !isNaN(w)){
        fly.style.width = Math.min(window.innerWidth * 0.94, w) + 'px';
      } else {
        fly.style.width = '';
      }
    } catch(e) {}
  }
  function openCharts(sym, tvSym){
    if(!sym) return;
    activeSymbol = sym;
    hideGexPanel();
    flyTitle.textContent = sym + ' · Multi-timeframe';
    const openWith = (tv) => {
      grid.querySelectorAll('.wl-pane').forEach(p => { const interval = p.getAttribute('data-int'); const ifr = p.querySelector('iframe'); if(ifr) ifr.src = chartUrl(tv, interval); });
      setFocus(null);
      fly.classList.remove('wl-fly--collapsed');
      try { localStorage.removeItem(FLY_COLLAPSED_KEY); } catch(e) {}
      applySavedFlyoutWidth();
      fly.classList.add('open');
    };
    let tv = tvSym || chartSymbolFor(sym);
    if(isNasdaqGuess(tv, sym)){
      resolveTvSymbol(sym).then(openWith);
    } else {
      openWith(tv);
    }
  }
  function syncBulkState(){ bulkBtn.disabled = tbody.querySelectorAll('.wl-row-chk:checked').length === 0; }
  function render(data){
    state = data || {entries:[], sectors:[]};
    const sectors = state.sectors || [];
    if(!selectedSector || sectors.indexOf(selectedSector) < 0) selectedSector = sectors[0] || '';
    selectedSectorLabel.textContent = 'Selected sector: ' + (selectedSector || '—');
    sectorListEl.innerHTML = sectors.map(sec => (
      '<div class="wl-sector"><button type="button" class="pick'+(sec===selectedSector?' active':'')+'" data-sec="'+esc(sec)+'">'+esc(sec)+
      '</button><button type="button" class="del" data-del="'+esc(sec)+'">Del</button></div>'
    )).join('') || '<div class="sub">No sectors</div>';
    sectorListEl.querySelectorAll('button.pick').forEach(btn => btn.addEventListener('click', () => { selectedSector = btn.getAttribute('data-sec')||''; render(state); }));
    sectorListEl.querySelectorAll('button.del').forEach(btn => btn.addEventListener('click', () => {
      const sec = btn.getAttribute('data-del')||''; if(!sec || !confirm('Delete sector \"'+sec+'\"?')) return;
      fetch('/api/watchlist/sectors/' + encodeURIComponent(sec), {method:'DELETE'}).then(r => r.json().then(j => ({ok:r.ok, j}))).then(x => {
        if(!x.ok){ sectorMsg.textContent = x.j.error || 'Delete failed'; sectorMsg.className='wl-msg neg'; return; } refresh();
      });
    }));
    lastPollEl.textContent = data.last_poll_at || '—';
    if(data.last_poll_error){ pollErrEl.style.display='inline'; pollErrEl.textContent=' · '+data.last_poll_error; }
    else { pollErrEl.style.display='none'; pollErrEl.textContent=''; }
    const entries = (data.entries||[]).filter(e => (e.sector||'') === selectedSector);
    tbody.innerHTML = entries.length ? entries.map(e => {
      const dir = '<span class="wl-dir">'+arrow(e.day_direction||'sideways')+arrow(e.hour_direction||'sideways')+'</span>';
      const brk = e.breakout_price==null?'—':fmtPrice(e.breakout_price);
      let status = '<span class="wl-badge ok">Watching</span>';
      if(e.last_error) status = '<span class="wl-badge err\" title=\"'+esc(e.last_error)+'\">Quote error</span>';
      else if(e.breakout_price!=null && e.was_above_breakout) status = '<span class="wl-badge hot">At / above breakout</span>';
      const tv = e.tv_chart_symbol || ('NASDAQ:' + e.symbol);
      return '<tr data-id=\"'+esc(e.id)+'\" data-symbol=\"'+esc(e.symbol)+'\" data-chart-symbol=\"'+esc(tv)+'\"><td><input type=\"checkbox\" class=\"chk wl-row-chk\"></td><td>'+dir+
        ' <span class=\"sub\" style=\"font-size:9px\">D/H</span></td><td><span class=\"wl-sym\">'+esc(e.symbol)+'</span></td>'+
        '<td class=\"wl-num\">'+fmtPrice(e.last_price)+'</td><td class=\"wl-num\">'+fmtPrice(e.prev_close)+'</td><td class=\"wl-num\">'+fmtPct(e.day_change_pct)+
        '</td><td class=\"wl-num\">'+brk+'</td><td>'+status+'</td><td class=\"sub\" style=\"font-size:11px\">'+(e.last_poll_at||'—')+
        '</td><td><button type=\"button\" class=\"wl-btn danger wl-del\" data-id=\"'+esc(e.id)+'\" data-symbol=\"'+esc(e.symbol)+'\">Delete</button></td></tr>';
    }).join('') : '<tr><td colspan=\"10\" class=\"empty\" style=\"padding:28px\">No tickers in this sector yet.</td></tr>';
    tbody.querySelectorAll('.wl-row-chk').forEach(ch => ch.addEventListener('change', syncBulkState));
    tbody.querySelectorAll('.wl-del').forEach(btn => btn.addEventListener('click', () => {
      const id = btn.getAttribute('data-id'); const sym = btn.getAttribute('data-symbol')||id; if(!id || !confirm('Remove '+sym+' from watchlist?')) return;
      fetch('/api/watchlist/'+encodeURIComponent(id), {method:'DELETE'}).then(r => r.json().then(j => ({ok:r.ok, j}))).then(x => { if(!x.ok){ alert(x.j.error||'Delete failed'); return; } refresh(); });
    }));
    tbody.querySelectorAll('tr[data-symbol]').forEach(tr => {
      const sym = tr.getAttribute('data-symbol') || '';
      const tv = tr.getAttribute('data-chart-symbol') || '';
      tr.querySelectorAll('.wl-sym').forEach(s => s.addEventListener('click', () => openCharts(sym, tv)));
    });
    syncBulkState();
  }
  function refresh(){ return fetch('/api/watchlist').then(r => r.json()).then(render).catch(() => { formMsg.textContent='Could not load watchlist.'; formMsg.className='wl-msg neg'; }); }
  form.addEventListener('submit', (ev) => {
    ev.preventDefault(); formMsg.textContent=''; formMsg.className='wl-msg';
    const symbol = (els('wlSymbol').value||'').trim(); const rawBr = els('wlBreak').value;
    const payload = {symbol, sector: selectedSector}; if(rawBr!=='') payload.breakout_price = rawBr;
    els('wlAddBtn').disabled = true;
    fetch('/api/watchlist', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)})
      .then(r => r.json().then(j => ({ok:r.ok, j}))).then(x => {
        els('wlAddBtn').disabled = false;
        if(!x.ok){ formMsg.textContent = x.j.error || 'Add failed'; formMsg.className='wl-msg neg'; return; }
        const added = (x.j.added || (x.j.entry ? [x.j.entry] : [])).map(e => e.symbol);
        const skipped = (x.j.skipped || []).map(s => s.symbol + (s.reason ? ' (' + s.reason + ')' : ''));
        const parts = [];
        if(added.length) parts.push('Added ' + added.join(', ') + ' to ' + selectedSector);
        if(skipped.length) parts.push('Skipped: ' + skipped.join('; '));
        formMsg.textContent = parts.join('. ') + (parts.length ? '.' : '');
        formMsg.className = added.length ? 'wl-msg pos' : 'wl-msg';
        els('wlSymbol').value=''; els('wlBreak').value=''; refresh();
      }).catch(() => { els('wlAddBtn').disabled = false; });
  });
  sectorAddBtn.addEventListener('click', () => {
    const name = (sectorInput.value||'').trim(); if(!name) return; sectorAddBtn.disabled = true;
    fetch('/api/watchlist/sectors', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name})})
      .then(r => r.json().then(j => ({ok:r.ok, j}))).then(x => {
        sectorAddBtn.disabled = false;
        if(!x.ok){ sectorMsg.textContent = x.j.error || 'Could not add sector'; sectorMsg.className='wl-msg neg'; return; }
        sectorMsg.textContent = 'Added sector \"'+name+'\".'; sectorMsg.className='wl-msg pos';
        selectedSector = name; sectorInput.value=''; refresh();
      }).catch(() => { sectorAddBtn.disabled = false; });
  });
  bulkBtn.addEventListener('click', () => {
    const ids = []; tbody.querySelectorAll('tr[data-id]').forEach(tr => { const cb = tr.querySelector('.wl-row-chk'); if(cb && cb.checked) ids.push(tr.getAttribute('data-id')); });
    if(!ids.length) return; if(!confirm('Delete '+ids.length+' ticker(s) from the watchlist?')) return;
    bulkBtn.disabled = true;
    fetch('/api/watchlist/delete-bulk', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ids})})
      .then(r => r.json().then(j => ({ok:r.ok, j}))).then(x => { bulkBtn.disabled=false; if(!x.ok){ alert(x.j.error||'Bulk delete failed'); return; } refresh(); })
      .catch(() => { bulkBtn.disabled=false; });
  });
  pollNowBtn.addEventListener('click', () => { pollNowBtn.disabled=true; fetch('/api/watchlist/poll',{method:'POST'}).then(()=>refresh()).finally(()=>{pollNowBtn.disabled=false;}); });
  flyClose.addEventListener('click', () => { fly.classList.remove('open'); activeSymbol=''; hideGexPanel(); setFocus(null); });
  window.addEventListener('resize', () => {
    if(focusLayout && focusLayout.classList.contains('gex-split') && gexCanvas && gexCanvas._lastBundle){
      drawGexChart(gexCanvas._lastBundle);
    }
  });
  grid.querySelectorAll('.wlExp').forEach(btn => btn.addEventListener('click', () => { const p = btn.closest('.wl-pane'); if(!p) return; p.classList.contains('focus') ? setFocus(null) : setFocus(p); }));

  const resize = els('wlFlyResize');
  let drag = false;
  let dragPid = null;
  function widthFromClientX(clientX){ return Math.round(window.innerWidth - clientX); }
  function applyDragWidth(clientX){
    const iw = window.innerWidth;
    let w = widthFromClientX(clientX);
    w = Math.min(Math.floor(iw * 0.94), Math.max(STRIP_W, w));
    if(w <= COLLAPSE_AT){
      fly.classList.add('wl-fly--collapsed');
      fly.style.width = STRIP_W + 'px';
    } else {
      fly.classList.remove('wl-fly--collapsed');
      fly.style.width = w + 'px';
    }
  }
  function onDragMove(e){
    if(!drag) return;
    e.preventDefault();
    applyDragWidth(e.clientX);
  }
  function onDragEnd(e){
    if(!drag) return;
    const capId = e.pointerId != null ? e.pointerId : dragPid;
    drag = false;
    dragPid = null;
    document.body.style.userSelect = '';
    fly.classList.remove('wl-fly--dragging');
    if(resize){
      resize.removeEventListener('pointermove', onDragMove);
      resize.removeEventListener('pointerup', onDragEnd);
      resize.removeEventListener('pointercancel', onDragEnd);
    }
    try {
      if(fly.classList.contains('wl-fly--collapsed')){
        localStorage.setItem(FLY_COLLAPSED_KEY, '1');
      } else {
        localStorage.removeItem(FLY_COLLAPSED_KEY);
        localStorage.setItem(FLY_W_KEY, String(Math.round(fly.getBoundingClientRect().width)));
      }
    } catch(err) {}
    try {
      if(resize && capId != null) resize.releasePointerCapture(capId);
    } catch(err2) {}
  }
  if(resize){
    resize.addEventListener('pointerdown', (e) => {
      if(!fly.classList.contains('open')) return;
      if(e.pointerType === 'mouse' && e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      drag = true;
      dragPid = e.pointerId;
      document.body.style.userSelect = 'none';
      fly.classList.add('wl-fly--dragging');
      try { resize.setPointerCapture(e.pointerId); } catch(err) {}
      resize.addEventListener('pointermove', onDragMove);
      resize.addEventListener('pointerup', onDragEnd);
      resize.addEventListener('pointercancel', onDragEnd);
    });
  }

  render({{ snapshot | tojson }});
  setInterval(refresh, UI_POLL_MS);
})();
</script>
{% endblock %}
"""
    return render_template_string(
        tpl,
        active="watchlist",
        title="Watchlist",
        refresh=0,
        snapshot=watchlist_agent.get_snapshot(),
        ui_poll_sec=45,
    )


@app.route("/api/watchlist", methods=["GET"])
def api_watchlist():
    return jsonify(watchlist_agent.get_snapshot())


@app.route("/api/watchlist/tv-symbol", methods=["GET"])
def api_watchlist_tv_symbol():
    sym = (request.args.get("symbol") or "").strip()
    tv = watchlist_agent.resolve_tv_chart_symbol(sym, refresh=True)
    watchlist_agent.persist_tv_chart_symbol(sym, tv)
    return jsonify({"symbol": sym.upper(), "tv_chart_symbol": tv})


@app.route("/api/watchlist/gex", methods=["GET"])
def api_watchlist_gex():
    sym = (request.args.get("symbol") or "").strip()
    data = gex_agent.get_gex_bundle(sym)
    if data.get("error") and not data.get("strikes"):
        return jsonify(data), 503
    return jsonify(data)


@app.route("/api/watchlist", methods=["POST"])
def api_watchlist_add():
    payload = request.get_json(silent=True) or {}
    raw_symbols = payload.get("symbols")
    if raw_symbols is None:
        raw_symbols = payload.get("symbol") or request.form.get("symbol") or ""
    sector = (payload.get("sector") or request.form.get("sector") or "").strip()
    bp = payload.get("breakout_price")
    if bp is None and request.form.get("breakout_price") is not None:
        bp = request.form.get("breakout_price")

    symbols = watchlist_agent.parse_symbol_list(raw_symbols)
    if not symbols:
        return jsonify({"error": "Enter one or more tickers (comma-separated)"}), 400

    if len(symbols) == 1:
        row, err = watchlist_agent.add_entry(symbols[0], bp, sector=sector)
        if err:
            return jsonify({"error": err}), 400
        return jsonify({"entry": row, "added": [row], "skipped": [], "errors": []}), 200

    result = watchlist_agent.add_entries(symbols, bp, sector=sector)
    if not result["added"] and not result["skipped"]:
        reason = (result["errors"][0]["reason"] if result["errors"] else "Add failed")
        return jsonify({"error": reason, **result}), 400
    return jsonify(result), 200


@app.route("/api/watchlist/sectors", methods=["POST"])
def api_watchlist_sector_add():
    payload = request.get_json(silent=True) or {}
    name = (payload.get("name") or request.form.get("name") or "").strip()
    sectors, err = watchlist_agent.add_sector(name)
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"sectors": sectors}), 200


@app.route("/api/watchlist/sectors/<path:name>", methods=["DELETE"])
def api_watchlist_sector_delete(name):
    ok, err = watchlist_agent.delete_sector(name)
    if not ok:
        return jsonify({"error": err or "Delete failed"}), 400
    return jsonify({"ok": True}), 200


@app.route("/api/watchlist/<entry_id>", methods=["DELETE"])
def api_watchlist_delete_one(entry_id):
    if watchlist_agent.delete_entry(entry_id):
        return jsonify({"ok": True}), 200
    return jsonify({"error": "not found"}), 404


@app.route("/api/watchlist/delete-bulk", methods=["POST"])
def api_watchlist_delete_bulk():
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids")
    if not isinstance(ids, list):
        return jsonify({"error": "ids must be a JSON array of entry ids"}), 400
    n = watchlist_agent.delete_entries([str(x) for x in ids])
    return jsonify({"deleted": n}), 200


@app.route("/api/watchlist/poll", methods=["POST"])
def api_watchlist_poll():
    outcome = watchlist_agent.run_poll_now()
    return jsonify(outcome), 200


@app.route("/api/watchlist/alerts/clear", methods=["POST"])
def api_watchlist_clear_alerts():
    watchlist_agent.clear_alerts()
    return jsonify({"ok": True}), 200


@app.route("/trades", methods=["GET"])
def trades_dashboard():
    data = trade_log.get_day()
    closed = trade_log.get_closed_trades(limit=400)
    closed_sections = trade_log.get_closed_trades_sections(limit_each=400)
    return render_template(
        "trades.html",
        active="trades",
        title="Trades",
        refresh=DASHBOARD_REFRESH_SECS,
        trades=data["entries"],
        trade_date=data["date"],
        trade_count=data["count"],
        realized_total=data["realized_total"],
        closed_trades=closed["entries"],
        closed_count=closed["count"],
        closed_realized_total=closed["realized_total"],
        closed_today=closed_sections["today"],
        closed_week=closed_sections["week"],
        closed_month=closed_sections["month"],
        trade_sync=trade_log.get_sync_status(),
    )

# ── Routes: Actions ───────────────────────────────────────

@app.route("/webhook", methods=["POST"])
def webhook():
    result, status = signals.process_webhook(request)
    return jsonify(result), status

@app.route("/ask", methods=["POST"])
def ask():
    symbol   = request.form.get("symbol")
    pct      = request.form.get("pct")
    pnl      = request.form.get("pnl")
    pos_type = request.form.get("type")
    analysis = analyze_position(symbol, pos_type, pct, pnl)
    return render_template(
        "ask.html",
        active="positions",
        title=f"Claude on {symbol}",
        refresh=3600,
        symbol=symbol,
        analysis=analysis,
    )

@app.route("/refresh", methods=["POST"])
def refresh():
    positions.force_refresh()
    return jsonify({"status": "refreshed", "count": len(positions.get_state()["positions"])})


@app.route("/api/trades/backfill", methods=["POST"])
def trades_backfill():
    """Pull IB executions again, update on-disk daily log + FIFO closed-trade ledger."""
    result = trade_log.sync_from_ib()
    status = 200 if result.get("ok") else 503
    return jsonify(result), status

@app.route("/api/agent/recommendations", methods=["GET"])
def agent_recommendations():
    data = agent_orchestrator.get_recommendations_snapshot()
    return jsonify(data)

@app.route("/api/agent/recommendations/refresh", methods=["POST"])
def refresh_agent_recommendations():
    outcome = agent_orchestrator.run_analysis_now()
    status = 200 if not outcome.get("error") else 500
    return jsonify(outcome), status

@app.route("/api/agent/chat", methods=["POST"])
def agent_chat():
    payload = request.get_json(silent=True) or {}
    position_key = (payload.get("position_key") or "").strip()
    question = (payload.get("question") or "").strip()
    if not position_key or not question:
        return jsonify({"error": "position_key and question are required"}), 400
    positions_now = positions.get_state().get("positions", [])
    response = agent_orchestrator.chat_about_position(position_key, question, positions_now)
    if response.get("error"):
        return jsonify(response), 500
    return jsonify(response), 200

@app.route("/test", methods=["POST"])
def test():
    result = signals.add_test_signal()
    return jsonify(result), 200

@app.route("/health", methods=["GET"])
def health():
    pos_state = positions.get_state()
    td = trade_log.get_day()
    ts = trade_log.get_sync_status()
    return jsonify({
        "status":        "ok",
        "positions":     len(pos_state["positions"]),
        "signals_today": len(signals.get_signals()),
        "ib_error":      pos_state["error"],
        "pos_updated":   pos_state["last_updated"],
        "daily_trades":  signals.get_daily_trade_count(),
        "fills_today":   td["count"],
        "realized_today": td["realized_total"],
        "trade_log_sync_at": ts.get("at"),
        "trade_log_sync_ok": ts.get("ok"),
        "trade_log_sync_error": ts.get("error"),
        "positions_data_source": pos_state.get("data_source"),
        "pending_close_prices": position_store.pending_close_count(),
        "agents": agents_health(),
    })

# ── Startup ───────────────────────────────────────────────

# IB trade log: sync on load, then every TRADE_LOG_SYNC_SECS (default 30 min). Daemon thread.
trade_log.start_background_trade_sync()
# Watchlist: hourly Yahoo quotes, directions, breakout edge alerts. Daemon thread.
watchlist_agent.start_background()


if __name__ == "__main__":
    bootstrap_default_agents()
    print("Initializing position monitor...")
    init = positions.initialize()
    agent_orchestrator.initialize(lambda: positions.get_state().get("positions", []))

    if init["error"]:
        print(f"  IB Gateway not available: {init['error']}")
        print("  Start IB Gateway — positions will load automatically.\n")
    else:
        print(f"  Connected — {len(init['positions'])} positions loaded.\n")

    print("Trading bot running:")
    print("  http://localhost:5000                    ← Position monitor")
    print("  http://localhost:5000/positions/history  ← Closed positions")
    print("  http://localhost:5000/positions/close-prices ← Bulk close prices")
    print("  http://localhost:5000/signals  ← Signal dashboard")
    print("  http://localhost:5000/trades    ← Daily trade log")
    print("  http://localhost:5000/watchlist ← Watchlist monitor")
    print("  http://localhost:5000/options   ← Options expected move")
    print("  http://localhost:5000/webhook  ← TradingView webhook\n")

    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
