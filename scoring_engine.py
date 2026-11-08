"""
Local multi-factor weighted confidence scoring engine.

This runs entirely on candle data already in memory -- no API calls, no
tokens, no rate limits -- so it can run on EVERY candle close for EVERY
instrument, cheaply. It has two jobs:

  1. PRE-FILTER for GEMINI: only spend a GEMINI call on candles that already
     look like a real opportunity locally (raises trade quality AND cuts
     wasted quota on the free tier).
  2. FALLBACK decision engine: if GEMINI is unavailable (quota exhausted,
     network error, timeout), the bot can still make a disciplined,
     multi-factor WAIT/BUY/SELL decision instead of going dark.

Scoring model (weights sum to 100, see config.SCORING_WEIGHTS):
    Trend            30%   EMA20/EMA50/EMA200 alignment + Supertrend direction
    Momentum         20%   RSI, MACD, ADX, Stochastic RSI
    Volume           15%   Relative volume, volume spike, OBV trend, VWAP position
    Price Action     15%   Breakout / breakout-retest, candle strength, gap, wicks
    Volatility       10%   ATR% in an acceptable "tradeable but not chaotic" band
    Market Structure 10%   Higher-high/higher-low structure, distance to resistance

Each factor contributes 0-100% of its own weight based on how many of its
sub-checks pass, and every sub-check that passes/fails is recorded as a
human-readable reason -- nothing is a black box.
"""

from dataclasses import dataclass, field
from typing import Optional

import indicators as ind
from config import SCORING_WEIGHTS, SCORE_THRESHOLDS, MIN_ADX_FOR_TREND, ATR_PCT_ACCEPTABLE_RANGE

# 2026-09-30 calibration for 5-minute INDEX candles. Several checks were
# all-or-nothing with daily-chart thresholds and failed on almost every candle
# (Bollinger width >= 1.5% failed 93%, full breakout required failed 88%), which
# pinned local confidence around 50-70. They now give partial credit.
BB_WIDTH_FULL_PCT = 0.45     # 5m index Bollinger bandwidth that earns full credit
BB_WIDTH_HALF_PCT = 0.25     # half credit from here
RANGE_EDGE_FRACTION = 0.25   # close in the outer 25% of the 20-candle range = half breakout credit


@dataclass
class FactorResult:
    name: str
    weight: float
    score_pct: float            # 0-100, how much of this factor's own weight was earned
    passed: list = field(default_factory=list)
    failed: list = field(default_factory=list)

    @property
    def contribution(self) -> float:
        return round(self.weight * (self.score_pct / 100), 2)


@dataclass
class ScoreResult:
    instrument: str
    direction: str                       # "BULLISH" or "BEARISH" -- which side this score supports
    confidence: float                    # 0-100 final weighted confidence
    decision_label: str                  # WAIT / WEAK_BUY / BUY / STRONG_BUY / HIGH_CONVICTION_BUY (BULLISH)
                                          # or WAIT / WEAK_SELL / SELL / STRONG_SELL / HIGH_CONVICTION_SELL (BEARISH)
    confidence_tier: str                 # direction-agnostic strength: WAIT / WEAK / STANDARD / STRONG / HIGH_CONVICTION
                                          # -- use THIS (not decision_label) whenever you need to compare
                                          # confidence strength regardless of BUY/SELL side (e.g. the GEMINI
                                          # call gate). decision_label is for DISPLAY only.
    factors: list                        # list[FactorResult]
    passed_indicators: list
    failed_indicators: list
    reasons: list                        # human-readable summary lines (for logs/reports)
    tradeable: bool                      # False if hard-blocking conditions failed (e.g. no trend)
    regime: Optional[str] = None         # NEW: market_regime.REGIMES value used for this score, if any


# Direction-agnostic strength tier, ordered weakest -> strongest. This is what
# LOCAL_SCORE_MIN_TO_CALL_GEMINI and any other "how strong is this signal"
# comparison should key off, since it doesn't care whether the setup is a
# BUY (CALL) or a SELL (PUT) -- only decision_label (for display) does.
TIER_ORDER = ["WAIT", "WEAK", "STANDARD", "STRONG", "HIGH_CONVICTION"]


