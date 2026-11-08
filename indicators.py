"""
Manual technical indicator formulas.
All functions take `candles`: a chronological list of dicts with keys
open, high, low, close (and optionally volume).
Each returns the LATEST indicator value (or None if not enough data yet).
"""

def ema_series(values, period):
    """Return the full EMA series for a list of numbers."""
    if len(values) < period:
        return []
    k = 2 / (period + 1)
    ema = [sum(values[:period]) / period]  # seed = SMA of first `period` values
    for price in values[period:]:
        ema.append(price * k + ema[-1] * (1 - k))
    return ema


def ema(candles, period, price_key="close"):
    closes = [c[price_key] for c in candles]
    series = ema_series(closes, period)
    return series[-1] if series else None


def rsi(candles, period=14):
    closes = [c["close"] for c in candles]
    if len(closes) < period + 1:
        return None

    gains, losses = [], []
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def true_range_series(candles):
    tr = []
    for i in range(len(candles)):
        if i == 0:
            tr.append(candles[i]["high"] - candles[i]["low"])
        else:
            high, low, prev_close = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
            tr.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return tr


def atr(candles, period=14):
    tr = true_range_series(candles)
    if len(tr) < period:
        return None
    atr_val = sum(tr[:period]) / period
    for i in range(period, len(tr)):
        atr_val = (atr_val * (period - 1) + tr[i]) / period
    return atr_val


def _atr_series(candles, period=14):
    tr = true_range_series(candles)
    if len(tr) < period:
        return []
    series = [sum(tr[:period]) / period]
    for i in range(period, len(tr)):
        series.append((series[-1] * (period - 1) + tr[i]) / period)
    return series


def adx(candles, period=14):
    if len(candles) < period * 2:
        return None

    plus_dm, minus_dm = [], []
    for i in range(1, len(candles)):
        up_move = candles[i]["high"] - candles[i - 1]["high"]
        down_move = candles[i - 1]["low"] - candles[i]["low"]
        plus_dm.append(up_move if (up_move > down_move and up_move > 0) else 0)
        minus_dm.append(down_move if (down_move > up_move and down_move > 0) else 0)

    tr = true_range_series(candles)[1:]

    def wilder_smooth(values, period):
        smoothed = [sum(values[:period])]
        for v in values[period:]:
            smoothed.append(smoothed[-1] - (smoothed[-1] / period) + v)
        return smoothed

    smoothed_tr = wilder_smooth(tr, period)
    smoothed_plus_dm = wilder_smooth(plus_dm, period)
    smoothed_minus_dm = wilder_smooth(minus_dm, period)

    plus_di = [100 * (pdm / t) if t else 0 for pdm, t in zip(smoothed_plus_dm, smoothed_tr)]
    minus_di = [100 * (mdm / t) if t else 0 for mdm, t in zip(smoothed_minus_dm, smoothed_tr)]

    dx = [
        100 * abs(p - m) / (p + m) if (p + m) else 0
        for p, m in zip(plus_di, minus_di)
    ]

    if len(dx) < period:
        return None

    adx_val = sum(dx[:period]) / period
    for d in dx[period:]:
        adx_val = (adx_val * (period - 1) + d) / period
    return adx_val


def supertrend(candles, period=10, multiplier=3):
    if len(candles) < period + 1:
        return None, None

    atr_series = _atr_series(candles, period)
    if not atr_series:
        return None, None

    offset = len(candles) - len(atr_series)
    trend = "up"
    st_value = None

    for i in range(len(atr_series)):
        idx = i + offset
        c = candles[idx]
        hl2 = (c["high"] + c["low"]) / 2
        basic_upper = hl2 + multiplier * atr_series[i]
        basic_lower = hl2 - multiplier * atr_series[i]

        if i == 0:
            final_upper, final_lower = basic_upper, basic_lower
            st_value = final_upper
            trend = "down"
        else:
            final_upper = basic_upper if (basic_upper < final_upper or candles[idx - 1]["close"] > final_upper) else final_upper
            final_lower = basic_lower if (basic_lower > final_lower or candles[idx - 1]["close"] < final_lower) else final_lower

            if trend == "up" and c["close"] < final_lower:
                trend = "down"
            elif trend == "down" and c["close"] > final_upper:
                trend = "up"

            st_value = final_lower if trend == "up" else final_upper

    return trend, st_value


