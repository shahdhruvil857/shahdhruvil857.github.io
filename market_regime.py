"""
Adaptive market regime detection.

WHY THIS EXISTS
-----------------
Before this, `scoring_engine.compute_score()` used ONE fixed weight profile
(config.SCORING_WEIGHTS) and ONE hard rule -- "if ADX < MIN_ADX_FOR_TREND,
this candle is NOT tradeable, no matter how good everything else looks" --
all day, in every market condition. That's a trend-only filter: a low-ADX
reading is *normal* and *expected* in a genuine range/chop day, not a sign
of a bad setup, so this was silently vetoing every non-trending setup from
ever reaching GEMINI or a BUY/SELL decision via the main pipeline. The only
path that could still trade in those conditions was the separate
`sideways_scalping.py` strategy -- which is exactly why the daily reports
showed SIDEWAYS_SCALPING as the dominant decision source: it wasn't that
sideways conditions were unusually common, it was that the main scoring
path had a standing rule against trading them at all.

WHAT THIS MODULE DOES
-----------------------
`detect_regime(candles)` classifies the current session as one of:
  TRENDING  -- ADX confirms a real trend AND swing structure agrees with it
  BREAKOUT  -- price just broke the recent range high/low
  REVERSAL  -- a strong reversal candle against unclear/mixed structure
  RANGE     -- none of the above (the default/fallback -- low ADX, no
               breakout, no clear structure)

`weights_for_regime(regime)` returns a re-weighted SCORING_WEIGHTS profile
for that regime (still summing to 100), so:
  - TRENDING leans harder on Trend + Market Structure (what actually matters
    in a trend).
  - RANGE leans harder on Price Action + Volatility (mean-reversion cues),
    matching what sideways_scalping.py already looks at, so the main
    scoring path can now agree with it instead of blocking it outright.
  - BREAKOUT leans hardest on Price Action (the breakout itself).
  - REVERSAL leans on Momentum + Price Action (what actually confirms a
    reversal is real).

This only changes WEIGHTS and the ADX hard-block condition in
scoring_engine.compute_score() -- it never fabricates a trade or bypasses
risk_management.py's position sizing / daily loss / consecutive-loss caps.
"""

import indicators as ind
from config import MIN_ADX_FOR_TREND, SCORING_WEIGHTS

REGIMES = ("TRENDING", "RANGE", "BREAKOUT", "REVERSAL")

# Redistributed from the same 100-point pool as config.SCORING_WEIGHTS.
# "volume" stays 0 in every profile -- spot indices (NIFTY/BANKNIFTY/SENSEX)
# carry no real traded volume from Upstox, so that weight has nowhere
# meaningful to go (see config.py's SCORING_WEIGHTS comment).
REGIME_WEIGHT_PROFILES = {
    "TRENDING": {"trend": 45, "momentum": 25, "volume": 0, "price_action": 10, "volatility": 5,  "market_structure": 15},
    "RANGE":    {"trend": 10, "momentum": 20, "volume": 0, "price_action": 35, "volatility": 25, "market_structure": 10},
    "BREAKOUT": {"trend": 20, "momentum": 15, "volume": 0, "price_action": 45, "volatility": 15, "market_structure": 5},
    "REVERSAL": {"trend": 10, "momentum": 35, "volume": 0, "price_action": 35, "volatility": 10, "market_structure": 10},
}


def weights_for_regime(regime: str) -> dict:
    """Returns a weight profile for the given regime, falling back to the
    default config.SCORING_WEIGHTS if the regime is None/unrecognized."""
    return REGIME_WEIGHT_PROFILES.get(regime, SCORING_WEIGHTS)


def detect_regime(candles, lookback: int = 20):
    """
    Returns (regime: str, reason: str). `regime` is always one of REGIMES.
    Falls back to "RANGE" (the most conservative profile -- no trend or
    breakout assumptions) when there isn't enough data yet.
    """
    if not candles or len(candles) < lookback + 2:
        return "RANGE", f"Only {len(candles)} candles so far (< {lookback + 2} needed) -- defaulting to RANGE."

    adx14 = ind.adx(candles, 14)
    breakout = ind.is_breakout(candles, lookback)
    breakdown = ind.is_breakdown(candles, lookback)
    structure = ind.market_structure(candles)
    direction_label, strength, body_pct = ind.candle_strength(candles[-1])

    if breakout or breakdown:
        side = "above" if breakout else "below"
        return "BREAKOUT", f"Price broke {side} the last {lookback}-candle range."

    if adx14 is not None and adx14 >= MIN_ADX_FOR_TREND and structure in (
        "higher_high_higher_low", "lower_high_lower_low"
    ):
        return "TRENDING", f"ADX={adx14} >= {MIN_ADX_FOR_TREND} with confirmed {structure.replace('_', ' ')} structure."

    # A strong single-candle move against unclear/mixed swing structure,
    # with ADX not yet confirming a trend -- flag as a possible reversal so
    # scoring leans on momentum/price-action rather than penalizing it for
    # not having a trend yet (a reversal is, by definition, the start of one).
    if strength in ("moderate", "strong") and structure in (None, "mixed"):
        return "REVERSAL", f"{strength} {direction_label} candle (body {body_pct}%) against {structure or 'unconfirmed'} structure."

    adx_display = adx14 if adx14 is not None else "n/a"
    return "RANGE", f"ADX={adx_display} below trend threshold ({MIN_ADX_FOR_TREND}), no breakout, no confirmed structure."
