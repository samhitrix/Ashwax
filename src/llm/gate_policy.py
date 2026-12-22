"""
Per-strategy LLM (G9) gate policy — read from config/strategies_registry.json.

  llm_gate_required : bool  — when true the strategy may NOT trade (paper or live)
                              without a genuine LLM verdict. Missing key -> True
                              (a new strategy fails closed).
  llm_originated    : bool  — the strategy's ideas come from an LLM (llm_swing_agent,
                              llm_intraday_agent). Always gated; setting
                              llm_gate_required:false on one is a config error.

The result populates CRMContext.llm_gate_required, which crm.py's G9 enforces for
every path (swing, intraday, options) in both paper and live.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_REGISTRY = Path(__file__).parent.parent.parent / "config" / "strategies_registry.json"


class GatePolicyError(ValueError):
    """Contradictory llm_gate_required / llm_originated settings."""


def parse_gate_policy(entries: list[dict[str, Any]]) -> tuple[dict[str, bool], set[str]]:
    """(required-by-strategy, llm-originated strategy names) from registry entries."""
    required: dict[str, bool] = {}
    originated: set[str] = set()
    for e in entries:
        name = e.get("name")
        if not name:
            continue
        if e.get("llm_originated", False):
            if e.get("llm_gate_required", True) is False:
                raise GatePolicyError(
                    f"{name}: llm_originated strategies cannot set llm_gate_required=false"
                )
            originated.add(name)
            required[name] = True
        else:
            required[name] = bool(e.get("llm_gate_required", True))
    return required, originated


def strategies_blocked_without_llm(entries: list[dict[str, Any]]) -> list[str]:
    """Enabled strategies that cannot trade while no LLM provider answers: gate required, or
    LLM-originated (those are always gated). Sorted, for a stable log line and alert."""
    required, originated = parse_gate_policy(entries)
    return sorted(
        str(e["name"])
        for e in entries
        if e.get("name") and e.get("enabled", True) and (required.get(e["name"]) or e["name"] in originated)
    )


def blocked_without_llm_in_registry(path: Path | None = None) -> list[str]:
    """strategies_blocked_without_llm for the shipped (or given) strategies registry."""
    raw = json.loads((path or _REGISTRY).read_text(encoding="utf-8"))
    return strategies_blocked_without_llm(list(raw.get("strategies", [])))


def parse_min_confidence(entries: list[dict[str, Any]]) -> dict[str, float]:
    """Per-strategy G9 confidence floor from registry `llm_min_confidence` (0 < x <= 1).

    A strategy listed here is blocked by G9 below this score even when it is a paper own-book
    strategy (whose verdict is otherwise advisory). Unlisted strategies keep the global floor.
    """
    floors: dict[str, float] = {}
    for e in entries:
        name = e.get("name")
        if not name or "llm_min_confidence" not in e:
            continue
        floor = float(e["llm_min_confidence"])
        if not 0.0 < floor <= 1.0:
            raise GatePolicyError(f"{name}: llm_min_confidence must be in (0, 1], got {floor}")
        floors[name] = floor
    return floors


def load_min_confidence(path: Path | None = None) -> dict[str, float]:
    """parse_min_confidence for the shipped (or given) strategies registry."""
    raw = json.loads((path or _REGISTRY).read_text(encoding="utf-8"))
    return parse_min_confidence(list(raw.get("strategies", [])))


def load_gate_policy(path: Path | None = None) -> tuple[dict[str, bool], set[str]]:
    raw = json.loads((path or _REGISTRY).read_text(encoding="utf-8"))
    return parse_gate_policy(list(raw.get("strategies", [])))