def vwap(candles):
    """Only meaningful for instruments with real volume (not index candles)."""
    total_pv, total_vol = 0, 0
    for c in candles:
        vol = c.get("volume", 0) or 0
        typical_price = (c["high"] + c["low"] + c["close"]) / 3
        total_pv += typical_price * vol
        total_vol += vol
    return (total_pv / total_vol) if total_vol else None


def session_price_reference(candles):
    """
    Volume-agnostic stand-in for VWAP, for use ONLY where a real institutional
    VWAP is structurally unavailable (index instruments -- NIFTY/BANKNIFTY/
    SENSEX candles from Upstox always carry volume=0, since indices aren't
    traded instruments, only their derivatives are -- see vwap() above, which
    returns None forever in that case).

    This is the plain (unweighted) session-anchored average of typical price
    ((H+L+C)/3) across all candles passed in -- i.e. what VWAP degenerates to
    when every candle is given equal weight instead of being weighted by
    volume. It is NOT a substitute for real VWAP on instruments that DO have
    volume (options, stocks, futures) -- use vwap() for those. This function
    exists specifically so mean-reversion logic (e.g. sideways_scalping.py)
    has *some* "fair value" reference line to measure distance from on
    instruments where real VWAP can never compute.
    """
    if not candles:
        return None
    typical_prices = [(c["high"] + c["low"] + c["close"]) / 3 for c in candles]
    return sum(typical_prices) / len(typical_prices)


# ---------------------------------------------------------------------------
# Additional indicators for the multi-factor scoring engine (scoring_engine.py)
# ---------------------------------------------------------------------------

def macd(candles, fast=12, slow=26, signal=9, price_key="close"):
    """Returns (macd_line, signal_line, histogram) using the latest values, or
    (None, None, None) if there isn't enough history yet."""
    closes = [c[price_key] for c in candles]
    if len(closes) < slow + signal:
        return None, None, None

    fast_series = ema_series(closes, fast)
    slow_series = ema_series(closes, slow)
    offset = len(fast_series) - len(slow_series)
    macd_series = [f - s for f, s in zip(fast_series[offset:], slow_series)]

    if len(macd_series) < signal:
        return None, None, None

    signal_series = ema_series(macd_series, signal)
    macd_line = macd_series[-1]
    signal_line = signal_series[-1]
    return macd_line, signal_line, macd_line - signal_line


def bollinger_bands(candles, period=20, std_mult=2, price_key="close"):
    """Returns (upper, middle, lower, bandwidth_pct) or (None,)*4."""
    closes = [c[price_key] for c in candles]
    if len(closes) < period:
        return None, None, None, None
    window = closes[-period:]
    middle = sum(window) / period
    variance = sum((p - middle) ** 2 for p in window) / period
    std = variance ** 0.5
    upper = middle + std_mult * std
    lower = middle - std_mult * std
    bandwidth_pct = ((upper - lower) / middle * 100) if middle else None
    return upper, middle, lower, bandwidth_pct


def keltner_channel(candles, period=20, atr_period=10, multiplier=2):
    """Returns (upper, middle, lower) based on EMA(close) +/- multiplier*ATR."""
    if len(candles) < max(period, atr_period) + 1:
        return None, None, None
    middle = ema(candles, period)
    atr_val = atr(candles, atr_period)
    if middle is None or atr_val is None:
        return None, None, None
    return middle + multiplier * atr_val, middle, middle - multiplier * atr_val


