"""Live picker for the frozen Y3 11:30 SHORT ranker ("vol fade").

Mirrors a research script() exactly, so live picks are the research
picks: per-symbol features from `features.compute_features` (same definition as research), the
row at the 11:25 bar close, eligibility filters, cross-sectional percentile ranks WITHIN the
eligible set, score = sum(weight * (rank - 0.5)) with missing ranks neutral, SHORT the lowest
`top_k`. Weights come from vol_fade_model.json (this folder) and are never refitted here.

Pure functions only -- no I/O beyond reading the model file; the orchestrator supplies bars.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from .features import compute_features

MODEL_PATH = Path(__file__).resolve().parent / "vol_fade_model.json"


def load_model(path: Path = MODEL_PATH) -> dict[str, Any]:
    """Load the frozen model; raises if the file or its weights are missing."""
    model = json.loads(path.read_text(encoding="utf-8"))
    if not model.get("weights"):
        raise ValueError(f"{path} has no weights")
    return dict(model)


def live_row(
    bars: pd.DataFrame, nifty: pd.DataFrame | None, day: date, decision_minute: int
) -> dict[str, Any] | None:
    """One symbol's decision-time row, or None if today's decision bar is missing.

    Args:
        bars: The symbol's 5m bars (date, open, high, low, close, volume), >= ~60 sessions so
            the 50-DMA / 20-day volume baselines exist (missing ones stay NaN, never faked).
        nifty: NIFTY 50 5m bars in the same format (for the NIFTY-relative fields).
        day: The trading day.
        decision_minute: Minutes since 09:15 of the decision bar start (130 = 11:25 bar).

    Returns:
        Dict of all feature fields plus close, turnover_cr (traded value up to and including
        the decision bar, in crore) and vol0 (the first bar's time-of-day volume ratio).
    """
    f = compute_features(bars, nifty)
    today = f[f["day"] == pd.Timestamp(day)]
    dec = today[today["minute"] == decision_minute]
    if dec.empty:
        return None
    upto = today[today["minute"] <= decision_minute]
    first = today[today["minute"] == 0]
    row: dict[str, Any] = dec.iloc[0].to_dict()
    row["turnover_cr"] = float((upto["volume"] * upto["close"]).sum() / 1e7)
    row["vol0"] = float(first["vol_tod_ratio"].iloc[0]) if not first.empty else float("nan")
    return row


def eligible_mask(rows: pd.DataFrame, model: dict[str, Any]) -> pd.Series:
    """Research filters: price, known volume baseline, liquidity, not a news/event mover."""
    event = (rows["gap_pct"].abs() >= model["event_gap_pct"]) & (
        rows["vol0"] >= model["event_vol0_ratio"]
    )
    return (
        (rows["close"] >= model["min_price"])
        & rows["vol_tod_ratio"].notna()
        & (rows["turnover_cr"] >= model["min_turnover_cr"])
        & ~event
    )


def score_rows(rows: pd.DataFrame, model: dict[str, Any]) -> pd.Series:
    """Score = sum(w * (pct_rank - 0.5)); ranks are cross-sectional over `rows`."""
    w = pd.Series(model["weights"], dtype=float)
    ranks = rows[list(w.index)].rank(pct=True).fillna(0.5)
    return (ranks - 0.5).mul(w, axis=1).sum(axis=1)


def select_shorts(rows: pd.DataFrame, model: dict[str, Any]) -> pd.DataFrame:
    """The day's SHORT picks: lowest scores among eligible rows, at most top_k.

    Args:
        rows: One row per symbol for ONE day (column `sym` + live_row fields).
        model: The frozen model dict.

    Returns:
        Picked rows (lowest score first) with a `score` column; empty if nothing is eligible.
    """
    elig = rows[eligible_mask(rows, model)].copy()
    if elig.empty:
        return elig.assign(score=pd.Series(dtype=float))
    elig["score"] = score_rows(elig, model)
    return elig.sort_values("score").head(int(model["top_k"]))
