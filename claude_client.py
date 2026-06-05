import json
from anthropic import Anthropic
from config import ANTHROPIC_MODEL, ANTHROPIC_MAX_TOKENS

_client = Anthropic()

def score_signal(signal: dict) -> dict:
    """
    Score a TradingView trade signal.
    Returns: { score: int, analysis: str, risk: str }
    """
    prompt = f"""
You are an expert swing trader analyzing a trade signal.
Score this setup and give a brief analysis.

Signal:
{json.dumps(signal, indent=2)}

Scoring guide:
8-10 = Strong setup, multiple confirmations, clear risk/reward
5-7  = Decent setup, some concerns
1-4  = Weak setup, significant red flags

Respond ONLY in JSON with no extra text:
{{
  "score": <integer 1-10>,
  "analysis": "<2-3 sentence analysis covering setup quality, key risks, and what to watch>",
  "risk": "<Low | Medium | High>"
}}
"""
    try:
        r    = _client.messages.create(model=ANTHROPIC_MODEL, max_tokens=ANTHROPIC_MAX_TOKENS,
                   messages=[{"role": "user", "content": prompt}])
        text = r.content[0].text.strip().replace("```json", "").replace("```", "").strip()
        return json.loads(text)
    except Exception as e:
        return {"score": 0, "analysis": f"Claude error: {e}", "risk": "Unknown"}


def analyze_position(symbol: str, pos_type: str, pct: str, pnl: str) -> str:
    """
    Analyze a single IBKR position and give a trading recommendation.
    Returns plain text analysis.
    """
    prompt = f"""
I hold a {pos_type} position in {symbol}.
Current P&L: ${pnl} ({pct}%)

Please give me:
1. A brief assessment of this position
2. Key levels to watch
3. Recommendation: Hold / Scale up / Partial sell / Full exit
4. Risk if I hold overnight

Keep it concise — 4-5 sentences max.
"""
    try:
        r = _client.messages.create(model=ANTHROPIC_MODEL, max_tokens=ANTHROPIC_MAX_TOKENS,
                messages=[{"role": "user", "content": prompt}])
        return r.content[0].text
    except Exception as e:
        return f"Claude error: {e}"