def _tier(score):
    """Direction-agnostic confidence strength -- WAIT/WEAK/STANDARD/STRONG/HIGH_CONVICTION."""
    if score < SCORE_THRESHOLDS["wait"]:
        return "WAIT"
    if score < SCORE_THRESHOLDS["weak_buy"]:
        return "WEAK"
    if score < SCORE_THRESHOLDS["buy"]:
        return "STANDARD"
    if score < SCORE_THRESHOLDS["strong_buy"]:
        return "STRONG"
    return "HIGH_CONVICTION"


def _bucket(score, direction):
    """Direction-aware DISPLAY label. BUG FIX (2026-08): this used to always
    return a "_BUY" suffix even for BEARISH (SELL/PUT) signals, so the
    dashboard's Signals & Predictions tab and console logs would show e.g.
    "STRONG_BUY" for what was actually a strong PUT setup. Now mirrors the
    same confidence tier into a "_SELL" label when direction is BEARISH.
    The actual trade side was NEVER wrong (it's always driven by `direction`,
    not by this label) -- only the label text was misleading."""
    tier = _tier(score)
    if tier == "WAIT":
        return "WAIT"
    suffix = "BUY" if direction == "BULLISH" else "SELL"
    if tier == "WEAK":
        return f"WEAK_{suffix}"
    if tier == "STANDARD":
        return suffix
    if tier == "STRONG":
        return f"STRONG_{suffix}"
    return f"HIGH_CONVICTION_{suffix}"


def _range_edge(candles, direction, lookback=20):
    """True if the latest close sits in the outer RANGE_EDGE_FRACTION of the
    prior `lookback` candles' range, on the trade-direction side."""
    if len(candles) < lookback + 1:
        return False
    prior = candles[-(lookback + 1):-1]
    hi = max(c["high"] for c in prior); lo = min(c["low"] for c in prior)
    if hi <= lo:
        return False
    pos = (candles[-1]["close"] - lo) / (hi - lo)
    return pos >= 1 - RANGE_EDGE_FRACTION if direction == "BULLISH" else pos <= RANGE_EDGE_FRACTION


def _score_trend(candles, weights, direction_hint=None):
    passed, failed = [], []
    ema20 = ind.ema(candles, 20)
    ema50 = ind.ema(candles, 50)
    ema200 = ind.ema(candles, 200)
    trend_dir, _ = ind.supertrend(candles, 10, 3)
    close = candles[-1]["close"] if candles else None

    checks_total = 4
    checks_passed = 0

    bullish_votes = 0
    bearish_votes = 0

    if ema20 is not None and close is not None:
        if close > ema20:
            passed.append("Price above EMA20")
            bullish_votes += 1
        else:
            failed.append("Price below EMA20")
            bearish_votes += 1

    if ema20 is not None and ema50 is not None:
        if ema20 > ema50:
            passed.append("EMA20 above EMA50 (short-term bullish)")
            bullish_votes += 1
        else:
            failed.append("EMA20 below EMA50 (short-term bearish)")
            bearish_votes += 1

    if ema50 is not None and ema200 is not None:
        if ema50 > ema200:
            passed.append("EMA50 above EMA200 (long-term bullish)")
            bullish_votes += 1
        else:
            failed.append("EMA50 below EMA200 (long-term bearish)")
            bearish_votes += 1
    # EMA200 often unavailable intraday (needs 200 candles) -- don't penalize hard,
    # just skip this vote when data isn't there yet.

    if trend_dir is not None:
        if trend_dir == "up":
            passed.append("Supertrend is bullish")
            bullish_votes += 1
        else:
            failed.append("Supertrend is bearish")
            bearish_votes += 1

    direction = "BULLISH" if bullish_votes >= bearish_votes else "BEARISH"
    total_votes = bullish_votes + bearish_votes
    if total_votes == 0:
        return FactorResult("Trend", weights["trend"], 0, passed, failed), "BULLISH"

    aligned_votes = bullish_votes if direction == "BULLISH" else bearish_votes
    score_pct = round((aligned_votes / total_votes) * 100, 1)
    return FactorResult("Trend", weights["trend"], score_pct, passed, failed), direction


