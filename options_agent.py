"""
Options agent: implied expected move by listed expiry (Yahoo option chains),
plus a simple sqrt(time) projection curve out to ~6 months for the chart.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from config import (
    OPTIONS_AGENT_SYMBOLS,
    OPTIONS_CHAIN_CACHE_SECS,
    OPTIONS_REQUEST_PAUSE_SEC,
)

_YAHOO_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_MAX_DTE = 185
_MAX_EXPIRIES_TO_FETCH = 22
_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}  # symbol -> (expires_at, payload)
_summary_cache: dict[str, tuple[float, dict[str, Any]]] = {}

_SYMBOL_OK = re.compile(r"^[A-Z0-9\.\-\^]{1,20}$")


def normalize_symbol(raw: str) -> str | None:
    s = (raw or "").strip().upper()
    if not s or not _SYMBOL_OK.match(s):
        return None
    return s


def _http_json(url: str) -> tuple[Any | None, str | None]:
    req = Request(url, headers={"User-Agent": _YAHOO_UA, "Accept": "application/json"})
    try:
        with urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except HTTPError as e:
        return None, f"HTTP {e.code}"
    except URLError as e:
        return None, str(e.reason or e)
    except Exception as e:
        return None, str(e)


def _yahoo_spot(symbol: str) -> tuple[float | None, str | None]:
    sym = normalize_symbol(symbol)
    if not sym:
        return None, "Invalid symbol"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5d"
    data, err = _http_json(url)
    if err:
        return None, err
    try:
        chart = (data or {}).get("chart") or {}
        results = chart.get("result") or []
        if not results:
            return None, "No chart data"
        meta = results[0].get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price is None:
            q = results[0].get("indicators", {}).get("quote", [{}])[0]
            closes = q.get("close") or []
            for v in reversed(closes):
                if v is not None:
                    price = float(v)
                    break
        return (float(price), None) if price is not None else (None, "No spot")
    except Exception as e:
        return None, str(e)


def _mid_px(c: dict) -> float | None:
    bid = c.get("bid")
    ask = c.get("ask")
    try:
        if bid is not None and ask is not None:
            b, a = float(bid), float(ask)
            if b > 0 and a > 0:
                return (b + a) / 2.0
    except (TypeError, ValueError):
        pass
    lp = c.get("lastPrice")
    try:
        if lp is not None and float(lp) > 0:
            return float(lp)
    except (TypeError, ValueError):
        pass
    return None


def _iv(c: dict) -> float | None:
    iv = c.get("impliedVolatility")
    try:
        if iv is None:
            return None
        v = float(iv)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _dte_days(exp_unix: int) -> float:
    now = time.time()
    return max(0.0, (float(exp_unix) - now) / 86400.0)


def _fmt_exp_label(exp_unix: int) -> str:
    try:
        dt = datetime.fromtimestamp(int(exp_unix), tz=timezone.utc)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return str(exp_unix)


def _parse_option_block(result0: dict, exp_unix: int) -> tuple[list[dict], list[dict], float | None, str | None]:
    """Returns calls, puts, spot from quote, error."""
    q = result0.get("quote") or {}
    spot = None
    try:
        if q.get("regularMarketPrice") is not None:
            spot = float(q["regularMarketPrice"])
    except (TypeError, ValueError):
        spot = None
    opts = result0.get("options") or []
    for block in opts:
        if int(block.get("expirationDate", 0)) == int(exp_unix):
            calls = block.get("calls") or []
            puts = block.get("puts") or []
            return calls, puts, spot, None
    return [], [], spot, "No chain for expiry"


def _atm_row(calls: list[dict], puts: list[dict], spot: float | None) -> tuple[dict | None, dict | None]:
    if not calls or not puts or spot is None or spot <= 0:
        return None, None
    put_by_strike = {float(p["strike"]): p for p in puts if p.get("strike") is not None}
    best_c, best_p, best_dist = None, None, None
    for c in calls:
        try:
            k = float(c["strike"])
        except (KeyError, TypeError, ValueError):
            continue
        p = put_by_strike.get(k)
        if not p:
            continue
        d = abs(k - spot)
        if best_dist is None or d < best_dist:
            best_dist = d
            best_c, best_p = c, p
    return best_c, best_p


def _em_for_expiry(
    spot: float,
    dte: float,
    call: dict,
    put: dict,
) -> dict[str, Any]:
    """One-sigma % from IV and straddle-implied % from mids."""
    iv_c = _iv(call)
    iv_p = _iv(put)
    iv_atm = None
    if iv_c is not None and iv_p is not None:
        iv_atm = (iv_c + iv_p) / 2.0
    elif iv_c is not None:
        iv_atm = iv_c
    elif iv_p is not None:
        iv_atm = iv_p

    t = max(dte, 1.0) / 365.0
    sqrt_t = math.sqrt(t)
    em_iv_1sig_pct = None
    if iv_atm is not None:
        # ~ one standard deviation of log-return until expiry, as % of spot
        em_iv_1sig_pct = iv_atm * sqrt_t * 100.0

    mc = _mid_px(call)
    mp = _mid_px(put)
    em_straddle_pct = None
    if mc is not None and mp is not None and spot > 0:
        em_straddle_pct = (mc + mp) / spot * 100.0

    em_pct = em_straddle_pct if em_straddle_pct is not None else em_iv_1sig_pct

    return {
        "em_pct": em_pct,
        "em_straddle_pct": em_straddle_pct,
        "em_iv_1sig_pct": em_iv_1sig_pct,
        "iv_atm": iv_atm,
        "call_mid": mc,
        "put_mid": mp,
    }


def _linear_fit_sqrt_dte(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Fit y = a + b * sqrt(dte). Returns (a, b) or None."""
    if len(points) < 2:
        return None
    xs = [math.sqrt(max(p[0], 0.25)) for p in points]
    ys = [p[1] for p in points]
    n = len(xs)
    sx = sum(xs)
    sy = sum(ys)
    sxx = sum(x * x for x in xs)
    sxy = sum(xs[i] * ys[i] for i in range(n))
    den = n * sxx - sx * sx
    if abs(den) < 1e-12:
        return None
    b = (n * sxy - sx * sy) / den
    a = (sy - b * sx) / n
    return a, b


