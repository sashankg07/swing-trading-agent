import threading
from datetime import datetime
from flask import request
from config import WEBHOOK_SECRET, TRADINGVIEW_IPS, STRATEGY_LABELS, MAX_DAILY_TRADES
from claude_client import score_signal

# ── Shared state ──────────────────────────────────────────
_state = {
    "signals":      [],
    "daily_trades": 0,
}
_lock = threading.Lock()

# ── Public API ────────────────────────────────────────────

def get_signals() -> list:
    """Return signals sorted by Claude score descending."""
    with _lock:
        return sorted(_state["signals"], key=lambda x: x["score"], reverse=True)

def get_daily_trade_count() -> int:
    with _lock:
        return _state["daily_trades"]

def process_webhook(req) -> tuple[dict, int]:
    """
    Validate and process an incoming TradingView webhook request.
    Returns (response_dict, http_status_code).
    """
    # IP check
    if not _check_ip(req):
        return {"error": "unauthorized IP"}, 403

    data = req.get_json(force=True)

    # Secret check
    if data.get("secret") != WEBHOOK_SECRET:
        return {"error": "invalid secret"}, 403

    # Circuit breaker
    with _lock:
        if _state["daily_trades"] >= MAX_DAILY_TRADES:
            return {"error": "daily trade limit reached"}, 429

    # Score with Claude
    scored = score_signal(data)

    # Build entry
    entry = {
        "symbol":         data.get("symbol", "???").upper(),
        "action":         data.get("action", "BUY").upper(),
        "price":          data.get("price", "N/A"),
        "strategy":       data.get("strategy", "unknown"),
        "strategy_label": STRATEGY_LABELS.get(data.get("strategy"), data.get("strategy", "Unknown")),
        "timeframe":      data.get("timeframe", "N/A"),
        "score":          scored.get("score", 0),
        "analysis":       scored.get("analysis", ""),
        "risk":           scored.get("risk", "Unknown"),
        "timestamp":      datetime.now().strftime("%b %d %H:%M"),
    }

    with _lock:
        _state["signals"].insert(0, entry)
        if len(_state["signals"]) > 50:
            _state["signals"].pop()

    return {"status": "received", "score": scored.get("score")}, 200

def add_test_signal() -> dict:
    """Inject a fake AAPL signal for testing the pipeline."""
    fake = {
        "secret":    WEBHOOK_SECRET,
        "strategy":  "momentum_breakout",
        "symbol":    "AAPL",
        "action":    "BUY",
        "price":     185.42,
        "quantity":  10,
        "timeframe": "1D",
    }
    scored = score_signal(fake)
    entry  = {
        "symbol":         "AAPL",
        "action":         "BUY",
        "price":          185.42,
        "strategy":       "momentum_breakout",
        "strategy_label": "Momentum Breakout",
        "timeframe":      "1D",
        "score":          scored.get("score", 7),
        "analysis":       scored.get("analysis", "Test signal."),
        "risk":           scored.get("risk", "Low"),
        "timestamp":      datetime.now().strftime("%b %d %H:%M"),
    }
    with _lock:
        _state["signals"].insert(0, entry)
    return {"status": "test signal added", "score": entry["score"]}

# ── Internal ──────────────────────────────────────────────

def _check_ip(req) -> bool:
    ip = req.headers.get("X-Forwarded-For", req.remote_addr)
    return ip.split(",")[0].strip() in TRADINGVIEW_IPS
