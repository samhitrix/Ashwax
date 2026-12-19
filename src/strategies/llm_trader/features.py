"""Per-bar intraday features for the LLM trader -- ONE definition for research and live.

`compute_features(df)` turns a multi-day 5m OHLCV frame into one row per bar holding only what
was knowable at that bar's CLOSE (no lookahead). The research engine evaluates the agent's specs
over every bar of history; the live `scan` tool takes each symbol's last row. Same function on
both sides, so a pattern the agent researched means the same thing when it scans live.

Conventions: bar timestamps are bar START times (Kite), IST. `minute` = minutes since 09:15 of
the bar start, so the 09:15 bar is 0 and it closes at minute 5. Percentages are in percent.
Daily-derived fields use PRIOR sessions only (shifted by one day).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

IST = "Asia/Kolkata"
OR_LAST_BAR_MINUTE = 10  # opening range = 09:15-09:30; complete at the close of the 09:25 bar
VOL_LOOKBACK_DAYS = 20

# Fields the agent may reference in filters (name -> one-line meaning, shown to the LLM).
FIELD_DOCS: dict[str, str] = {
    "minute": "minutes since 09:15 at bar start (09:15 bar = 0)",
    "chg_pct": "% change vs previous session close",
    "gap_pct": "% gap of today's open vs previous close",
    "vwap_dist_pct": "% distance of close from session VWAP",
    "dist_pdh_pct": "% distance of close from previous day high",
    "dist_pdl_pct": "% distance of close from previous day low",
    "dist_pwh_pct": "% distance of close from prior-5-session high",
    "dist_pwl_pct": "% distance of close from prior-5-session low",
    "dist_or_high_pct": "% distance of close from opening-range high (NaN before 09:30)",
    "dist_or_low_pct": "% distance of close from opening-range low (NaN before 09:30)",
    "off_day_high_pct": "% below today's high so far (>=0)",
    "off_day_low_pct": "% above today's low so far (>=0)",
    "day_range_pct": "today's high-low so far as % of previous close",
    "vol_tod_ratio": "today's cumulative volume vs 20-day average at the same time of day",
    "bar_vol_ratio": "this bar's volume vs the previous 20 bars' average",
    "atr5m_pct": "5m ATR(14) as % of close",
    "ret_15m_pct": "% return over the last 3 bars (same session)",
    "ret_60m_pct": "% return over the last 12 bars (same session)",
    "ema20_dist_pct": "% distance of close from 5m EMA(20)",
    "daily_atr_pct": "daily ATR(14) of prior sessions as % of previous close",
    "vs_20dma_pct": "% of close vs 20-day SMA of prior closes",
    "vs_50dma_pct": "% of close vs 50-day SMA of prior closes",
    "prev_range_pct": "previous session's high-low as % of its prior close",
    "prev_nr7": "1 if previous session had the narrowest range of the last 7",
    "prev_inside": "1 if previous session was an inside day",
    "nifty_chg_pct": "NIFTY 50 % change vs its previous close at this bar",
    "nifty_vwap_dist_pct": "NIFTY 50 % distance from its session mean price",
    "rs_vs_nifty_pct": "chg_pct minus nifty_chg_pct",
    "nifty_gap_pct": "NIFTY 50 % gap of today's open vs its previous close",
    "day_type": (
        "NIFTY day type so far: 1 trend_up, 2 trend_down, 3 range, 4 mixed "
        "(see DAY_TYPES; filter with between [k, k])"
    ),
}

# Day type from NIFTY, known at each bar's close. "Trend" = NIFTY has moved at least
# TREND_ATR_FRAC of its own daily ATR AND sits on the same side of its session mean price.
TREND_ATR_FRAC = 0.4
DAY_TYPES = {1: "trend_up", 2: "trend_down", 3: "range", 4: "mixed"}

# Price levels kept for triggers and stops (not offered as filter fields).
LEVEL_COLS = [
    "pdh",
    "pdl",
    "pdc",
    "pwh",
    "pwl",
    "or_high",
    "or_low",
    "vwap",
    "day_high_prev",
    "day_low_prev",
    "atr5m",
]


def _to_ist(ts: pd.Series) -> pd.Series:
    ts = pd.to_datetime(ts)
    if ts.dt.tz is None:
        return ts.dt.tz_localize(IST)
    return ts.dt.tz_convert(IST)


def _pct(a: pd.Series, b: pd.Series) -> pd.Series:
    return (a / b.where(b > 0) - 1.0) * 100.0


def _daily_table(d: pd.DataFrame) -> pd.DataFrame:
    g = d.groupby("day", sort=True)
    daily = g.agg(o=("open", "first"), h=("high", "max"), l=("low", "min"), c=("close", "last"))
    prev_c = daily["c"].shift(1)
    rng = daily["h"] - daily["l"]
    tr = pd.concat([rng, (daily["h"] - prev_c).abs(), (daily["l"] - prev_c).abs()], axis=1).max(
        axis=1
    )
    out = pd.DataFrame(index=daily.index)
    out["pdc"] = prev_c
    out["pdh"] = daily["h"].shift(1)
    out["pdl"] = daily["l"].shift(1)
    out["pwh"] = daily["h"].shift(1).rolling(5).max()
    out["pwl"] = daily["l"].shift(1).rolling(5).min()
    out["day_open"] = daily["o"]
    out["daily_atr"] = tr.rolling(14).mean().shift(1)
    out["sma20"] = daily["c"].rolling(20).mean().shift(1)
    out["sma50"] = daily["c"].rolling(50).mean().shift(1)
    out["prev_range_pct"] = (rng / prev_c * 100.0).shift(1)
    out["prev_nr7"] = (rng == rng.rolling(7).min()).astype(float).shift(1)
    inside = (daily["h"] <= daily["h"].shift(1)) & (daily["l"] >= daily["l"].shift(1))
    out["prev_inside"] = inside.astype(float).shift(1)
    return out


def _vol_tod_ratio(d: pd.DataFrame) -> pd.Series:
    """Cumulative day volume at this minute vs its average at the same minute, prior 20 days."""
    piv = d.pivot_table(index="day", columns="minute", values="cum_v", aggfunc="last")
    base = piv.rolling(VOL_LOOKBACK_DAYS, min_periods=10).mean().shift(1)
    base_long = base.stack().rename("base").reset_index()
    merged = d[["day", "minute"]].merge(base_long, on=["day", "minute"], how="left")
    base_v = merged["base"].to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = d["cum_v"].to_numpy() / np.where(base_v > 0, base_v, np.nan)
    return pd.Series(ratio, index=d.index)


def day_type_code(chg: pd.Series, vwap_dist: pd.Series, atr_pct: pd.Series) -> pd.Series:
    """Classify NIFTY's day so far into DAY_TYPES codes (NaN when inputs are missing).

    trend_up: chg >= +TREND_ATR_FRAC x daily ATR% and above session mean; trend_down mirrors it;
    range: |chg| below the threshold; mixed: big move but on the wrong side of the mean (fading).
    """
    thr = atr_pct * TREND_ATR_FRAC
    code = np.where(
        (chg >= thr) & (vwap_dist >= 0),
        1,
        np.where((chg <= -thr) & (vwap_dist <= 0), 2, np.where(chg.abs() < thr, 3, 4)),
    ).astype(float)
    missing = chg.isna() | vwap_dist.isna() | atr_pct.isna()
    return pd.Series(np.where(missing, np.nan, code), index=chg.index)


def compute_features(df: pd.DataFrame, nifty: pd.DataFrame | None = None) -> pd.DataFrame:
    """Compute per-bar features (known at each bar's close) for one symbol.

    Args:
        df: 5m bars with columns date, open, high, low, close, volume (multi-day, any order).
        nifty: Optional NIFTY 50 5m bars in the same format, for index-relative fields.

    Returns:
        DataFrame with `ts`, `day`, OHLCV, every FIELD_DOCS field and LEVEL_COLS, float32 where
        numeric. Rows lacking history carry NaN (filters on NaN are false, never faked).
    """
    d = df[["date", "open", "high", "low", "close", "volume"]].copy()
    d["ts"] = _to_ist(d.pop("date"))
    d = d.sort_values("ts").reset_index(drop=True)
    d["day"] = d["ts"].dt.tz_localize(None).dt.normalize()
    d["minute"] = d["ts"].dt.hour * 60 + d["ts"].dt.minute - 555
    g = d.groupby("day", sort=False)

    daily = _daily_table(d)
    for col in daily.columns:
        d[col] = d["day"].map(daily[col])

    d["cum_v"] = g["volume"].cumsum()
    tp = (d["high"] + d["low"] + d["close"]) / 3.0
    has_vol = d["volume"].sum() > 0
    if has_vol:
        d["vwap"] = (tp * d["volume"]).groupby(d["day"]).cumsum() / d["cum_v"].where(d["cum_v"] > 0)
    else:  # indices carry no volume -> session mean price stands in for VWAP
        d["vwap"] = tp.groupby(d["day"]).cumsum() / (g.cumcount() + 1)

    d["day_high_prev"] = g["high"].cummax().groupby(d["day"]).shift(1)
    d["day_low_prev"] = g["low"].cummin().groupby(d["day"]).shift(1)
    day_high = g["high"].cummax()
    day_low = g["low"].cummin()

    or_mask = d["minute"] <= OR_LAST_BAR_MINUTE
    or_hi = d["high"].where(or_mask).groupby(d["day"]).transform("max")
    or_lo = d["low"].where(or_mask).groupby(d["day"]).transform("min")
    known = d["minute"] >= OR_LAST_BAR_MINUTE
    d["or_high"] = or_hi.where(known)
    d["or_low"] = or_lo.where(known)

    prev_close_bar = d["close"].shift(1)
    tr = pd.concat(
        [
            d["high"] - d["low"],
            (d["high"] - prev_close_bar).abs(),
            (d["low"] - prev_close_bar).abs(),
        ],
        axis=1,
    ).max(axis=1)
    d["atr5m"] = tr.rolling(14).mean()
    ema20 = d["close"].ewm(span=20, adjust=False).mean()

    c = d["close"]
    d["chg_pct"] = _pct(c, d["pdc"])
    d["gap_pct"] = _pct(d["day_open"], d["pdc"])
    d["vwap_dist_pct"] = _pct(c, d["vwap"])
    d["dist_pdh_pct"] = _pct(c, d["pdh"])
    d["dist_pdl_pct"] = _pct(c, d["pdl"])
    d["dist_pwh_pct"] = _pct(c, d["pwh"])
    d["dist_pwl_pct"] = _pct(c, d["pwl"])
    d["dist_or_high_pct"] = _pct(c, d["or_high"])
    d["dist_or_low_pct"] = _pct(c, d["or_low"])
    d["off_day_high_pct"] = (day_high - c) / c * 100.0
    d["off_day_low_pct"] = (c - day_low) / c * 100.0
    d["day_range_pct"] = (day_high - day_low) / d["pdc"] * 100.0
    d["vol_tod_ratio"] = _vol_tod_ratio(d) if has_vol else np.nan
    if has_vol:
        d["bar_vol_ratio"] = d["volume"] / d["volume"].rolling(20).mean().shift(1)
    else:
        d["bar_vol_ratio"] = np.nan
    d["atr5m_pct"] = d["atr5m"] / c * 100.0
    d["ret_15m_pct"] = _pct(c, g["close"].shift(3))
    d["ret_60m_pct"] = _pct(c, g["close"].shift(12))
    d["ema20_dist_pct"] = _pct(c, ema20)
    d["daily_atr_pct"] = d["daily_atr"] / d["pdc"] * 100.0
    d["vs_20dma_pct"] = _pct(c, d["sma20"])
    d["vs_50dma_pct"] = _pct(c, d["sma50"])

    if nifty is not None and not nifty.empty:
        nf = compute_features(nifty)[
            ["ts", "chg_pct", "vwap_dist_pct", "gap_pct", "daily_atr_pct"]
        ].rename(
            columns={
                "chg_pct": "nifty_chg_pct",
                "vwap_dist_pct": "nifty_vwap_dist_pct",
                "gap_pct": "nifty_gap_pct",
                "daily_atr_pct": "_nifty_atr_pct",
            }
        )
        d = d.merge(nf, on="ts", how="left")
        d["rs_vs_nifty_pct"] = d["chg_pct"] - d["nifty_chg_pct"]
        d["day_type"] = day_type_code(
            d["nifty_chg_pct"], d["nifty_vwap_dist_pct"], d.pop("_nifty_atr_pct")
        )
    else:
        for col in (
            "nifty_chg_pct",
            "nifty_vwap_dist_pct",
            "rs_vs_nifty_pct",
            "nifty_gap_pct",
            "day_type",
        ):
            d[col] = np.nan

    keep = ["ts", "day", "open", "high", "low", "close", "volume"]
    keep += list(FIELD_DOCS) + [c for c in LEVEL_COLS if c not in FIELD_DOCS]
    out = d[keep].copy()
    num = out.columns.difference(["ts", "day"])
    out[num] = out[num].astype("float32")
    return out
