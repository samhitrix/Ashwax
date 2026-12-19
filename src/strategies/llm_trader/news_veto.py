"""LLM news check for vol-fade SHORT picks: don't fade a move that real news explains.

The research filter already drops gap+heavy-volume event days. This adds the one judgement the
LLM is good at: reading today's headline for a pick and deciding whether it is MATERIAL
company news (results, order win, approval, M&A) -- a move to leave alone -- or noise.

Only picks that have a news item in `shared["news_recent"]` reach the LLM; the rest pass with
reason "no_news" and no call. Failures (no client, timeout, bad JSON) fail OPEN -- the base
system was validated without this check -- and are logged as such so veto value can be
measured honestly (the design notes: PASS-candidate would-be outcomes).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from typing import Any

from src.llm.response_parse import extract_json_object
from src.news.context import build_news_context

_log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are a senior NSE intraday trader. A system wants to SHORT a stock for the rest of the "
    "session because it is unusually volatile and extended. Fading is right when the move is "
    "noise; it is wrong when MATERIAL company news explains it (results, guidance, order win, "
    "regulatory approval, M&A, block deal). Decide from the headline only. Reply with JSON only: "
    '{"material_news": true|false, "reason": "<one short sentence>"}'
)


@dataclass
class VetoDecision:
    symbol: str
    veto: bool
    reason: str
    news: str | None
    llm_called: bool
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_reply(text: str) -> tuple[bool, str]:
    """Parse the LLM reply into (material_news, reason); raises ValueError on bad shape."""
    obj = json.loads(extract_json_object(text))
    flag = obj.get("material_news")
    if not isinstance(flag, bool):
        raise ValueError("material_news must be a boolean")
    return flag, str(obj.get("reason", ""))[:200]


async def check(
    symbol: str, chg_pct: float, shared: dict[str, Any], client: Any | None
) -> VetoDecision:
    """Decide whether to veto one SHORT pick on news grounds (fail-open)."""
    news = build_news_context(symbol, shared)
    if not news:
        return VetoDecision(symbol, False, "no_news", None, False)
    if client is None:
        return VetoDecision(symbol, False, "fail_open", news, False, "no_llm_client")
    prompt = f"Stock: {symbol}\nMove today so far: {chg_pct:+.2f}%\nNews: {news}"
    try:
        reply = await client.complete(prompt, system=SYSTEM_PROMPT, temperature=0.0, max_tokens=200)
        material, reason = parse_reply(reply)
    except Exception as exc:  # noqa: BLE001 -- fail open, recorded
        _log.warning("vol_fade_news_veto_error symbol=%s err=%s", symbol, str(exc)[:120])
        return VetoDecision(symbol, False, "fail_open", news, True, str(exc)[:120])
    return VetoDecision(symbol, material, reason, news, True)
