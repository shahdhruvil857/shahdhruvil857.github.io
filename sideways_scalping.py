"""
Sideways Scalping — optional mean-reversion strategy.

This module is OFF by default. It is enabled from the dashboard Settings tab
(toggle persisted to .env as SIDEWAYS_SCALPING_ENABLED, see settings_store.py).

Strategy rules (all values are user-configurable from the dashboard):

  Market filter
    - Only trade in sideways markets, defined as ADX < SIDEWAYS_SCALPING_ADX_THRESHOLD.
    - ADX is computed over SIDEWAYS_SCALPING_ADX_LENGTH candles.

  Buy condition (CALL)
    - Price is below VWAP by at least SIDEWAYS_SCALPING_VWAP_DISTANCE points.
    - RSI(SIDEWAYS_SCALPING_RSI_LENGTH) < SIDEWAYS_SCALPING_RSI_BUY_LEVEL.
    - Latest candle is a bullish reversal candle.
    - No existing position on this symbol (caller checks this).

  Sell condition (PUT)
    - Price is above VWAP by at least SIDEWAYS_SCALPING_VWAP_DISTANCE points.
    - RSI > SIDEWAYS_SCALPING_RSI_SELL_LEVEL.
    - Latest candle is a bearish reversal candle.
    - No existing position on this symbol (caller checks this).

  Risk management
    - Target = SIDEWAYS_SCALPING_TARGET_POINTS (in option-premium points, from entry)
    - Stop loss = SIDEWAYS_SCALPING_STOP_LOSS_POINTS (in option-premium points, from entry)
    - One trade at a time per symbol (caller enforces via open_position_<SYMBOL>.json)
    - Max SIDEWAYS_SCALPING_MAX_TRADES_PER_DAY trades per day (this module checks via risk_state)
    - Halts when SIDEWAYS_SCALPING_DAILY_LOSS_LIMIT (₹) is reached (or the global daily-loss
      limit if SIDEWAYS_SCALPING_DAILY_LOSS_LIMIT == 0)

DESIGN NOTES — DO NOT BREAK EXISTING LOGIC
------------------------------------------
- This module returns a `TradeDecision` (the same Pydantic class gemini_engine uses)
  or None. It does NOT place orders, NOT touch capital, NOT call any broker.
- The caller (candle_pipeline.py) treats the returned decision exactly like a
  GEMINI decision: it flows through the same log_decision / evaluate_trade_proposal
  / open_trade_position path, so all existing alerts, audit logs, risk management,
  multi-target ladder, exit engine, and dashboard cards continue to work.
- When SIDEWAYS_SCALPING_ENABLED is False (the default), this module is never
  imported by the candle pipeline at all — see the gate in candle_pipeline.py.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel
from typing import List

# Local imports
import indicators as ind
from config import (
    SIDEWAYS_SCALPING_ADX_LENGTH,
    SIDEWAYS_SCALPING_ADX_THRESHOLD,
    SIDEWAYS_SCALPING_VWAP_DISTANCE,
    SIDEWAYS_SCALPING_RSI_LENGTH,
    SIDEWAYS_SCALPING_RSI_BUY_LEVEL,
    SIDEWAYS_SCALPING_RSI_SELL_LEVEL,
    # Risk Management
    SIDEWAYS_SCALPING_MAX_TRADES_PER_DAY,
    SIDEWAYS_SCALPING_DAILY_LOSS_LIMIT,
    MAX_DAILY_LOSS_PCT,
)
from risk_management import risk_state
from capital_manager import get_current_capital


# ----------------------------------------------------------------------
# TradeDecision — same shape as gemini_engine.TradeDecision.
# Duplicated locally so this module stays independent of gemini_engine
# (avoids a hard import of google.genai when the user only wants the
# local strategy). The candle_pipeline uses duck-typing on these fields.
# ----------------------------------------------------------------------
class TradeDecision(BaseModel):
    decision: str                      # BUY, SELL, WAIT, EXIT
    confidence_score: float            # 0-100
    market_regime: str
    strategy_used: str
    reasons: List[str]
    selected_strike: Optional[float] = None
    option_type: Optional[str] = None  # CALL or PUT
    entry_price: Optional[float] = None
    stop_loss: Optional[float] = None
    target_price: Optional[float] = None
    target_price_1: Optional[float] = None
    target_price_2: Optional[float] = None
    target_price_3: Optional[float] = None
    risk_reward_ratio: Optional[float] = None
    exit_conditions: List[str] = []


# ----------------------------------------------------------------------
# Candle-pattern helpers — bullish/bearish reversal confirmation.
# A "bullish reversal candle" here = prior candle was bearish (close < open)
# AND latest candle is bullish (close > open) AND latest close is in the
# upper half of its range (i.e. buyers pushed price back up — not just a doji).
# A "bearish reversal candle" = prior was bullish AND latest is bearish AND
# latest close is in the lower half of its range.
# ----------------------------------------------------------------------
def _is_bullish_reversal(candles) -> bool:
    if len(candles) < 2:
        return False
    prev, last = candles[-2], candles[-1]
    if prev["close"] >= prev["open"]:
        return False  # prior wasn't bearish
    if last["close"] <= last["open"]:
        return False  # latest isn't bullish
    rng = last["high"] - last["low"]
    if rng <= 0:
        return False
    # Close in the upper half of the candle's range → buyers in control
    return (last["close"] - last["low"]) > (rng / 2)


def _is_bearish_reversal(candles) -> bool:
    if len(candles) < 2:
        return False
    prev, last = candles[-2], candles[-1]
    if prev["close"] <= prev["open"]:
        return False  # prior wasn't bullish
    if last["close"] >= last["open"]:
        return False  # latest isn't bearish
    rng = last["high"] - last["low"]
    if rng <= 0:
        return False
    # Close in the lower half of the candle's range → sellers in control
    return (last["high"] - last["close"]) > (rng / 2)


# ----------------------------------------------------------------------
# Sideways-market filter: ADX below threshold = no/weak trend = sideways.
# ----------------------------------------------------------------------
def _is_sideways(candles) -> tuple[bool, Optional[float]]:
    adx_val = ind.adx(candles, SIDEWAYS_SCALPING_ADX_LENGTH)
    if adx_val is None:
        return False, None
    return adx_val < SIDEWAYS_SCALPING_ADX_THRESHOLD, round(adx_val, 2)


# ----------------------------------------------------------------------
# Daily limits — independent of (but compatible with) risk_management.
# The global risk_management.MAX_TRADES_PER_DAY / MAX_DAILY_LOSS_PCT still
# applies to ALL trades (the existing evaluate_trade_proposal runs after
# this module returns a decision, and will reject anything beyond those
# caps). The caps below are an additional, strategy-specific ceiling so
# the user can keep Sideways Scalping on a tighter leash than the rest.
# ----------------------------------------------------------------------
def _sideways_daily_limits_ok() -> tuple[bool, str]:
    risk_state.reset_if_new_day()

    # 0 or a negative value means unlimited trade count. The strategy still
    # requires every setup to pass its normal quality/technical conditions.
    if SIDEWAYS_SCALPING_MAX_TRADES_PER_DAY > 0 and risk_state.trades_today >= SIDEWAYS_SCALPING_MAX_TRADES_PER_DAY:
        return False, (f"Sideways Scalping: max trades per day reached "
                       f"({risk_state.trades_today}/{SIDEWAYS_SCALPING_MAX_TRADES_PER_DAY}).")

    # Daily loss limit — strategy-specific ₹ amount. 0 means fall back to the
    # global MAX_DAILY_LOSS_PCT% of current capital.
    if SIDEWAYS_SCALPING_DAILY_LOSS_LIMIT > 0:
        limit = SIDEWAYS_SCALPING_DAILY_LOSS_LIMIT
    else:
        limit = round(get_current_capital() * MAX_DAILY_LOSS_PCT / 100, 2)

    if risk_state.realized_pnl_today <= -limit:
        return False, (f"Sideways Scalping: daily loss limit hit "
                       f"(₹{-risk_state.realized_pnl_today:.2f} lost, limit ₹{limit:.2f}). "
                       f"Trading halted for today.")
    return True, "OK"


# ----------------------------------------------------------------------
# Strike selection — pick the nearest ATM strike of the requested type
# (CALL for a BUY setup, PUT for a SELL setup). The caller already has the
# full option chain in `summary`, so we just look it up there.
# ----------------------------------------------------------------------
def _select_nearest_atm_strike(option_chain, spot, option_type) -> tuple[Optional[float], Optional[dict], Optional[float]]:
    """Returns (strike, option_data, ltp) for the nearest-to-spot strike of the
    requested type. option_data is the 'call' or 'put' sub-dict (has ltp, oi,
    bid, ask) so the caller can run the existing liquidity check on it."""
    if not option_chain or "strikes" not in option_chain or spot is None:
        return None, None, None
    side_key = "call" if option_type == "CALL" else "put"
    best = None
    for s in option_chain["strikes"]:
        side = s.get(side_key) or {}
        if not side.get("ltp"):
            continue
        distance = abs(s["strike"] - spot)
        if best is None or distance < best[0]:
            best = (distance, s["strike"], side, side["ltp"])
    if best is None:
        return None, None, None
    return best[1], best[2], best[3]


# ----------------------------------------------------------------------
# Public entry point.
#
# Returns:
#   - A TradeDecision (decision=BUY or SELL) when the strategy fires.
#   - A TradeDecision (decision=WAIT) with reasons when the strategy is
#     active but no setup is present this candle. (Caller logs this like any
#     other WAIT, so the audit trail stays complete and consistent.)
#   - None when the strategy is not enabled (caller checks first, but we
#     double-check here for safety).
#
# When `return_diagnostic=True` is passed, returns a TUPLE
#   (TradeDecision, list[dict])
# where the second element is a structured gate-by-gate diagnostic in the
# canonical entry_diagnostic.py shape. The caller (candle_pipeline) uses
# this to print the structured "ADX: PASS / VWAP: FAIL / ..." block.
# ----------------------------------------------------------------------
def evaluate(summary: dict, candles: list, position_open: bool,
             return_diagnostic: bool = False):
    """
    Run the Sideways Scalping strategy on the latest closed candle.

    Parameters
    ----------
    summary : dict
        The market summary built by candle_pipeline.InstrumentPipeline.
        Must contain `instrument`, `option_chain` (with `spot_price` and
        `strikes`), and optionally `indicators`.
    candles : list[dict]
        The candle series for this instrument (open/high/low/close/volume).
    position_open : bool
        True if a position is already open on this symbol. The strategy
        requires "no existing position" so callers should not even call
        this when position_open is True — but we double-check inside for
        safety.
    return_diagnostic : bool
        When True, returns (TradeDecision, list[dict]) where the second
        element is the structured gate diagnostic. When False (default,
        backward-compatible), returns just the TradeDecision.

    Returns
    -------
    TradeDecision or (TradeDecision, list[dict]) or None
    """
    from config import SIDEWAYS_SCALPING_ENABLED
    if not SIDEWAYS_SCALPING_ENABLED:
        return (None, []) if return_diagnostic else None
    if position_open:
        return (None, []) if return_diagnostic else None

    # Helper to wrap a return value with/without the diagnostic list.
    def _wrap(decision, diagnostic):
        return (decision, diagnostic) if return_diagnostic else decision

    symbol = summary.get("instrument", "?")
    option_chain = summary.get("option_chain") or {}
    spot = option_chain.get("spot_price")
    last_close = candles[-1]["close"] if candles else None

    # --- 1. Sideways-market filter (ADX) ---
    sideways, adx_val = _is_sideways(candles)
    adx_gate = {
        "name": "ADX",
        "status": "PASS" if sideways else "FAIL",
        "detail": (f"{adx_val} < {SIDEWAYS_SCALPING_ADX_THRESHOLD}, sideways OK"
                   if sideways else
                   f"{adx_val} >= {SIDEWAYS_SCALPING_ADX_THRESHOLD}, trending -- SS stays flat"),
    }
    if not sideways:
        diag = [adx_gate,
                {"name": "VWAP", "status": "N/A", "detail": "skipped (ADX failed)"},
                {"name": "RSI", "status": "N/A", "detail": "skipped (ADX failed)"},
                {"name": "Reversal", "status": "N/A", "detail": "skipped (ADX failed)"},
                {"name": "Final", "status": "WAIT", "detail": "market trending, SS stays flat"}]
        return _wrap(TradeDecision(
            decision="WAIT", confidence_score=0.0,
            market_regime=f"ADX={adx_val} (trending, not sideways)",
            strategy_used="Sideways Scalping",
            reasons=[f"ADX={adx_val} >= {SIDEWAYS_SCALPING_ADX_THRESHOLD} → market trending, "
                     f"Sideways Scalping stays flat."],
        ), diag)

    if not candles or len(candles) < max(SIDEWAYS_SCALPING_ADX_LENGTH * 2,
                                         SIDEWAYS_SCALPING_RSI_LENGTH + 1, 5):
        diag = [adx_gate,
                {"name": "VWAP", "status": "SKIP", "detail": "insufficient history"},
                {"name": "RSI", "status": "SKIP", "detail": "insufficient history"},
                {"name": "Reversal", "status": "SKIP", "detail": "insufficient history"},
                {"name": "Final", "status": "WAIT", "detail": "not enough candle history"}]
        return _wrap(TradeDecision(
            decision="WAIT", confidence_score=0.0,
            market_regime="Insufficient history",
            strategy_used="Sideways Scalping",
            reasons=["Not enough candle history yet for Sideways Scalping."],
        ), diag)

    # --- 2. Daily limits ---
    limits_ok, limits_reason = _sideways_daily_limits_ok()
    if not limits_ok:
        diag = [adx_gate,
                {"name": "VWAP", "status": "N/A", "detail": "skipped (daily limit)"},
                {"name": "RSI", "status": "N/A", "detail": "skipped (daily limit)"},
                {"name": "Reversal", "status": "N/A", "detail": "skipped (daily limit)"},
                {"name": "Final", "status": "WAIT", "detail": limits_reason}]
        return _wrap(TradeDecision(
            decision="WAIT", confidence_score=0.0,
            market_regime="Sideways",
            strategy_used="Sideways Scalping",
            reasons=[limits_reason],
        ), diag)

    # --- 3. VWAP + RSI ---
    # Real vwap() returns None on index instruments (NIFTY/BANKNIFTY/SENSEX --
    # Upstox index candles always carry volume=0, so it can never compute).
    # Fall back to the volume-agnostic session_price_reference() so this
    # strategy is actually usable on indices, not permanently stuck on WAIT.
    vwap_val = ind.vwap(candles)
    used_proxy = False
    if vwap_val is None:
        vwap_val = ind.session_price_reference(candles)
        used_proxy = True
    rsi_val = ind.rsi(candles, SIDEWAYS_SCALPING_RSI_LENGTH)

    if vwap_val is None or rsi_val is None:
        diag = [adx_gate,
                {"name": "VWAP", "status": "SKIP", "detail": "not computable"},
                {"name": "RSI", "status": "SKIP", "detail": "not computable"},
                {"name": "Reversal", "status": "N/A", "detail": "skipped (VWAP/RSI missing)"},
                {"name": "Final", "status": "WAIT", "detail": "VWAP or RSI not computable yet"}]
        return _wrap(TradeDecision(
            decision="WAIT", confidence_score=0.0,
            market_regime="Sideways",
            strategy_used="Sideways Scalping",
            reasons=["RSI not computable yet (not enough candle history)."],
        ), diag)

    vwap_label = "VWAP*" if used_proxy else "VWAP"  # * = session avg-price proxy, not real volume-weighted VWAP
    vwap_distance = last_close - vwap_val  # +ve = price above VWAP(*), -ve = below

    # --- 4. Detect buy / sell setups ---
    # HIGH-CONFIDENCE ENTRY RULE: reversal candle + VWAP confirmation + RSI
    # confirmation must ALL agree. This intentionally keeps Sideways Scalping
    # selective; it never manufactures a trade to chase the daily target.
    # If even one confirmation is missing, this strategy returns WAIT.
    # All existing ADX, liquidity, risk, target and trailing-SL controls remain.

    bullish_reversal = _is_bullish_reversal(candles)
    bearish_reversal = _is_bearish_reversal(candles)

    vwap_buy_met = vwap_distance <= -SIDEWAYS_SCALPING_VWAP_DISTANCE
    vwap_sell_met = vwap_distance >= SIDEWAYS_SCALPING_VWAP_DISTANCE
    rsi_buy_met = rsi_val < SIDEWAYS_SCALPING_RSI_BUY_LEVEL
    rsi_sell_met = rsi_val > SIDEWAYS_SCALPING_RSI_SELL_LEVEL

    # Build per-gate PASS/FAIL for the diagnostic.
    vwap_gate = {
        "name": "VWAP",
        "status": "PASS" if (vwap_buy_met or vwap_sell_met) else "FAIL",
        "detail": (f"distance={round(vwap_distance, 2)}, need ±{SIDEWAYS_SCALPING_VWAP_DISTANCE}"
                   + (" [*session avg proxy]" if used_proxy else "")),
    }
    rsi_gate = {
        "name": "RSI",
        "status": "PASS" if (rsi_buy_met or rsi_sell_met) else "FAIL",
        "detail": f"rsi={round(rsi_val, 2)} (buy<{SIDEWAYS_SCALPING_RSI_BUY_LEVEL} / sell>{SIDEWAYS_SCALPING_RSI_SELL_LEVEL})",
    }
    reversal_gate = {
        "name": "Reversal",
        "status": "PASS" if (bullish_reversal or bearish_reversal) else "FAIL",
        "detail": ("bullish ✓" if bullish_reversal else
                   "bearish ✓" if bearish_reversal else "none ✗"),
    }

    # HIGH-CONFIDENCE entry: reversal + BOTH independent confirmations.
    # We deliberately do not relax this rule to manufacture trades for the
    # daily target. If the setup is not fully aligned, WAIT.
    buy_setup = bullish_reversal and vwap_buy_met and rsi_buy_met
    sell_setup = bearish_reversal and vwap_sell_met and rsi_sell_met

    if not (buy_setup or sell_setup):
        # Build a precise WAIT reason -- list which sub-conditions failed so
        # the user can see exactly why no trade fired this candle.
        reasons = [
            f"ADX={adx_val} (sideways OK)",
            f"close={last_close} {vwap_label}={round(vwap_val, 2)} "
            f"distance={round(vwap_distance, 2)} (need ±{SIDEWAYS_SCALPING_VWAP_DISTANCE})"
            + (" [*session avg-price proxy — index candles carry no real volume, so true VWAP can't compute]"
               if used_proxy else ""),
            f"RSI({SIDEWAYS_SCALPING_RSI_LENGTH})={round(rsi_val, 2)} "
            f"(buy<{SIDEWAYS_SCALPING_RSI_BUY_LEVEL} / sell>{SIDEWAYS_SCALPING_RSI_SELL_LEVEL})",
            f"Reversal candle: {'bullish ✓' if bullish_reversal else 'bearish ✓' if bearish_reversal else 'none ✗'}",
            f"Entry rule: reversal AND VWAP AND RSI — "
            f"reversal={'✓' if (bullish_reversal or bearish_reversal) else '✗'}, "
            f"VWAP={'✓' if (vwap_buy_met or vwap_sell_met) else '✗'}, "
            f"RSI={'✓' if (rsi_buy_met or rsi_sell_met) else '✗'}",
        ]
        # Identify the blocker for the diagnostic's "Blocked by" line.
        if not (bullish_reversal or bearish_reversal):
            blocker = "Reversal candle"
        elif not ((vwap_buy_met and rsi_buy_met) or (vwap_sell_met and rsi_sell_met)):
            blocker = "VWAP + RSI are not both confirmed in the same direction"
        else:
            blocker = "Reversal + VWAP + RSI not aligned"
        diag = [adx_gate, vwap_gate, rsi_gate, reversal_gate,
                {"name": "Final", "status": "WAIT", "detail": f"blocked by {blocker}"}]
        return _wrap(TradeDecision(
            decision="WAIT", confidence_score=0.0,
            market_regime="Sideways",
            strategy_used="Sideways Scalping",
            reasons=reasons,
        ), diag)

    # --- 5. Build the BUY/SELL decision ---
    option_type = "CALL" if buy_setup else "PUT"
    direction = "BUY"  # Both setups BUY an option (CALL or PUT) — this matches
                       # how GEMINI BUY/SELL maps to CALL/PUT in the rest of
                       # the pipeline (paper_trading.open_trade_position uses
                       # decision.decision as the order direction, and
                       # decision.option_type as CALL/PUT). So a SELL setup
                       # here is implemented as BUY a PUT option, which keeps
                       # order direction = "BUY" — consistent with the rest
                       # of the codebase. The trade direction field stored on
                       # the position will be "BUY".

    strike, option_data, ltp = _select_nearest_atm_strike(option_chain, spot, option_type)
    if strike is None or ltp is None:
        diag = [adx_gate, vwap_gate, rsi_gate, reversal_gate,
                {"name": "Final", "status": "WAIT",
                 "detail": "could not find tradeable ATM strike in option chain"}]
        return _wrap(TradeDecision(
            decision="WAIT", confidence_score=0.0,
            market_regime="Sideways",
            strategy_used="Sideways Scalping",
            reasons=["Sideways Scalping: could not find a tradeable ATM strike in the option chain."],
        ), diag)

    entry_price = round(ltp, 2)
    # Strategy-owned exit plan. Actual SL/T1/T2/T3 are calculated centrally
    # by dynamic_targets.py from live option/market conditions. They are not
    # user-editable. These placeholders only keep the decision schema valid
    # before candle_pipeline applies the central strategy levels.
    stop_loss = round(entry_price * 0.90, 2)
    target_price = round(entry_price * 1.10, 2)
    rr = 1.0

    setup_label = "BUY CALL (price below VWAP*, oversold, bullish reversal)" if buy_setup \
                  else "BUY PUT (price above VWAP*, overbought, bearish reversal)"

    # Identify which confirmation(s) fired for the BUY/SELL reason text.
    confirmations = []
    if buy_setup:
        if vwap_buy_met:
            confirmations.append(f"price {round(vwap_distance, 2)} below {vwap_label}")
        if rsi_buy_met:
            confirmations.append(f"RSI {round(rsi_val, 2)} < {SIDEWAYS_SCALPING_RSI_BUY_LEVEL}")
    else:
        if vwap_sell_met:
            confirmations.append(f"price {round(vwap_distance, 2)} above {vwap_label}")
        if rsi_sell_met:
            confirmations.append(f"RSI {round(rsi_val, 2)} > {SIDEWAYS_SCALPING_RSI_SELL_LEVEL}")
    confirmations_str = " + ".join(confirmations) if confirmations else "no confirmation"

    reasons = [
        f"Sideways market: ADX({SIDEWAYS_SCALPING_ADX_LENGTH})={adx_val} < {SIDEWAYS_SCALPING_ADX_THRESHOLD}",
        f"{vwap_label} distance = {round(vwap_distance, 2)} (threshold ±{SIDEWAYS_SCALPING_VWAP_DISTANCE})"
        + (" [*session avg-price proxy, not volume-weighted VWAP]" if used_proxy else ""),
        f"RSI({SIDEWAYS_SCALPING_RSI_LENGTH}) = {round(rsi_val, 2)} "
        f"({'< ' + str(SIDEWAYS_SCALPING_RSI_BUY_LEVEL) if buy_setup else '> ' + str(SIDEWAYS_SCALPING_RSI_SELL_LEVEL)})",
        f"Reversal candle confirmed ({'bullish' if buy_setup else 'bearish'})",
        f"Confirmations: {confirmations_str}",
        f"Selected strike: {int(strike)}{option_type[0]}E @ ₹{entry_price} (spot={spot})",
        "Strategy exit levels: SL/T1/T2/T3 are generated centrally from live market/option data.",
        "T1/T2 ratchet the protected strategy SL; T3 is the final hard target exit.",
    ]

    # Diagnostic for a BUY/SELL: all 4 strategy gates PASS, Final = PASS
    # (the final risk-management gate will be evaluated by the caller via
    # evaluate_trade_proposal; that result gets merged in separately).
    diag = [adx_gate, vwap_gate, rsi_gate, reversal_gate,
            {"name": "Final", "status": "PASS",
             "detail": f"SS {direction} {option_type} -- risk check pending"}]

    decision = TradeDecision(
        decision=direction,
        confidence_score=90.0,   # fixed confidence — strategy is rule-based but
                                 # deliberately high-confidence. 90 clears
                                 # the 85 confidence floor and still passes through the
                                 # R:R / liquidity / sizing checks on top.
        market_regime=f"Sideways (ADX={adx_val})",
        strategy_used=f"Sideways Scalping — {setup_label}",
        reasons=reasons,
        selected_strike=strike,
        option_type=option_type,
        entry_price=entry_price,
        stop_loss=stop_loss,
        target_price=target_price,
        risk_reward_ratio=rr,
        exit_conditions=[
            "Strategy-generated T1/T2/T3 levels are calculated from live market/option data.",
            "T1/T2 ratchet the protected strategy stop-loss; they do not close the trade.",
            "T3 is the final strategy target and closes the full open position.",
            "The strategy-generated stop-loss closes the position when hit.",
        ],
    )
    return _wrap(decision, diag)