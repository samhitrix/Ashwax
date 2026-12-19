"""Out-of-process builder for the vol-fade decision rows.

The orchestrator must never run ~500 x compute_features on its event loop (measured: up to
2 s loop stalls even when threaded, because of the GIL -- that would delay the order
monitor's stop checks). So the loop launches this module as a SUBPROCESS:

    python -m src.strategies.llm_trader.vol_fade_build --universe U.json --day earlier
        --minute 130 --history 5000 --out rows.parquet

It fetches 5m bars with its own DB pool (env DB_URL), computes rows in a process pool,
and writes one parquet the orchestrator reads back. Same `vol_fade.live_row` as research.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from .vol_fade import live_row

ROOT = Path(__file__).resolve().parents[3]


def _row(args: tuple[Any, ...]) -> dict[str, Any] | None:
    sym, bars, nifty, day, minute = args
    try:
        r = live_row(bars, nifty, day, minute)
    except Exception:  # noqa: BLE001 -- one bad symbol must not kill the book
        return None
    if r is not None:
        r["sym"] = sym
    return r


async def _fetch_all(
    universe: list[str], history: int
) -> tuple[dict[str, Any], pd.DataFrame | None]:
    import asyncpg

    from src.db.repositories.ohlcv import OHLCVRepository

    pool = await asyncpg.create_pool(os.environ["DB_URL"], min_size=1, max_size=6)
    try:
        repo = OHLCVRepository(pool)
        nifty = await repo.fetch_dataframe("NIFTY 50", "5m", history)
        sem = asyncio.Semaphore(6)

        async def one(sym: str) -> tuple[str, pd.DataFrame]:
            async with sem:
                return sym, await repo.fetch_dataframe(sym, "5m", history)

        got = await asyncio.gather(*(one(s) for s in universe), return_exceptions=True)
    finally:
        await pool.close()
    bars = {
        s: df.reset_index()
        for s, df in (g for g in got if not isinstance(g, BaseException))
        if not df.empty
    }
    return bars, (nifty.reset_index() if not nifty.empty else None)


def build(universe: list[str], day: date, minute: int, history: int, workers: int) -> pd.DataFrame:
    """Fetch and compute decision rows for `universe` (blocking; run in its own process)."""
    bars, nifty = asyncio.run(_fetch_all(universe, history))
    jobs = [(s, b, nifty, day, minute) for s, b in bars.items()]
    with ProcessPoolExecutor(max_workers=workers) as ex:
        rows = [r for r in ex.map(_row, jobs, chunksize=8) if r is not None]
    return pd.DataFrame(rows)


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", required=True, help="JSON file with a list of symbols")
    ap.add_argument("--day", required=True)
    ap.add_argument("--minute", type=int, required=True)
    ap.add_argument("--history", type=int, default=5000)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    t0 = time.time()
    universe = json.loads(Path(a.universe).read_text(encoding="utf-8"))
    rows = build(universe, date.fromisoformat(a.day), a.minute, a.history, a.workers)
    rows.to_parquet(a.out, index=False)
    print(json.dumps({"rows": len(rows), "secs": round(time.time() - t0, 1)}), flush=True)


if __name__ == "__main__":
    main()
