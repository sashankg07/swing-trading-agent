"""Map listing exchange labels (Yahoo, IB, etc.) to TradingView symbol prefixes."""


def listing_to_tv_prefix(full_name: str = "", code: str = "") -> str:
    """
  Return TradingView exchange prefix: NASDAQ, NYSE, or AMEX.

  AMEX is used for NYSE Arca / BATS-style listings (e.g. SOXL).
  """
    blob = f"{full_name or ''} {code or ''}".upper()
    if any(
        x in blob
        for x in ("ARCA", "AMEX", "BATS", "NYSEAMERICAN", "NYSE AMERICAN")
    ) or (code or "").upper() in ("PCX", "ASE"):
        return "AMEX"
    if "NASDAQ" in blob or "ISLAND" in blob or (code or "").upper() in (
        "NMS",
        "NGM",
        "NCM",
    ):
        return "NASDAQ"
    if "NYSE" in blob or (code or "").upper() == "NYQ":
        return "NYSE"
    return "NASDAQ"


def tv_chart_symbol(symbol: str, prefix: str | None = None) -> str:
    sym = (symbol or "").strip().upper()
    pref = (prefix or "NASDAQ").strip().upper() or "NASDAQ"
    return f"{pref}:{sym}"
