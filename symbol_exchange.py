"""
NASDAQ Trader symbol directory → TradingView exchange prefix.

Avoids Yahoo rate limits for exchange resolution (e.g. NYSE:ANET, AMEX:SOXL).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.request import Request, urlopen

from tv_symbols import tv_chart_symbol

_CACHE_PATH = Path(__file__).resolve().parent / "data" / "symbol_tv_map.json"
_CACHE_TTL_SEC = 7 * 86400
_NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
_OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# ACT Symbol exchange codes in otherlisted.txt
_OTHER_EXCHANGE = {
    "N": "NYSE",
    "A": "AMEX",
    "P": "AMEX",  # NYSE Arca
    "Z": "AMEX",  # BATS
    "V": "AMEX",  # IEX-growth names sometimes listed here in file
}

_prefix_map: dict[str, str] | None = None
_loaded_at: float = 0.0


def _fetch_text(url: str) -> str:
    req = Request(url, headers={"User-Agent": _UA})
    with urlopen(req, timeout=45) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _build_map_from_dirs() -> dict[str, str]:
    out: dict[str, str] = {}
    nasdaq_txt = _fetch_text(_NASDAQ_LISTED_URL)
    for line in nasdaq_txt.splitlines()[1:]:
        if not line.strip() or line.startswith("File Created"):
            break
        sym = line.split("|", 1)[0].strip().upper()
        if sym:
            out[sym] = "NASDAQ"
    other_txt = _fetch_text(_OTHER_LISTED_URL)
    for line in other_txt.splitlines()[1:]:
        if not line.strip() or line.startswith("File Created"):
            break
        parts = line.split("|")
        if len(parts) < 3:
            continue
        sym = parts[0].strip().upper()
        ex_code = parts[2].strip().upper()
        if sym:
            out[sym] = _OTHER_EXCHANGE.get(ex_code, "NYSE")
    return out


def _load_cache_file() -> dict[str, str] | None:
    if not _CACHE_PATH.exists():
        return None
    try:
        raw = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        updated = float(raw.get("updated_at") or 0)
        m = raw.get("map")
        if not isinstance(m, dict):
            return None
        if time.time() - updated > _CACHE_TTL_SEC:
            return None
        return {str(k).upper(): str(v).upper() for k, v in m.items()}
    except Exception:
        return None


def _save_cache_file(m: dict[str, str]) -> None:
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(
            json.dumps({"updated_at": time.time(), "map": m}, ensure_ascii=True),
            encoding="utf-8",
        )
    except Exception:
        pass


def _ensure_map() -> dict[str, str]:
    global _prefix_map, _loaded_at
    if _prefix_map is not None and (time.time() - _loaded_at) < 3600:
        return _prefix_map
    cached = _load_cache_file()
    if cached:
        _prefix_map = cached
        _loaded_at = time.time()
        return _prefix_map
    try:
        built = _build_map_from_dirs()
        _save_cache_file(built)
        _prefix_map = built
        _loaded_at = time.time()
        return _prefix_map
    except Exception:
        if cached:
            _prefix_map = cached
            _loaded_at = time.time()
            return _prefix_map
        _prefix_map = {}
        _loaded_at = time.time()
        return _prefix_map


def tv_prefix_for_symbol(symbol: str) -> str | None:
    sym = (symbol or "").strip().upper()
    if not sym:
        return None
    return _ensure_map().get(sym)


def tv_chart_symbol_for(symbol: str) -> str | None:
    sym = (symbol or "").strip().upper()
    if not sym:
        return None
    pref = tv_prefix_for_symbol(sym)
    if not pref:
        return None
    return tv_chart_symbol(sym, pref)