def _score_momentum(candles, direction, weights):
    passed, failed = [], []
    rsi14 = ind.rsi(candles, 14)
    macd_line, signal_line, hist = ind.macd(candles)
    adx14 = ind.adx(candles, 14)
    stoch_rsi = ind.stochastic_rsi(candles)

    votes, total = 0, 0

    if rsi14 is not None:
        total += 1
        if direction == "BULLISH":
            if 45 <= rsi14 <= 70:
                passed.append(f"RSI healthy for bullish entry ({rsi14})")
                votes += 1
            elif rsi14 > 70:
                passed.append(f"RSI strong but stretched ({rsi14}) -- half credit")
                votes += 0.5
            else:
                failed.append(f"RSI too weak for bullish entry ({rsi14})")
        else:
            if 30 <= rsi14 <= 55:
                passed.append(f"RSI healthy for bearish entry ({rsi14})")
                votes += 1
            elif rsi14 < 30:
                passed.append(f"RSI strong but stretched ({rsi14}) -- half credit")
                votes += 0.5
            else:
                failed.append(f"RSI too strong for bearish entry ({rsi14})")

    if macd_line is not None:
        total += 1
        if direction == "BULLISH" and macd_line > signal_line:
            passed.append("MACD above signal line (bullish momentum)")
            votes += 1
        elif direction == "BEARISH" and macd_line < signal_line:
            passed.append("MACD below signal line (bearish momentum)")
            votes += 1
        else:
            failed.append("MACD not confirming momentum direction")

    if adx14 is not None:
        total += 1
        if adx14 >= MIN_ADX_FOR_TREND:
            passed.append(f"ADX shows a real trend ({adx14})")
            votes += 1
        else:
            failed.append(f"ADX too low, weak/no trend ({adx14} < {MIN_ADX_FOR_TREND})")

    if stoch_rsi is not None:
        total += 1
        if direction == "BULLISH" and stoch_rsi < 80:
            passed.append(f"StochRSI not overbought ({stoch_rsi})")
            votes += 1
        elif direction == "BEARISH" and stoch_rsi > 20:
            passed.append(f"StochRSI not oversold ({stoch_rsi})")
            votes += 1
        else:
            # Extreme IN the trade direction = strong momentum, just stretched.
            passed.append(f"StochRSI extreme in trade direction ({stoch_rsi}) -- half credit")
            votes += 0.5

    score_pct = round((votes / total) * 100, 1) if total else 0
    return FactorResult("Momentum", weights["momentum"], score_pct, passed, failed)


def _score_volume(candles, weights):
    passed, failed = [], []
    rvol = ind.relative_volume(candles)
    spike = ind.is_volume_spike(candles)
    obv_dir = ind.obv_trend(candles)
    vwap_val = ind.vwap(candles)
    close = candles[-1]["close"] if candles else None

    votes, total = 0, 0

    if rvol is not None:
        total += 1
        if rvol >= 1.2:
            passed.append(f"Relative volume above average ({rvol}x)")
            votes += 1
        else:
            failed.append(f"Relative volume below average ({rvol}x)")

    if spike is not None:
        total += 1
        if spike:
            passed.append("Volume spike detected")
            votes += 1
        else:
            failed.append("No volume spike")

    if obv_dir is not None:
        total += 1
        if obv_dir == "up":
            passed.append("OBV trending up (buying pressure)")
            votes += 1
        elif obv_dir == "down":
            failed.append("OBV trending down (selling pressure)")
        else:
            failed.append("OBV flat")

    if vwap_val is not None and close is not None:
        total += 1
        if close >= vwap_val:
            passed.append("Price above VWAP")
            votes += 1
        else:
            failed.append("Price below VWAP")

    # Index candles from Upstox often carry no real volume field -- in that
    # case every sub-check above is skipped (total stays 0). Don't let a lack
    # of volume DATA look identical to a lack of volume CONFIRMATION: treat
    # "no data" as neutral (50%) rather than 0%, since it's not a real fail.
    if total == 0:
        return FactorResult("Volume", weights["volume"], 50.0,
                             ["Volume data unavailable for this instrument (neutral)"], failed)

    score_pct = round((votes / total) * 100, 1)
    return FactorResult("Volume", weights["volume"], score_pct, passed, failed)


