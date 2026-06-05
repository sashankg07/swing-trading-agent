"""Human-readable notes on paid vs free data (no subscription required to read this file)."""

# Quiver Quantitative (often cited for congress-trade dashboards) is a commercial API.
# Pricing and trials change; see https://api.quiverquant.com/ and https://www.quiverquant.com/api-setup/
QUIVER_NOTE = (
    "Quiver Quantitative: congressional trade datasets are typically accessed via a paid API key "
    "(monthly plans; occasional trials). This project can call Quiver when QUIVER_API_KEY is set. "
    "Without a key, use free CSV/URL ingestion instead."
)

# Common Cause is advocacy / research — not a stock-data API for this bot.
COMMON_CAUSE_NOTE = (
    "Common Cause and similar groups publish research and policy commentary; they are not "
    "substitutes for a structured trades feed. Use official disclosures, CSV exports, or a paid API."
)

FREE_PATH_NOTE = (
    "Free path for this repo: host a CSV (or local file) of normalized trades "
    "(ticker, politician, transaction, date). Many analysts export from Capitol Trades–style sites "
    "or compile from House/Senate disclosure PDFs; respect each site's Terms of Service if scraping."
)
