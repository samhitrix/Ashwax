"""Read-only smoke test of the Kite WebSocket quote cache (src/market_data/kite_ticker.py). Places NO orders.

Connects one real KiteTicker (uses 1 of the 3 sockets Kite allows per API key) with the token in .env, subscribes the
NIFTY 50 anchor plus any symbols given, waits, then prints what it saw. Tokens are never printed.

What it proves, and what it cannot:
  * connection + auth + instrument dump + subscribe: works any time the token is valid
  * tick flow, lag and cache-vs-REST agreement: ONLY while the market is open (Kite pushes nothing after the close)

Usage: python scripts/smoke_kite_ws.py [--seconds 30] [SYMBOL ...]     e.g.  NFO:NIFTY26DEC25450PE  NSE:RELIANCE
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import dotenv_values  # noqa: E402
from kiteconnect import KiteConnect  # noqa: E402
from src.market_data.kite_ticker import ANCHOR, KiteFeed  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("symbols", nargs="*")
    args = ap.parse_args()
    env = dotenv_values(ROOT / ".env")
    kite = KiteConnect(api_key=env["KITE_API_KEY"])
    kite.set_access_token(env["KITE_ACCESS_TOKEN"])

    try:
        print("profile ok:", bool(kite.profile()))  # token validity, no personal data printed
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL token rejected by Kite REST: {type(exc).__name__}")
        return 2

    def load() -> dict[str, int]:
        out: dict[str, int] = {}
        for ex in ("NSE", "NFO", "BFO", "BSE"):
            for r in kite.instruments(ex):
                out[f"{ex}:{r['tradingsymbol']}"] = int(r["instrument_token"])
        return out

    feed = KiteFeed(env["KITE_API_KEY"], env["KITE_ACCESS_TOKEN"], load, max_symbols=50)
    t0 = time.time()
    feed.start()
    syms = [ANCHOR, *args.symbols]
    feed.want(syms)
    print(
        f"instrument dump + start: {time.time() - t0:.1f}s, subscribed {len(feed._subscribed)} symbol(s)"
    )
    for s in syms:
        if s not in feed._tokens:
            print(f"  unknown symbol (not in the instrument dump): {s}")

    for s in syms:  # seed from REST like the adapter does
        try:
            px = kite.ltp([s])[s]["last_price"]
            feed.seed(s, px)
            print(f"  REST ltp {s} = {px}")
        except Exception as exc:  # noqa: BLE001
            print(f"  REST ltp {s} failed: {type(exc).__name__}")

    for i in range(args.seconds):
        time.sleep(1)
        if i in (2, 9) or i == args.seconds - 1:
            print(
                f"  t+{i + 1:>2}s connected={feed._connected} healthy={feed.healthy()} ticks={feed.ticks}"
            )

    print("\nfeed vs REST right now:")
    for s in syms:
        cached = feed.price(s)
        try:
            rest = kite.ltp([s])[s]["last_price"]
        except Exception:  # noqa: BLE001
            rest = None
        print(
            f"  {s}: cache={cached} rest={rest} {'MATCH' if cached == rest else 'differs/unserved'}"
        )
    snap = feed.snapshot()
    print("\nsnapshot:", snap)
    feed.stop()
    if not snap["connected"]:
        print("RESULT: socket never connected -> check token / network")
        return 1
    if snap["ticks"] <= len(
        syms
    ):  # Kite sends one last-state tick per instrument on subscribe, then only on change
        print(
            "RESULT: connected, authenticated, subscribed; only the initial snapshot tick(s) arrived "
            "(normal when the market is closed). Tick flow and lag are NOT proven: re-run 09:15-15:30."
        )
        return 0
    print(f"RESULT: feed is live. lag p50={snap['lag_p50_s']}s p95={snap['lag_p95_s']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
