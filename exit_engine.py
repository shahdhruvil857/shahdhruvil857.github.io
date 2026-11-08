"""
Intelligent EXIT logic, layered on top of the basic SL/target checks already
in paper_trading.py. Every function here answers one question -- "should we
exit right now, and why?" -- so paper_trading.check_and_manage_open_position
can walk through them in priority order and always attach a specific reason.

Nothing here places orders; it only returns decisions. paper_trading.py still
owns execution (paper fill / broker order) and bookkeeping.
"""

from datetime import datetime, timezone, timedelta

import indicators as ind
from config import (
    EXIT_EMA_CROSS_ENABLED, EXIT_MACD_ENABLED, EXIT_RSI_ENABLED,
    RSI_EXIT_OVERBOUGHT, RSI_EXIT_OVERSOLD, EXIT_REVERSAL_CANDLE_ENABLED,
    EXIT_ATR_ENABLED, ATR_EXIT_MULTIPLIER, MAX_HOLDING_MINUTES,
    PARTIAL_PROFIT_ENABLED, PARTIAL_PROFIT_TRIGGER_PCT, PARTIAL_PROFIT_BOOK_PCT,
    BREAK_EVEN_ENABLED, BREAK_EVEN_TRIGGER_PCT,
    SCALP_MODE_ENABLED, SCALP_TARGET_POINTS, MULTI_TARGET_ENABLED,
    IST,
)


def _progress_pct(position, current_ltp):
    entry, target = position["entry_price"], position["target_price"]
    total_move = abs(target - entry)
    if total_move <= 0:
        return 0
    favorable_move = (current_ltp - entry) if position["direction"] == "BUY" else (entry - current_ltp)
    return round((favorable_move / total_move) * 100, 1)


def check_scalp_target_exit(position, current_ltp):
    """
    SCALP MODE ONLY, and only when MULTI_TARGET_ENABLED is False. Auto-exits
    the instant the option premium has moved SCALP_TARGET_POINTS in our favor
    from entry -- regardless of the normal target_price. When MULTI_TARGET_ENABLED
    is True (the default), the 3-tier target ladder (Target 1/2/3, see
    paper_trading._maybe_book_multi_targets and config.TARGET_POINT_OFFSETS) owns
    profit-taking instead, so this single-shot check steps aside.
    """
    if MULTI_TARGET_ENABLED:
        return False, None
    if not SCALP_MODE_ENABLED:
        return False, None
    entry = position["entry_price"]
    points_gained = (current_ltp - entry) if position["direction"] == "BUY" else (entry - current_ltp)
    if points_gained >= SCALP_TARGET_POINTS:
        return True, f"Scalp target hit (+{round(points_gained, 2)} pts, target was +{SCALP_TARGET_POINTS})"
    return False, None


def check_take_profit_stop_loss(position, current_ltp):
    """Hard TP/SL check. Returns (should_exit, reason) or (False, None)."""
    if position["direction"] == "BUY":
        if current_ltp <= position["stop_loss"]:
            return True, "Stop-loss hit"
        if current_ltp >= position["target_price"]:
            return True, "Target hit"
    else:
        if current_ltp >= position["stop_loss"]:
            return True, "Stop-loss hit"
        if current_ltp <= position["target_price"]:
            return True, "Target hit"
    return False, None


def check_time_exit(position):
    """Exit any position held longer than MAX_HOLDING_MINUTES, win or lose."""
    entry_time = datetime.fromisoformat(position["entry_time"])
    held_minutes = (datetime.now(IST) - entry_time).total_seconds() / 60
    if held_minutes >= MAX_HOLDING_MINUTES:
        return True, f"Time exit (held {held_minutes:.0f} min, max {MAX_HOLDING_MINUTES})"
    return False, None


def check_ema_cross_exit(position, candles):
    """Exit if the fast/slow EMA relationship flips against the trade direction."""
    if not EXIT_EMA_CROSS_ENABLED or len(candles) < 21:
        return False, None
    ema9, ema20 = ind.ema(candles, 9), ind.ema(candles, 20)
    if ema9 is None or ema20 is None:
        return False, None
    if position["direction"] == "BUY" and ema9 < ema20:
        return True, f"EMA cross exit (EMA9 {ema9} crossed below EMA20 {ema20})"
    if position["direction"] == "SELL" and ema9 > ema20:
        return True, f"EMA cross exit (EMA9 {ema9} crossed above EMA20 {ema20})"
    return False, None


def check_macd_exit(position, candles):
    """Exit if the MACD histogram flips against the trade direction."""
    if not EXIT_MACD_ENABLED:
        return False, None
    macd_line, signal_line, hist = ind.macd(candles)
    if hist is None:
        return False, None
    if position["direction"] == "BUY" and hist < 0:
        return True, f"MACD exit (histogram turned negative: {round(hist, 2)})"
    if position["direction"] == "SELL" and hist > 0:
        return True, f"MACD exit (histogram turned positive: {round(hist, 2)})"
    return False, None


