import os

# ── IBKR ──────────────────────────────────────────────────
IB_HOST  = os.environ.get("IB_HOST", "127.0.0.1")
# IB Gateway live default socket is often 4001; paper 4002. TWS uses 7496/7497.
IB_PORT  = int(os.environ.get("IB_PORT", 4001))

# ── Security ──────────────────────────────────────────────
WEBHOOK_SECRET  = os.environ.get("WEBHOOK_SECRET", "change-me-now")
TRADINGVIEW_IPS = {
    "52.89.214.238",
    "34.212.75.30",
    "54.218.53.128",
    "52.32.178.7",
    "127.0.0.1",  # local testing
}

# ── Anthropic ─────────────────────────────────────────────
ANTHROPIC_MODEL = "claude-sonnet-4-20250514"
ANTHROPIC_MAX_TOKENS = 400

# ── Risk limits ───────────────────────────────────────────
MAX_DAILY_TRADES     = 10
POSITION_LOSS_ORANGE = 0     # pct: below this = orange
POSITION_LOSS_RED    = -10   # pct: below this = red

# ── Refresh intervals ─────────────────────────────────────
POSITION_REFRESH_SECS = 180
DASHBOARD_REFRESH_SECS = 180
# Positions HTML uses JS polling (no meta refresh); reads in-memory cache only.
POSITIONS_PAGE_POLL_SECS = 180
# IB portfolio pull when connected; retry interval when offline.
POSITION_IB_SYNC_SECS = int(os.environ.get("POSITION_IB_SYNC_SECS", 1800))  # 30 min
POSITION_IB_RETRY_SECS = int(os.environ.get("POSITION_IB_RETRY_SECS", 180))

# ── Watchlist monitor (hourly quotes + breakout alerts) ───
WATCHLIST_POLL_SECS = int(os.environ.get("WATCHLIST_POLL_SECS", 3600))

# ── Options agent (Yahoo chains, expected move chart) ─────
OPTIONS_AGENT_SYMBOLS = tuple(
    s.strip().upper()
    for s in os.environ.get(
        "OPTIONS_AGENT_SYMBOLS",
        "QQQ,SPY,SMH,NVDA,TSLA,MSFT,GOOG,AMZN,AAPL",
    ).split(",")
    if s.strip()
)
OPTIONS_CHAIN_CACHE_SECS = int(os.environ.get("OPTIONS_CHAIN_CACHE_SECS", 300))
OPTIONS_REQUEST_PAUSE_SEC = float(os.environ.get("OPTIONS_REQUEST_PAUSE_SEC", 0.12))

# ── Gamma exposure (watchlist 1D chart side panel) ─────────
GEX_CACHE_SECS = int(os.environ.get("GEX_CACHE_SECS", 300))
GEX_MAX_EXPIRIES = int(os.environ.get("GEX_MAX_EXPIRIES", 4))
GEX_MAX_DTE = int(os.environ.get("GEX_MAX_DTE", 45))

# ── Trade log IB sync ─────────────────────────────────────
# Persisted logs: daily_trade_log_YYYY-MM-DD.json, trade_analysis_state.json, closed_trades_log.json (project dir).
TRADE_LOG_SYNC_SECS = int(os.environ.get("TRADE_LOG_SYNC_SECS", 1800))  # 30 minutes
TRADE_LOG_IB_CLIENT_ID = int(os.environ.get("TRADE_LOG_IB_CLIENT_ID", 3))

# ── Strategy labels ───────────────────────────────────────
STRATEGY_LABELS = {
    "momentum_breakout": "Momentum Breakout",
    "mean_reversion":    "Mean Reversion",
    "ema_crossover":     "EMA Trend Follow",
}