def _projection_series(fit: tuple[float, float], max_dte: int = 180) -> list[dict[str, Any]]:
    a, b = fit
    out = []
    for dte in range(7, max_dte + 1, 7):
        y = a + b * math.sqrt(float(dte))
        out.append({"dte": dte, "em_pct_projected": max(0.0, y)})
    return out


def _fetch_chain_for_date(symbol: str, exp_unix: int) -> tuple[list[dict], list[dict], float | None, str | None]:
    sym = normalize_symbol(symbol)
    if not sym:
        return [], [], None, "Invalid symbol"
    q = urlencode({"date": int(exp_unix)})
    url = f"https://query1.finance.yahoo.com/v7/finance/options/{sym}?{q}"
    data, err = _http_json(url)
    if err:
        return [], [], None, err
    try:
        oc = (data or {}).get("optionChain") or {}
        results = oc.get("result") or []
        if not results:
            desc = (oc.get("error") or {}).get("description") or "Empty chain"
            return [], [], None, str(desc)
        return _parse_option_block(results[0], exp_unix)
    except Exception as e:
        return [], [], None, str(e)


def _first_chain_meta(symbol: str) -> tuple[list[int], float | None, str | None]:
    """List expiration unix timestamps (sorted) and spot from first response."""
    sym = normalize_symbol(symbol)
    if not sym:
        return [], None, "Invalid symbol"
    url = f"https://query1.finance.yahoo.com/v7/finance/options/{sym}"
    data, err = _http_json(url)
    if err:
        return [], None, err
    try:
        oc = (data or {}).get("optionChain") or {}
        results = oc.get("result") or []
        if not results:
            return [], None, "No options"
        r0 = results[0]
        expiries = [int(x) for x in (r0.get("expirationDates") or [])]
        expiries.sort()
        q = r0.get("quote") or {}
        spot = None
        if q.get("regularMarketPrice") is not None:
            spot = float(q["regularMarketPrice"])
        return expiries, spot, None
    except Exception as e:
        return [], None, str(e)