def stochastic_rsi(candles, rsi_period=14, stoch_period=14, price_key="close"):
    """Returns latest StochRSI (0-100 scale), or None."""
    closes = [c[price_key] for c in candles]
    if len(closes) < rsi_period + stoch_period + 1:
        return None

    rsi_values = []
    for end in range(rsi_period + 1, len(closes) + 1):
        window = closes[:end]
        val = rsi(
            [{"close": v} for v in window[-(rsi_period + 1):]],
            rsi_period,
        )
        if val is not None:
            rsi_values.append(val)

    if len(rsi_values) < stoch_period:
        return None

    recent = rsi_values[-stoch_period:]
    lowest, highest = min(recent), max(recent)
    if highest == lowest:
        return 50.0
    return round((rsi_values[-1] - lowest) / (highest - lowest) * 100, 2)


def relative_volume(candles, period=20):
    """Latest candle's volume vs the average of the previous `period` candles.
    Returns a ratio (1.0 = average, >1 = above-average activity), or None."""
    if len(candles) < period + 1:
        return None
    volumes = [c.get("volume", 0) or 0 for c in candles]
    baseline = volumes[-(period + 1):-1]
    avg_vol = sum(baseline) / period if period else 0
    if not avg_vol:
        return None
    return round(volumes[-1] / avg_vol, 2)


def is_volume_spike(candles, period=20, spike_mult=2.0):
    """True if the latest candle's volume is a spike relative to recent average."""
    rvol = relative_volume(candles, period)
    return bool(rvol is not None and rvol >= spike_mult)


def obv(candles):
    """On-Balance Volume — returns the latest cumulative value, or None."""
    if len(candles) < 2:
        return None
    total = 0
    for i in range(1, len(candles)):
        vol = candles[i].get("volume", 0) or 0
        if candles[i]["close"] > candles[i - 1]["close"]:
            total += vol
        elif candles[i]["close"] < candles[i - 1]["close"]:
            total -= vol
    return total


def obv_trend(candles, lookback=10):
    """'up' / 'down' / 'flat' based on OBV slope over the last `lookback` candles."""
    if len(candles) < lookback + 2:
        return None
    series = []
    running = 0
    for i in range(1, len(candles)):
        vol = candles[i].get("volume", 0) or 0
        if candles[i]["close"] > candles[i - 1]["close"]:
            running += vol
        elif candles[i]["close"] < candles[i - 1]["close"]:
            running -= vol
        series.append(running)
    recent = series[-lookback:]
    if recent[-1] > recent[0]:
        return "up"
    if recent[-1] < recent[0]:
        return "down"
    return "flat"


def atr_percent(candles, period=14):
    """ATR expressed as a % of the latest close — comparable across instruments/price levels."""
    atr_val = atr(candles, period)
    if atr_val is None or not candles:
        return None
    close = candles[-1]["close"]
    return round((atr_val / close) * 100, 3) if close else None


def candle_body_pct(candle):
    """Body size as % of the candle's total high-low range. 100 = no wicks at all."""
    rng = candle["high"] - candle["low"]
    if rng == 0:
        return 0.0
    body = abs(candle["close"] - candle["open"])
    return round(body / rng * 100, 2)


def candle_wick_pct(candle):
    """Returns (upper_wick_pct, lower_wick_pct) of the candle's total range."""
    rng = candle["high"] - candle["low"]
    if rng == 0:
        return 0.0, 0.0
    upper_wick = candle["high"] - max(candle["open"], candle["close"])
    lower_wick = min(candle["open"], candle["close"]) - candle["low"]
    return round(upper_wick / rng * 100, 2), round(lower_wick / rng * 100, 2)


def candle_strength(candle):
    """'bullish', 'bearish', or 'doji' with a rough strength label based on body %."""
    body_pct = candle_body_pct(candle)
    direction = "bullish" if candle["close"] > candle["open"] else (
        "bearish" if candle["close"] < candle["open"] else "doji")
    if body_pct < 15:
        strength = "doji"
    elif body_pct < 50:
        strength = "weak"
    elif body_pct < 75:
        strength = "moderate"
    else:
        strength = "strong"
    return direction, strength, body_pct