def check_rsi_exit(position, candles):
    """Exit on an RSI extreme against the trade (overbought while long, oversold while short)."""
    if not EXIT_RSI_ENABLED:
        return False, None
    rsi14 = ind.rsi(candles, 14)
    if rsi14 is None:
        return False, None
    if position["direction"] == "BUY" and rsi14 >= RSI_EXIT_OVERBOUGHT:
        return True, f"RSI exit (overbought at {rsi14})"
    if position["direction"] == "SELL" and rsi14 <= RSI_EXIT_OVERSOLD:
        return True, f"RSI exit (oversold at {rsi14})"
    return False, None


def check_reversal_candle_exit(position, candles):
    """Exit on a strong reversal candle against the trade direction (e.g. a
    strong bearish candle while long)."""
    if not EXIT_REVERSAL_CANDLE_ENABLED or not candles:
        return False, None
    latest = candles[-1]
    direction_label, strength, body_pct = ind.candle_strength(latest)
    if strength not in ("moderate", "strong"):
        return False, None
    if position["direction"] == "BUY" and direction_label == "bearish":
        return True, f"Reversal candle exit ({strength} bearish candle, body {body_pct}%)"
    if position["direction"] == "SELL" and direction_label == "bullish":
        return True, f"Reversal candle exit ({strength} bullish candle, body {body_pct}%)"
    return False, None


def check_atr_exit(position, candles, current_ltp):
    """Exit if price has moved more than ATR_EXIT_MULTIPLIER x ATR against
    entry -- a volatility-adjusted safety net independent of the fixed SL,
    useful if ATR expanded sharply after entry."""
    if not EXIT_ATR_ENABLED:
        return False, None
    atr_val = ind.atr(candles, 14)
    if atr_val is None:
        return False, None
    entry = position["entry_price"]
    adverse_move = (entry - current_ltp) if position["direction"] == "BUY" else (current_ltp - entry)
    if adverse_move >= ATR_EXIT_MULTIPLIER * atr_val:
        return True, f"ATR exit (adverse move {round(adverse_move, 2)} >= {ATR_EXIT_MULTIPLIER}x ATR {round(atr_val, 2)})"
    return False, None


def check_break_even_move(position, current_ltp):
    """Once price has moved BREAK_EVEN_TRIGGER_PCT of the way to target, move
    the stop-loss to entry (locks in a scratch trade, no execution here --
    just returns the new SL if it should move, else None)."""
    if not BREAK_EVEN_ENABLED:
        return None
    progress = _progress_pct(position, current_ltp)
    if progress < BREAK_EVEN_TRIGGER_PCT:
        return None
    entry = position["entry_price"]
    if position["direction"] == "BUY" and position["stop_loss"] < entry:
        return entry
    if position["direction"] == "SELL" and position["stop_loss"] > entry:
        return entry
    return None


def check_partial_profit_booking(position, current_ltp):
    """
    Once price has moved PARTIAL_PROFIT_TRIGGER_PCT of the way to target and
    partial profit hasn't already been booked on this position, signal that
    PARTIAL_PROFIT_BOOK_PCT of the lots should be closed now, letting the
    remainder run toward the full target / trailing stop.
    Returns lots_to_book (int) or 0 if not triggered / already booked.
    """
    if not PARTIAL_PROFIT_ENABLED or position.get("partial_booked"):
        return 0
    progress = _progress_pct(position, current_ltp)
    if progress < PARTIAL_PROFIT_TRIGGER_PCT:
        return 0
    total_lots = position["lots"]
    lots_to_book = max(1, round(total_lots * (PARTIAL_PROFIT_BOOK_PCT / 100)))
    return min(lots_to_book, total_lots)


def evaluate_exit(position, candles, current_ltp):
    """
    Runs all exit checks in priority order and returns the first one that
    fires: (should_exit: bool, reason: str | None). Hard TP/SL and time exit
    take priority over softer signal-based exits.
    """
    for check in (
        lambda: check_scalp_target_exit(position, current_ltp),
        lambda: check_take_profit_stop_loss(position, current_ltp),
        lambda: check_time_exit(position),
        lambda: check_atr_exit(position, candles, current_ltp),
        lambda: check_reversal_candle_exit(position, candles),
        lambda: check_ema_cross_exit(position, candles),
        lambda: check_macd_exit(position, candles),
        lambda: check_rsi_exit(position, candles),
    ):
        should_exit, reason = check()
        if should_exit:
            return True, reason
    return False, None
