import json
import threading
import time
from datetime import datetime
from typing import Callable

from anthropic import Anthropic

from config import ANTHROPIC_MAX_TOKENS, ANTHROPIC_MODEL

_client = Anthropic()
_HOURLY_SECONDS = 3600

_state = {
    "last_generated_at": None,
    "recommendations": {},
    "error": None,
}
_lock = threading.Lock()
_positions_provider: Callable[[], list[dict]] | None = None
_loop_started = False


def _to_float(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _send_prompt(system_prompt: str, user_prompt: str) -> str:
    r = _client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=ANTHROPIC_MAX_TOKENS,
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}],
    )
    return r.content[0].text.strip()


def _needs_macro(position: dict) -> bool:
    pct = abs(_to_float(position.get("pct"), 0.0))
    days_left = position.get("days_left")
    days_left_num = _to_int(days_left, 9999) if days_left is not None else 9999
    pos_type = (position.get("type") or "").lower()
    return pct >= 8 or (pos_type in ("option", "spread") and days_left_num <= 10)


def _position_payload(position: dict) -> dict:
    return {
        "symbol": position.get("symbol"),
        "type": position.get("type"),
        "qty": position.get("qty"),
        "pnl": _to_float(position.get("pnl")),
        "daily_pnl": _to_float(position.get("daily_pnl")),
        "pct": _to_float(position.get("pct")),
        "days_left": position.get("days_left"),
        "expiry_date": position.get("expiry_date"),
        "cost_per_contract": _to_float(position.get("cost_per_contract")),
        "last_price": _to_float(position.get("last_price")),
        "underlying_price": position.get("underlying_price"),
        "spread_structure": position.get("spread_structure"),
        "contracts_detail": position.get("contracts_detail"),
        "potential_max_loss_fmt": position.get("potential_max_loss_fmt"),
    }


def _technical_agent(position: dict) -> str:
    payload = _position_payload(position)
    prompt = f"""
Analyze this open position using technical-trading style reasoning only.

Position:
{json.dumps(payload, indent=2)}

Return exactly 4 bullet points:
- Trend and momentum view
- Risk level assessment
- Key levels to monitor
- Immediate tactical adjustment

Keep each bullet concise. Do not include macro commentary here.
"""
    return _send_prompt(
        "You are a technical-analysis specialist agent for swing trading.",
        prompt,
    )


def _macro_agent(position: dict) -> str:
    payload = _position_payload(position)
    prompt = f"""
Assess whether macro conditions should alter the risk posture for this position.

Position:
{json.dumps(payload, indent=2)}

No live data is available. Use prudent scenario-based macro reasoning only.
Return exactly 3 concise bullet points:
- Most relevant macro sensitivity
- Best-case and worst-case macro scenario
- How macro should change current risk controls
"""
    return _send_prompt(
        "You are a macro-risk specialist agent for portfolio decisions.",
        prompt,
    )


def _decision_agent(position: dict, technical_text: str, macro_text: str | None) -> str:
    payload = _position_payload(position)
    prompt = f"""
You are the final portfolio decision agent.
Synthesize specialist inputs into one practical recommendation.

Position:
{json.dumps(payload, indent=2)}

Technical agent notes:
{technical_text}

Macro agent notes:
{macro_text or "Macro not needed for this position at this time."}

Return ONLY valid JSON:
{{
  "stance": "<Hold | Reduce | Add | Exit | Hedge>",
  "confidence": <integer 1-100>,
  "summary": "<1-2 sentence decision summary>",
  "corrections": ["<short actionable correction 1>", "<short actionable correction 2>"],
  "risk_controls": ["<risk control 1>", "<risk control 2>"]
}}
"""
    text = _send_prompt(
        "You combine multiple specialist agents into one recommendation.",
        prompt,
    )
    clean = text.replace("```json", "").replace("```", "").strip()
    parsed = json.loads(clean)
    return json.dumps(parsed)


def _build_entry(position: dict) -> dict:
    technical = _technical_agent(position)
    macro_text = _macro_agent(position) if _needs_macro(position) else None
    final_json = json.loads(_decision_agent(position, technical, macro_text))
    return {
        "position_key": position.get("row_ui_key"),
        "symbol": position.get("symbol"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "technical": technical,
        "macro_used": bool(macro_text),
        "macro": macro_text or "",
        "decision": final_json,
    }


def _analyze_all_positions(positions: list[dict]) -> dict:
    out = {}
    for pos in positions:
        k = pos.get("row_ui_key")
        if not k:
            continue
        try:
            out[k] = _build_entry(pos)
        except Exception as e:
            out[k] = {
                "position_key": k,
                "symbol": pos.get("symbol"),
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "technical": "",
                "macro_used": False,
                "macro": "",
                "decision": {
                    "stance": "Hold",
                    "confidence": 0,
                    "summary": f"Agent error while analyzing this position: {e}",
                    "corrections": [],
                    "risk_controls": [],
                },
            }
    return out


def run_analysis_now() -> dict:
    global _state
    if _positions_provider is None:
        return {"status": "error", "error": "Agent orchestrator is not initialized"}
    positions = _positions_provider() or []
    try:
        recs = _analyze_all_positions(positions)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with _lock:
            _state["recommendations"] = recs
            _state["last_generated_at"] = now
            _state["error"] = None
        return {"status": "ok", "count": len(recs), "last_generated_at": now}
    except Exception as e:
        with _lock:
            _state["error"] = str(e)
        return {"status": "error", "error": str(e)}


def _loop() -> None:
    while True:
        run_analysis_now()
        time.sleep(_HOURLY_SECONDS)


def initialize(positions_provider: Callable[[], list[dict]]) -> None:
    global _positions_provider, _loop_started
    _positions_provider = positions_provider
    if _loop_started:
        return
    _loop_started = True
    t = threading.Thread(target=_loop, daemon=True)
    t.start()


def get_recommendations_snapshot() -> dict:
    with _lock:
        return {
            "last_generated_at": _state["last_generated_at"],
            "error": _state["error"],
            "recommendations": dict(_state["recommendations"]),
        }


def chat_about_position(position_key: str, question: str, positions_now: list[dict]) -> dict:
    position = None
    for p in positions_now:
        if p.get("row_ui_key") == position_key:
            position = p
            break
    if not position:
        return {"error": "position not found"}

    cached = get_recommendations_snapshot().get("recommendations", {}).get(position_key)
    payload = _position_payload(position)
    prompt = f"""
You are a position correction assistant in a multi-agent trading system.
Answer the user question for this specific position using tactical, risk-aware guidance.

Position:
{json.dumps(payload, indent=2)}

Latest hourly recommendation:
{json.dumps(cached or {}, indent=2)}

User question:
{question}

Respond with:
1) short direct answer
2) correction checklist (3 bullet points max)
3) one risk warning

Keep it concise and practical.
"""
    try:
        answer = _send_prompt(
            "You are an execution-focused correction assistant for one position.",
            prompt,
        )
        return {
            "position_key": position_key,
            "symbol": position.get("symbol"),
            "answer": answer,
        }
    except Exception as e:
        return {"error": str(e)}
