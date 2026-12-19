"""Once-a-day runner for the vol-fade SHORT book (paper). Called by the orchestrator loop.

Flow (mirrors the research book, the design notes):
  1. For every universe symbol, fetch recent 5m bars (DB) and build the 11:25-bar row with
     `vol_fade.live_row` (same feature code as research). Symbols whose decision bar is not in
     yet are skipped; too few ready rows -> caller retries until its deadline.
  2. `vol_fade.select_shorts` -> lowest-score `top_k` eligible names.
  3. LLM news check per pick (`news_veto.check`, fail-open).
  4. Non-vetoed picks go SEQUENTIALLY to `execute_fn` (the orchestrator's
     _execute_intraday_signal -> CRM G0-G10). Sequential so the per-strategy daily cap counts.
  5. One JSONL journal line per day: universe size, every pick (score, price, bid-ask spread,
     veto, execution result) -- so would-be outcomes of vetoed/refused picks can be settled later.

Protective stop = entry * (1 + stop_atr_mult * daily_atr%), capped at max_stop_pct; target is
deliberately far (the tested system holds to the 15:10 square-off).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import news_veto
from .vol_fade import live_row, select_shorts

_log = logging.getLogger(__name__)

STRATEGY = "llm_trader_vol_fade"
SPREAD_TIMEOUT_S = 3.0
JOURNAL = Path(__file__).resolve().parents[3] / "data" / "research" / "llm_trader_vol_fade.jsonl"


def protective_levels(ltp: float, daily_atr_pct: float, cfg: dict[str, Any]) -> tuple[float, float]:
    """(stop, target) for a SHORT at `ltp`. Stop above, target far below."""
    atr = (
        daily_atr_pct
        if np.isfinite(daily_atr_pct) and daily_atr_pct > 0
        else cfg["fallback_atr_pct"]
    )
    stop_pct = min(float(cfg["stop_atr_mult"]) * atr, float(cfg["max_stop_pct"]))
    return ltp * (1 + stop_pct / 100.0), ltp * (1 - float(cfg["far_target_pct"]) / 100.0)


async def build_rows(
    universe: list[str],
    ohlcv_repo: Any,
    now: datetime,
    decision_minute: int,
    history_bars: int,
    concurrency: int = 6,
) -> pd.DataFrame:
    """Decision-time rows for the universe (symbols missing today's decision bar are skipped).

    The feature maths is CPU-heavy (~0.15 s/symbol): it runs in a worker thread so the
    orchestrator's event loop -- order monitor, stop checks -- is never blocked. DB fetches
    run with bounded concurrency so the pool is not starved."""
    nifty = await ohlcv_repo.fetch_dataframe("NIFTY 50", "5m", history_bars)
    nifty = nifty.reset_index() if not nifty.empty else None
    sem = asyncio.Semaphore(concurrency)

    async def one(sym: str) -> dict[str, Any] | None:
        try:
            async with sem:
                bars = await ohlcv_repo.fetch_dataframe(sym, "5m", history_bars)
            if bars.empty:
                return None
            r = await asyncio.to_thread(
                live_row, bars.reset_index(), nifty, now.date(), decision_minute
            )
        except Exception as exc:  # noqa: BLE001 -- one bad symbol must not kill the book
            _log.warning("vol_fade_row_err symbol=%s err=%s", sym, str(exc)[:120])
            return None
        if r is not None:
            r["sym"] = sym
        return r

    rows = [r for r in await asyncio.gather(*(one(s) for s in universe)) if r is not None]
    return pd.DataFrame(rows)


async def build_rows_subprocess(
    universe: list[str],
    day: str,
    decision_minute: int,
    history_bars: int,
    timeout_s: float,
    workdir: Path,
) -> pd.DataFrame:
    """Build the rows in a child process (vol_fade_build) so the event loop never stalls.

    Raises on timeout or a non-zero exit; the caller logs and retries until its deadline."""
    import sys

    workdir.mkdir(parents=True, exist_ok=True)
    uni = workdir / f"vol_fade_universe_{day}.json"
    out = workdir / f"vol_fade_rows_{day}.parquet"
    uni.write_text(json.dumps(universe), encoding="utf-8")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "src.strategies.llm_trader.vol_fade_build",
        "--universe",
        str(uni),
        "--day",
        day,
        "--minute",
        str(decision_minute),
        "--history",
        str(history_bars),
        "--out",
        str(out),
        cwd=str(Path(__file__).resolve().parents[3]),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"vol_fade_build exit {proc.returncode}: {stderr.decode()[-300:]}")
    _log.info("vol_fade_build_done %s", stdout.decode().strip()[-200:])
    return pd.read_parquet(out)


async def _spread(shared: dict[str, Any], sym: str) -> dict[str, float | None]:
    """Best bid/ask and spread % of mid, for judging real trading cost. None when unknown;
    never blocks the trade."""
    none: dict[str, float | None] = {"bid": None, "ask": None, "spread_pct": None}
    broker = shared.get("broker")
    if broker is None:
        return none
    try:
        # Exchange prefix required: Kite's quote() rejects a bare symbol.
        d = await asyncio.wait_for(broker.get_depth(f"NSE:{sym}"), timeout=SPREAD_TIMEOUT_S)
        bid = float(d.bids[0].price) if d.bids else 0.0
        ask = float(d.asks[0].price) if d.asks else 0.0
    except Exception as exc:  # noqa: BLE001 -- a logging-only figure
        _log.warning("vol_fade_spread_err symbol=%s err=%s", sym, str(exc)[:120])
        return none
    if bid <= 0 or ask <= 0:
        return none
    return {"bid": bid, "ask": ask, "spread_pct": round((ask - bid) / ((ask + bid) / 2) * 100, 4)}


async def run_once(
    shared: dict[str, Any],
    now: datetime,
    model: dict[str, Any],
    cfg: dict[str, Any],
    rows: pd.DataFrame,
    execute_fn: Callable[..., Awaitable[Any]],
    signal_factory: Callable[[float, float, float], Any],
    llm_client: Any | None,
    journal: Path = JOURNAL,
) -> list[dict[str, Any]]:
    """Pick, veto, execute and journal one day's book. Returns the per-pick records."""
    picks = select_shorts(rows, model) if not rows.empty else rows
    records: list[dict[str, Any]] = []
    for _, p in picks.iterrows():
        sym, ltp = str(p["sym"]), float(p["close"])
        rec: dict[str, Any] = {
            "symbol": sym,
            "score": round(float(p["score"]), 5),
            "ref_ltp": ltp,
            "chg_pct": round(float(p["chg_pct"]), 3),
            "daily_atr_pct": round(float(p["daily_atr_pct"]), 3),
            **await _spread(shared, sym),
        }
        decision = await news_veto.check(sym, float(p["chg_pct"]), shared, llm_client)
        rec["veto"] = decision.to_dict()
        if decision.veto:
            rec["result"] = "vetoed_news"
        else:
            stop, target = protective_levels(ltp, float(p["daily_atr_pct"]), cfg)
            rec["stop"], rec["target"] = round(stop, 2), round(target, 2)
            try:
                res = await execute_fn(
                    shared, STRATEGY, sym, signal_factory(ltp, stop, target), now, ref_ltp=ltp
                )
            except Exception as exc:  # noqa: BLE001 -- recorded, next pick still tried
                res = None
                rec["error"] = str(exc)[:160]
            if res:
                rec["result"] = "placed"
                rec["tid"], rec["fill"] = str(res[0]), float(res[1])
            else:
                why = shared.get("_intraday_refusals", {}).pop(sym, ("unknown", ""))
                rec["result"] = "refused"
                rec["refusal"] = list(why) if isinstance(why, tuple) else why
        _log.info("vol_fade_pick symbol=%s score=%s result=%s", sym, rec["score"], rec["result"])
        records.append(rec)
    line = {
        "day": now.date().isoformat(),
        "ts": now.isoformat(),
        "universe_rows": int(len(rows)),
        # % of universe up at the decision bar: logged so the Y5 "skip broad-rally days" idea
        # can be judged on forward data (the design notes). Not a gate.
        "breadth_up_pct": (
            round(float((rows["chg_pct"] > 0).mean() * 100), 1) if not rows.empty else None
        ),
        "eligible_model": model.get("created"),
        "picks": records,
    }
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, default=str) + "\n")
    return records


def already_ran(day: str, journal: Path = JOURNAL) -> bool:
    """True if today's book is already journalled (restart-safe: never run twice a day)."""
    if not journal.exists():
        return False
    with journal.open(encoding="utf-8") as fh:
        return any(json.loads(ln).get("day") == day for ln in fh if ln.strip())
