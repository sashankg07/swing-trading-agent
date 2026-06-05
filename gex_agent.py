"""
Gamma exposure (GEX) by strike from Yahoo option chains.

Dealer convention (common in GEX dashboards):
  call_gex = +gamma * OI * 100 * spot^2 * 0.01
  put_gex  = -gamma * OI * 100 * spot^2 * 0.01
Net GEX at each strike is summed across selected near-term expiries.
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timezone
from typing import Any

from config import GEX_CACHE_SECS, GEX_MAX_DTE, GEX_MAX_EXPIRIES, OPTIONS_REQUEST_PAUSE_SEC
from options_agent import (
    _dte_days,
    _fetch_chain_for_date,
    _first_chain_meta,
    _fmt_exp_label,
    _iv,
    _yahoo_spot,
    normalize_symbol,
)

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _bs_gamma(spot: float, strike: float, t_years: float, iv: float) -> float:
    if spot <= 0 or strike <= 0 or t_years <= 0 or iv <= 0:
        return 0.0
    try:
        d1 = (math.log(spot / strike) + 0.5 * iv * iv * t_years) / (iv * math.sqrt(t_years))
        return _norm_pdf(d1) / (spot * iv * math.sqrt(t_years))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _oi(contract: dict) -> int:
    try:
        return max(0, int(contract.get("openInterest") or 0))
    except (TypeError, ValueError):
        return 0


def _gamma(contract: dict, spot: float, t_years: float) -> float:
    raw = contract.get("gamma")
    if raw is not None:
        try:
            g = float(raw)
            if g > 0:
                return g
        except (TypeError, ValueError):
            pass
    iv = _iv(contract)
    if iv is None:
        return 0.0
    try:
        strike = float(contract["strike"])
    except (KeyError, TypeError, ValueError):
        return 0.0
    return _bs_gamma(spot, strike, t_years, iv)


def _contract_gex(gamma: float, oi: int, spot: float, sign: float) -> float:
    if oi <= 0 or gamma <= 0 or spot <= 0:
        return 0.0
    return sign * gamma * float(oi) * 100.0 * spot * spot * 0.01


def _strike_bucket() -> dict[float, dict[str, float]]:
    return {
        "call_gex": 0.0,
        "put_gex": 0.0,
        "net_gex": 0.0,
        "call_oi": 0.0,
        "put_oi": 0.0,
    }


def _add_contracts(
    by_strike: dict[float, dict[str, float]],
    contracts: list[dict],
    spot: float,
    t_years: float,
    *,
    is_call: bool,
) -> None:
    sign = 1.0 if is_call else -1.0
    for c in contracts:
        try:
            strike = float(c["strike"])
        except (KeyError, TypeError, ValueError):
            continue
        oi = _oi(c)
        if oi <= 0:
            continue
        g = _gamma(c, spot, t_years)
        if g <= 0:
            continue
        gex = _contract_gex(g, oi, spot, sign)
        row = by_strike.setdefault(strike, _strike_bucket())
        if is_call:
            row["call_gex"] += gex
            row["call_oi"] += float(oi)
        else:
            row["put_gex"] += gex
            row["put_oi"] += float(oi)
        row["net_gex"] = row["call_gex"] + row["put_gex"]


def _levels(strikes: list[dict[str, Any]], spot: float) -> dict[str, Any]:
    if not strikes:
        return {
            "net_gex": 0.0,
            "gamma_flip": None,
            "call_wall": None,
            "put_wall": None,
            "net_gex_label": "unknown",
        }
    net_total = sum(float(s["net_gex"]) for s in strikes)
    call_wall_row = max(strikes, key=lambda x: float(x["net_gex"]))
    put_wall_row = min(strikes, key=lambda x: float(x["net_gex"]))

    flip = None
    cum = 0.0
    prev_cum = 0.0
    prev_strike = None
    for row in strikes:
        k = float(row["strike"])
        cum += float(row["net_gex"])
        if prev_strike is not None and prev_cum < 0 <= cum:
            denom = cum - prev_cum
            if abs(denom) > 1e-12:
                w = (0.0 - prev_cum) / denom
                flip = prev_strike + w * (k - prev_strike)
            else:
                flip = k
            break
        prev_cum = cum
        prev_strike = k

    if flip is None:
        closest = min(strikes, key=lambda x: abs(float(x["strike"]) - spot))
        flip = float(closest["strike"])

    return {
        "net_gex": net_total,
        "gamma_flip": round(flip, 2) if flip is not None else None,
        "call_wall": float(call_wall_row["strike"]),
        "put_wall": float(put_wall_row["strike"]),
        "net_gex_label": "positive" if net_total >= 0 else "negative",
    }


def get_gex_bundle(symbol: str, use_cache: bool = True) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    if not sym:
        return {"error": "Invalid symbol", "symbol": symbol}

    now = time.time()
    with _lock:
        hit = _cache.get(sym)
        if use_cache and hit and (now - hit[0]) < GEX_CACHE_SECS:
            return dict(hit[1])

    last_err: str | None = None
    for attempt in range(3):
        payload = _build_gex_bundle(sym)
        if not payload.get("error") or payload.get("strikes"):
            with _lock:
                _cache[sym] = (time.time(), payload)
            return payload
        last_err = str(payload.get("error") or "")
        if "429" not in last_err and "Too Many" not in last_err:
            return payload
        time.sleep(1.2 * (attempt + 1))

    return {
        "error": last_err or "Could not load options chain",
        "symbol": sym,
        "hint": "Yahoo Finance may be rate-limiting. Wait a minute and expand 1D again.",
    }


def _build_gex_bundle(sym: str) -> dict[str, Any]:
    expiries, spot0, err = _first_chain_meta(sym)
    if err:
        return {"error": err, "symbol": sym}
    if spot0 is None or spot0 <= 0:
        spot0, se = _yahoo_spot(sym)
        if spot0 is None:
            return {"error": se or "Could not resolve spot", "symbol": sym}

    near = [e for e in expiries if 0 < _dte_days(e) <= GEX_MAX_DTE][:GEX_MAX_EXPIRIES]
    if not near:
        return {"error": "No near-term option expiries", "symbol": sym}

    by_strike: dict[float, dict[str, float]] = {}
    exp_labels: list[str] = []
    errors: list[str] = []

    for i, exp in enumerate(near):
        if i > 0:
            time.sleep(OPTIONS_REQUEST_PAUSE_SEC)
        calls, puts, spot_q, emsg = _fetch_chain_for_date(sym, exp)
        spot = spot_q if spot_q and spot_q > 0 else spot0
        if emsg:
            errors.append(f"{_fmt_exp_label(exp)}: {emsg}")
            continue
        dte = _dte_days(exp)
        t_years = max(dte, 0.25) / 365.0
        _add_contracts(by_strike, calls, spot, t_years, is_call=True)
        _add_contracts(by_strike, puts, spot, t_years, is_call=False)
        exp_labels.append(_fmt_exp_label(exp))

    if not by_strike:
        return {
            "error": errors[0] if errors else "No chain data",
            "symbol": sym,
            "partial_errors": errors[:8],
        }

    lo, hi = spot0 * 0.82, spot0 * 1.18
    strike_rows: list[dict[str, Any]] = []
    for k in sorted(by_strike.keys()):
        if k < lo or k > hi:
            continue
        row = by_strike[k]
        strike_rows.append(
            {
                "strike": round(k, 2),
                "call_gex": round(row["call_gex"], 0),
                "put_gex": round(row["put_gex"], 0),
                "net_gex": round(row["net_gex"], 0),
                "call_oi": int(row["call_oi"]),
                "put_oi": int(row["put_oi"]),
            }
        )

    if len(strike_rows) > 80:
        strike_rows.sort(key=lambda x: abs(float(x["net_gex"])), reverse=True)
        strike_rows = strike_rows[:80]
        strike_rows.sort(key=lambda x: float(x["strike"]))

    lv = _levels(strike_rows, spot0)
    payload: dict[str, Any] = {
        "symbol": sym,
        "spot": round(spot0, 4),
        "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "expiries_used": exp_labels,
        "strikes": strike_rows,
        "net_gex": round(float(lv["net_gex"]), 0),
        "net_gex_label": lv["net_gex_label"],
        "gamma_flip": lv["gamma_flip"],
        "call_wall": lv["call_wall"],
        "put_wall": lv["put_wall"],
        "partial_errors": errors[:8],
        "method": (
            "Net dealer-style GEX per strike: "
            "+gamma×OI on calls, −gamma×OI on puts, ×100×spot²×0.01; "
            f"summed over {len(exp_labels)} nearest expiries (≤{GEX_MAX_DTE} DTE)."
        ),
    }
    if errors:
        payload["note"] = "Some expiries skipped."
    return payload