def _score_price_action(candles, direction, weights):
    passed, failed = [], []
    latest = candles[-1] if candles else None
    votes, total = 0, 0

    breakout = ind.is_breakout(candles)
    breakdown = ind.is_breakdown(candles)
    retest = ind.is_breakout_retest(candles)
    gap = ind.gap_pct(candles)

    if breakout is not None or breakdown is not None:
        total += 1
        if direction == "BULLISH" and breakout:
            passed.append("Breakout above recent range high")
            votes += 1
        elif direction == "BEARISH" and breakdown:
            passed.append("Breakdown below recent range low")
            votes += 1
        else:
            edge = _range_edge(candles, direction)
            if edge:
                passed.append("Closing near the range edge in trade direction -- half credit")
                votes += 0.5
            else:
                failed.append("No confirmed breakout/breakdown in trade direction")

    if retest:
        # Bonus only. BUG FIX: "not retesting" used to be added to the total,
        # which silently docked price action on almost every candle.
        total += 1
        passed.append("Breakout-retest holding (higher-quality entry)")
        votes += 1

    if latest is not None:
        total += 1
        direction_label, strength, body_pct = ind.candle_strength(latest)
        upper_wick, lower_wick = ind.candle_wick_pct(latest)
        aligned = (direction == "BULLISH" and direction_label == "bullish") or \
                  (direction == "BEARISH" and direction_label == "bearish")
        if aligned and strength in ("moderate", "strong"):
            passed.append(f"{strength.capitalize()} {direction_label} candle (body {body_pct}%)")
            votes += 1
        elif aligned:
            passed.append(f"Weak but aligned {direction_label} candle (body {body_pct}%) -- half credit")
            votes += 0.5
        else:
            failed.append(f"Candle strength weak/misaligned ({direction_label}, body {body_pct}%, "
                           f"upper wick {upper_wick}%, lower wick {lower_wick}%)")

    if gap is not None and abs(gap) > 0:
        total += 1
        if abs(gap) <= 0.5:
            passed.append(f"No disruptive gap ({gap}%)")
            votes += 1
        else:
            failed.append(f"Large gap increases entry risk ({gap}%)")

    score_pct = round((votes / total) * 100, 1) if total else 50.0
    return FactorResult("Price Action", weights["price_action"], score_pct, passed, failed)


def _score_volatility(candles, weights):
    passed, failed = [], []
    atr_pct = ind.atr_percent(candles)
    upper, middle, lower, bw_pct = ind.bollinger_bands(candles)

    votes, total = 0, 0
    lo, hi = ATR_PCT_ACCEPTABLE_RANGE

    if atr_pct is not None:
        total += 1
        if lo <= atr_pct <= hi:
            passed.append(f"ATR% in tradeable range ({atr_pct}%)")
            votes += 1
        elif atr_pct < lo:
            failed.append(f"ATR% too low, choppy/illiquid conditions ({atr_pct}%)")
        else:
            failed.append(f"ATR% too high, excessive volatility risk ({atr_pct}%)")

    if bw_pct is not None:
        total += 1
        if bw_pct >= BB_WIDTH_FULL_PCT:
            passed.append(f"Bollinger bandwidth shows room to move ({bw_pct}%)")
            votes += 1
        elif bw_pct >= BB_WIDTH_HALF_PCT:
            passed.append(f"Bollinger bandwidth moderate ({bw_pct}%) -- half credit")
            votes += 0.5
        else:
            failed.append(f"Bollinger bands very tight, low expansion ({bw_pct}%)")

    score_pct = round((votes / total) * 100, 1) if total else 50.0
    return FactorResult("Volatility", weights["volatility"], score_pct, passed, failed)


def _score_market_structure(candles, direction, weights):
    passed, failed = [], []
    structure = ind.market_structure(candles)
    dist_to_res = ind.distance_to_resistance_pct(candles)

    votes, total = 0, 0

    if structure is not None:
        total += 1
        if direction == "BULLISH" and structure == "higher_high_higher_low":
            passed.append("Market structure: higher-highs/higher-lows (bullish)")
            votes += 1
        elif direction == "BEARISH" and structure == "lower_high_lower_low":
            passed.append("Market structure: lower-highs/lower-lows (bearish)")
            votes += 1
        else:
            failed.append(f"Market structure not confirming ({structure})")

    if dist_to_res is not None:
        total += 1
        if direction == "BULLISH" and dist_to_res < 0.15:
            failed.append(f"Resistance too close ({dist_to_res}% away)")
        else:
            passed.append("No major resistance immediately overhead"
                           if direction == "BULLISH" else "Structure check clear")
            votes += 1

    score_pct = round((votes / total) * 100, 1) if total else 50.0
    return FactorResult("Market Structure", weights["market_structure"], score_pct, passed, failed)