def get_expected_move_bundle(symbol: str, use_cache: bool = True) -> dict[str, Any]:
    """
    Per-expiry implied move (straddle % when liquid, else IV·√τ one-sigma %),
    plus a sqrt(DTE) least-squares projection to 6 months for chart overlay.
    """
    sym = normalize_symbol(symbol)
    if not sym:
        return {"error": "Invalid symbol", "symbol": symbol}

    now = time.time()
    with _lock:
        hit = _cache.get(sym)
        if use_cache and hit and (now - hit[0]) < OPTIONS_CHAIN_CACHE_SECS:
            return dict(hit[1])

    expiries, spot0, err = _first_chain_meta(sym)
    if err:
        return {"error": err, "symbol": sym}

    if spot0 is None or spot0 <= 0:
        spot0, se = _yahoo_spot(sym)
        if spot0 is None:
            return {"error": se or "Could not resolve spot", "symbol": sym}

    rows: list[dict[str, Any]] = []
    errors: list[str] = []

    filtered = [e for e in expiries if 0 < _dte_days(e) <= _MAX_DTE][: _MAX_EXPIRIES_TO_FETCH]

    for i, exp in enumerate(filtered):
        if i > 0:
            time.sleep(OPTIONS_REQUEST_PAUSE_SEC)
        calls, puts, spot_q, emsg = _fetch_chain_for_date(sym, exp)
        spot = spot_q if spot_q and spot_q > 0 else spot0
        if emsg:
            errors.append(f"{_fmt_exp_label(exp)}: {emsg}")
            continue
        dte = _dte_days(exp)
        c_atm, p_atm = _atm_row(calls, puts, spot)
        if not c_atm or not p_atm:
            errors.append(f"{_fmt_exp_label(exp)}: No ATM pair")
            continue
        emd = _em_for_expiry(spot, dte, c_atm, p_atm)
        if emd.get("em_pct") is None:
            errors.append(f"{_fmt_exp_label(exp)}: No EM estimate")
            continue
        rows.append(
            {
                "expiration_unix": exp,
                "expiration_label": _fmt_exp_label(exp),
                "dte": round(dte, 2),
                "spot": round(spot, 4),
                "em_pct": round(float(emd["em_pct"]), 3),
                "em_straddle_pct": None
                if emd["em_straddle_pct"] is None
                else round(float(emd["em_straddle_pct"]), 3),
                "em_iv_1sig_pct": None
                if emd["em_iv_1sig_pct"] is None
                else round(float(emd["em_iv_1sig_pct"]), 3),
                "iv_atm": None if emd["iv_atm"] is None else round(float(emd["iv_atm"]), 4),
            }
        )

    fit_pts = [(r["dte"], r["em_pct"]) for r in rows if r.get("em_pct") is not None]
    fit = _linear_fit_sqrt_dte(fit_pts)
    projection = _projection_series(fit, 180) if fit else []

    payload: dict[str, Any] = {
        "symbol": sym,
        "spot": round(spot0, 4) if spot0 else None,
        "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "expiries": rows,
        "projection": projection,
        "projection_model": "Least squares on EM% ~ a + b·√DTE using listed expiries (illustrative only).",
        "partial_errors": errors[:12],
    }
    if not rows and errors:
        payload["error"] = errors[0]
    elif errors:
        payload["note"] = "Some expiries skipped; see partial_errors."

    with _lock:
        _cache[sym] = (time.time(), payload)
    return payload


def get_multi_spot_summary(symbols: list[str] | None = None) -> dict[str, Any]:
    """Lightweight spot + next-Friday rough label for the navigation table."""
    syms = [normalize_symbol(s) for s in (symbols or list(OPTIONS_AGENT_SYMBOLS))]
    syms = [s for s in syms if s]
    key = ",".join(syms)
    now = time.time()
    with _lock:
        hit = _summary_cache.get(key)
        if hit and (now - hit[0]) < min(60, OPTIONS_CHAIN_CACHE_SECS):
            return dict(hit[1])

    out_rows = []
    errs = []
    for i, s in enumerate(syms):
        if i > 0:
            time.sleep(OPTIONS_REQUEST_PAUSE_SEC)
        px, e = _yahoo_spot(s)
        out_rows.append({"symbol": s, "spot": None if px is None else round(px, 4), "error": e})
        if e:
            errs.append(f"{s}: {e}")

    result = {
        "symbols": out_rows,
        "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "error": errs[0] if errs and all(r.get("spot") is None for r in out_rows) else None,
    }
    with _lock:
        _summary_cache[key] = (time.time(), result)
    return result


def default_symbols() -> list[str]:
    return list(OPTIONS_AGENT_SYMBOLS)