def gap_pct(candles):
    """Gap between previous candle's close and the latest candle's open, as %."""
    if len(candles) < 2:
        return None
    prev_close = candles[-2]["close"]
    open_ = candles[-1]["open"]
    if not prev_close:
        return None
    return round((open_ - prev_close) / prev_close * 100, 3)


def swing_points(candles, lookback=3):
    """
    Finds confirmed swing highs/lows using a simple fractal check: a candle is
    a swing high/low if its high/low is the most extreme within `lookback`
    candles on either side. Returns (swing_highs, swing_lows) as lists of
    (index, price) tuples, most recent last. Only candles with enough
    neighbours on both sides can be confirmed.
    """
    highs, lows = [], []
    n = len(candles)
    for i in range(lookback, n - lookback):
        window = candles[i - lookback: i + lookback + 1]
        if candles[i]["high"] == max(c["high"] for c in window):
            highs.append((i, candles[i]["high"]))
        if candles[i]["low"] == min(c["low"] for c in window):
            lows.append((i, candles[i]["low"]))
    return highs, lows


def market_structure(candles, lookback=3):
    """
    Classifies recent market structure from confirmed swing points:
    'higher_high_higher_low' (uptrend structure), 'lower_high_lower_low'
    (downtrend structure), or 'mixed'/None if not enough confirmed swings yet.
    """
    highs, lows = swing_points(candles, lookback)
    if len(highs) < 2 or len(lows) < 2:
        return None
    hh = highs[-1][1] > highs[-2][1]
    hl = lows[-1][1] > lows[-2][1]
    lh = highs[-1][1] < highs[-2][1]
    ll = lows[-1][1] < lows[-2][1]
    if hh and hl:
        return "higher_high_higher_low"
    if lh and ll:
        return "lower_high_lower_low"
    return "mixed"


def support_resistance_levels(candles, lookback=3, max_levels=3):
    """Returns (support_levels, resistance_levels) — the nearest confirmed swing
    lows (support) and swing highs (resistance), most recent/nearest first."""
    highs, lows = swing_points(candles, lookback)
    resistance = sorted({round(p, 2) for _, p in highs}, reverse=True)[:max_levels]
    support = sorted({round(p, 2) for _, p in lows}, reverse=True)[:max_levels]
    return support, resistance


def distance_to_resistance_pct(candles, lookback=3):
    """% distance from current close up to the nearest confirmed resistance
    above price. None if no resistance level is currently above price."""
    if not candles:
        return None
    close = candles[-1]["close"]
    _, resistance = support_resistance_levels(candles, lookback)
    above = [r for r in resistance if r > close]
    if not above:
        return None
    nearest = min(above)
    return round((nearest - close) / close * 100, 3) if close else None


def is_breakout(candles, lookback=20):
    """True if the latest close breaks above the highest high of the prior
    `lookback` candles (excluding the latest one itself)."""
    if len(candles) < lookback + 1:
        return None
    prior_high = max(c["high"] for c in candles[-(lookback + 1):-1])
    return candles[-1]["close"] > prior_high


def is_breakdown(candles, lookback=20):
    """True if the latest close breaks below the lowest low of the prior
    `lookback` candles (excluding the latest one itself)."""
    if len(candles) < lookback + 1:
        return None
    prior_low = min(c["low"] for c in candles[-(lookback + 1):-1])
    return candles[-1]["close"] < prior_low


def is_breakout_retest(candles, lookback=20, tolerance_pct=0.3):
    """
    True if price broke out above resistance in the recent window and has now
    pulled back to retest that level (within tolerance_pct%) and held above it
    on the latest close — a classic higher-quality breakout-retest entry.
    """
    if len(candles) < lookback + 2:
        return None
    breakout_level = max(c["high"] for c in candles[-(lookback + 2):-2])
    latest = candles[-1]
    broke_out_recently = any(c["close"] > breakout_level for c in candles[-3:-1])
    if not broke_out_recently:
        return False
    near_level = abs(latest["low"] - breakout_level) / breakout_level * 100 <= tolerance_pct
    held_above = latest["close"] >= breakout_level
    return bool(near_level and held_above)