def compute_score(instrument: str, candles: list, regime: Optional[str] = None) -> Optional[ScoreResult]:
    """
    Main entry point. Needs enough candles for the slowest indicator (MACD
    needs ~35, EMA200 needs 200) to produce meaningful results -- with fewer
    candles the affected sub-checks are simply skipped (neutral), not failed.
    Returns None if there isn't even enough data for a baseline trend read.

    regime (NEW, optional): one of market_regime.REGIMES ("TRENDING",
    "RANGE", "BREAKOUT", "REVERSAL"). When given, factor weights are pulled
    from market_regime.weights_for_regime(regime) instead of the fixed
    config.SCORING_WEIGHTS, and the ADX hard-block below only applies in
    TRENDING regime (a low ADX reading is *expected*, not disqualifying, in
    RANGE/BREAKOUT/REVERSAL conditions). Callers that don't pass a regime
    keep the original fixed-weight, always-hard-blocked-on-ADX behavior.
    """
    if len(candles) < 20:
        return None

    if regime is not None:
        from market_regime import weights_for_regime
        weights = weights_for_regime(regime)
    else:
        weights = SCORING_WEIGHTS

    trend_factor, direction = _score_trend(candles, weights)
    momentum_factor = _score_momentum(candles, direction, weights)
    volume_factor = _score_volume(candles, weights)
    price_action_factor = _score_price_action(candles, direction, weights)
    volatility_factor = _score_volatility(candles, weights)
    structure_factor = _score_market_structure(candles, direction, weights)

    factors = [trend_factor, momentum_factor, volume_factor,
               price_action_factor, volatility_factor, structure_factor]

    confidence = round(sum(f.contribution for f in factors), 2)
    decision_label = _bucket(confidence, direction)
    confidence_tier = _tier(confidence)

    passed_indicators = [r for f in factors for r in f.passed]
    failed_indicators = [r for f in factors for r in f.failed]

    adx14 = ind.adx(candles, 14)
    hard_block_reasons = []
    # Only enforce the "must have a real trend" hard rule in TRENDING regime
    # (or when no regime was supplied, preserving old behavior for any
    # caller that hasn't been updated to pass one). In RANGE/BREAKOUT/
    # REVERSAL, a low ADX is normal, not disqualifying -- those regimes'
    # weight profiles above already lean away from Trend to compensate.
    if regime in (None, "TRENDING") and adx14 is not None and adx14 < MIN_ADX_FOR_TREND:
        hard_block_reasons.append(f"ADX {adx14} below minimum {MIN_ADX_FOR_TREND} — trend too weak to trade")

    tradeable = confidence >= SCORE_THRESHOLDS["wait"] and not hard_block_reasons

    reasons = []
    for f in factors:
        if hasattr(f, "name"):
            reasons.append(f"{f.name}: {getattr(f, 'score_pct', 0)}% of weight ({getattr(f, 'contribution', 0)}/{getattr(f, 'weight', 0)} pts)")
        elif isinstance(f, dict):
            reasons.append(f"{f.get('name', 'Factor')}: {f.get('score_pct', 0)}% of weight ({f.get('contribution', 0)}/{f.get('weight', 0)} pts)")
    reasons.extend(hard_block_reasons)
    if not tradeable and not hard_block_reasons:
        reasons.append(f"Confidence {confidence} below minimum tradeable threshold "
                        f"({SCORE_THRESHOLDS['wait']})")

    return ScoreResult(
        instrument=instrument,
        direction=direction,
        confidence=confidence,
        decision_label=decision_label,
        confidence_tier=confidence_tier,
        factors=factors,
        passed_indicators=passed_indicators,
        failed_indicators=failed_indicators,
        reasons=reasons,
        tradeable=tradeable,
        regime=regime,
    )
