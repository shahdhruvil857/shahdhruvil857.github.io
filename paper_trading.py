"""
Trade execution + lifecycle tracking. Works in both modes:

  TRADING_MODE == "PAPER" (default): fully simulated, no real orders.
  TRADING_MODE == "LIVE": places REAL orders via broker.py.

Either way, this module handles the shared bookkeeping: risk state, capital
updates, and trade_history.csv -- so switching modes doesn't change how
trades are logged or reported.

Multi-instrument: NIFTY / BANKNIFTY / SENSEX each get their own
open_position_<SYMBOL>.json, so up to 3 positions can be open simultaneously.
"""

import csv
import json
import logging
import os
import random
import uuid
from datetime import datetime, timezone, timedelta

import bot_process_manager
from risk_management import risk_state, check_daily_target_or_loss_hit
from capital_manager import get_current_capital, update_capital
from config import (
    BROKER_NAME, DECISIONS_LOG, TRADE_HISTORY_CSV, TRADING_MODE,
    CHARGES_PER_LOT, SLIPPAGE_PCT, TRAILING_SL_ENABLED,
    TRAILING_SL_ACTIVATION_PCT, TRAILING_SL_TRAIL_PCT, TRAILING_SL_MIN_STEP_POINTS,
    MULTI_TARGET_ENABLED, TARGET_BOOK_FRACTIONS, QUIET_MODE,
    LIVE_USE_GTT, GTT_ENTRY_CONFIRM_TIMEOUT_SECONDS,
    IST,
)
import exit_engine
from charges import compute_option_trade_charges
import trade_logger
from learning_memory import attach_trade, record_trade_outcome
from ntfy_notifier import notify_trade_entry, notify_trade_exit, notify_order_rejected, notify_trading_halt
from profit_recovery import record_closed_trade, current_recovery_profit

logger = logging.getLogger(__name__)

TRADE_HISTORY_HEADERS = ["Date", "Symbol", "Entry", "Exit", "Lots", "P&L", "Capital"]


def _open_position_file(symbol: str) -> str:
    return f"open_position_{symbol}.json"


def _simulate_fill(price: float, direction: str) -> float:
    """Applies simulated slippage to a paper fill: worse than LTP by SLIPPAGE_PCT,
    in the direction that disadvantages the trader (as real fills usually do)."""
    slip = price * (SLIPPAGE_PCT / 100)
    return round(price + slip if direction == "BUY" else price - slip, 2)


def option_type_to_ce_pe(option_type):
    """The ONLY place that should ever translate CALL/PUT -> CE/PE. Never
    infer CE/PE from the BUY/SELL decision text -- some strategies (e.g.
    Sideways Scalping) always log decision="BUY" even when the option
    bought is a PUT, so the decision text is not a reliable CE/PE signal."""
    if option_type == "CALL":
        return "CE"
    if option_type == "PUT":
        return "PE"
    return None


def build_option_instrument(instrument, strike, option_type):
    """e.g. ('BANKNIFTY', 58000.0, 'CALL') -> 'BANKNIFTY 58000 CE'. Returns
    None if either strike or option_type is missing (e.g. a WAIT decision
    with no option selected yet)."""
    ce_pe = option_type_to_ce_pe(option_type)
    if not instrument or strike is None or not ce_pe:
        return None
    strike_display = int(strike) if float(strike).is_integer() else strike
    return f"{instrument} {strike_display} {ce_pe}"


def log_decision(decision, summary, score_result=None, source="GEMINI"):
    """Append every decision (WAIT included) to the JSONL audit log AND the
    flattened decision_log.csv / wait_log.csv (see trade_logger.py). Works
    for both GEMINI decisions and local-scoring-engine fallback decisions --
    pass source="LOCAL_SCORE" for the latter so reports can tell them apart.

    Explicit option pipeline: market_direction -> option_type (CALL/PUT) was
    already resolved upstream by the strategy itself (GEMINI's structured
    output field, or sideways_scalping's explicit CALL/PUT selection) -- this
    function's only job is to carry that through faithfully to CE/PE + the
    exact option contract string. It NEVER re-derives option_type from
    decision.decision (BUY/SELL), because that text is an action label, not
    a reliable CE/PE signal (see sideways_scalping.py: SS always logs "BUY"
    even when the option bought is a PUT)."""
    instrument = summary.get("instrument")
    expiry = summary["option_chain"].get("expiry") if summary.get("option_chain") else None
    option_instrument = build_option_instrument(instrument, decision.selected_strike, decision.option_type)

    record = {
        "timestamp": datetime.now(IST).isoformat(),
        "instrument": instrument,
        "decision": decision.decision,
        "confidence_score": decision.confidence_score,
        "market_regime": decision.market_regime,
        "strategy_used": decision.strategy_used,
        "reasons": decision.reasons,
        "selected_strike": decision.selected_strike,
        "option_type": decision.option_type,
        "expiry": expiry,
        "option_instrument": option_instrument,
        "entry_price": decision.entry_price,
        "stop_loss": decision.stop_loss,
        "target_price": decision.target_price,
        "spot_price": summary["option_chain"].get("spot_price") if summary.get("option_chain") else None,
        "source": source,
    }
    with open(DECISIONS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, default=str) + "\n")

    price = record["spot_price"] if record["entry_price"] is None else record["entry_price"]
    rr = decision.risk_reward_ratio if getattr(decision, "risk_reward_ratio", None) else None

    trade_logger.log_decision_row(
        instrument=record["instrument"], decision=decision.decision, confidence=decision.confidence_score,
        price=price, reason=decision.reasons, score_result=score_result, risk_reward=rr, source=source,
        option_type=decision.option_type, strike=decision.selected_strike, expiry=expiry,
        option_instrument=option_instrument, entry_premium=decision.entry_price,
        sl_premium=decision.stop_loss, target_premium=decision.target_price,
    )

    if decision.decision == "WAIT":
        failed = score_result.failed_indicators if score_result else []
        passed = score_result.passed_indicators if score_result else []
        trade_logger.log_wait(record["instrument"], price, decision.confidence_score,
                               decision.reasons, failed_indicators=failed, passed_indicators=passed)
        return None

    # ---- Signal Journal: one row per BUY/SELL signal, created the instant it
    # fires -- see trade_logger.py for the full SIGNAL -> BOUGHT/NOT_BOUGHT ->
    # CLOSED lifecycle this feeds. The returned signal_id is threaded through
    # by the caller (candle_pipeline.py) to open_trade_position/
    # notify_order_skipped so this exact row gets updated in place, never a
    # second, disconnected row. ----
    if decision.decision in ("BUY", "SELL"):
        return trade_logger.log_signal(
            instrument=record["instrument"], decision_label=decision.decision,
            option_type=decision.option_type, strike=decision.selected_strike, expiry=expiry,
            option_instrument=option_instrument, confidence=decision.confidence_score, source=source,
            entry_premium=decision.entry_price, sl=decision.stop_loss, target=decision.target_price,
        )
    return None


def get_open_position(symbol: str):
    path = _open_position_file(symbol)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def reconcile_open_positions(symbols: list[str]):
    """
    Call once at bot startup. If an open_position_<SYMBOL>.json survived a
    restart, log/print it clearly so you're never silently unaware of an
    open position. In LIVE mode, also cross-check against the broker's order
    status for that order_id.
    """
    for symbol in symbols:
        position = get_open_position(symbol)
        if position is None:
            continue

        logger.warning("[%s] RECONCILED: open position found on startup (order_id=%s, entry=%s).",
                        symbol, position.get("order_id"), position.get("entry_price"))
        print(f"⚠️  [{symbol}] Resuming with an OPEN position from before restart: "
              f"{position['direction']} {position['strike']} {position['option_type']} "
              f"@ {position['entry_price']} (Order: {position['order_id']})")

        # Sanity-check SL/target are on the correct side of entry. A position
        # saved with an inverted structure (e.g. stop_loss above target on a
        # BUY -- this is what happened on 2026-08-11) can never exit cleanly:
        # check_take_profit_stop_loss() checks stop_loss BEFORE target, so an
        # inverted SL either fires immediately and misreports a win as a
        # "stop-loss hit", or -- if current_ltp never dips below the bad SL --
        # the position can sit open indefinitely. Flag it loudly rather than
        # let it trade blind; this does NOT auto-close the position (that's a
        # real fill/order decision this code won't make for you), it only
        # stops silently pretending everything is fine.
        entry = position.get("entry_price")
        sl = position.get("stop_loss")
        target = position.get("target_price")
        direction = position.get("direction")
        if None not in (entry, sl, target, direction):
            valid = (sl < entry < target) if direction == "BUY" else (target < entry < sl)
            if not valid:
                logger.error("[%s] RECONCILED position has an INVALID SL/target structure: "
                             "direction=%s entry=%s stop_loss=%s target=%s -- this position cannot "
                             "exit correctly as-is.", symbol, direction, entry, sl, target)
                print(f"   🛑 [{symbol}] WARNING: stop_loss ({sl}) and target ({target}) are on the "
                      f"wrong side of entry ({entry}) for a {direction} position. This will misfire "
                      f"or never trigger. Fix open_position_{symbol}.json manually (or close the "
                      f"position in your Upstox app) before relying on this bot to exit it.")

        if TRADING_MODE == "LIVE":
            import broker
            status = broker.get_order_status(position["order_id"])
            if status is None:
                logger.error("[%s] Could not verify LIVE order status on reconcile -- check manually!", symbol)
                print(f"   ⚠️  Could not verify this order with the broker -- CHECK YOUR UPSTOX APP MANUALLY.")
            else:
                print(f"   Broker status check: {status}")


def open_trade_position(symbol: str, decision, sizing, expiry: str = None, underlying_instrument_key: str = None,
                         signal_id: str = None, learning_case_id: str = None):
    """
    Opens a position -- real order via broker.py if TRADING_MODE == "LIVE",
    otherwise a simulated fill with slippage. Either way: persists the open
    position and updates risk state.
    underlying_instrument_key is REQUIRED when TRADING_MODE == "LIVE" (e.g.
    "NSE_INDEX|Nifty 50") so broker.py can resolve the specific option contract.
    signal_id, if given (from log_decision's return value), links this trade
    back to the exact Signal Journal row that triggered it -- see
    trade_logger.mark_signal_bought / mark_signal_closed.
    """
    # Opening positions are BUY-only. SELL orders remain valid only for exits
    # through broker.place_exit_order(); never use SELL to open a new option trade.
    if getattr(decision, "decision", None) == "SELL":
        logger.warning("[%s] SELL entry blocked by BUY-only policy.", symbol)
        print(f"   [{symbol}] SELL ENTRY BLOCKED: BUY-only option entries are enabled.")
        return None

    capital_before = get_current_capital()
    quantity = sizing["lots"] * sizing["lot_size"]
    entry_price = decision.entry_price
    order_id = None
    gtt_id = None
    target_price_1 = getattr(decision, "target_price_1", None)
    target_price_2 = getattr(decision, "target_price_2", None)
    target_price_3 = getattr(decision, "target_price_3", None)

    # Validate the user's two-target capital ladder BEFORE any live/GTT order is sent.
    direction = decision.decision
    if MULTI_TARGET_ENABLED:
        if None in (target_price_1, target_price_2, decision.stop_loss):
            logger.error("[%s] Dynamic T1/T2 target ladder missing -- trade aborted before order placement.", symbol)
            print(f"   [{symbol}] TRADE ABORTED: dynamic SL/T1/T2 were not calculated.")
            return None
        valid = (
            decision.stop_loss < entry_price < target_price_1 < target_price_2
            if direction == "BUY" else
            target_price_2 < target_price_1 < entry_price < decision.stop_loss
        )
        if not valid:
            logger.error("[%s] Dynamic target ladder invalid -- no live order sent.", symbol)
            print(f"   [{symbol}] TRADE ABORTED: invalid dynamic SL/T1/T2/T3 ordering.")
            return None

    if TRADING_MODE == "LIVE":
        import broker
        contract = broker.find_option_instrument_key(
            underlying_instrument_key, expiry, decision.selected_strike, decision.option_type
        )
        if contract is None:
            logger.error("[%s] LIVE trade aborted -- could not resolve option instrument_key.", symbol)
            print(f"   [{symbol}] LIVE trade ABORTED: could not resolve option contract. No order placed.")
            return None
        if LIVE_USE_GTT:
            # Upstox GTT supports ENTRY + TARGET + STOPLOSS in one MULTIPLE
            # order. T2 is the final broker-side target; the local engine moves
            # SL to T1 once 80% of the T2 path is reached.
            gtt_result = broker.place_gtt_order(
                contract["instrument_key"],
                decision.decision,
                quantity,
                entry_price=entry_price,
                stop_loss=decision.stop_loss,
                target_price=target_price_2,
                entry_trigger_type="IMMEDIATE",
            )
            if gtt_result is None:
                logger.error("[%s] LIVE GTT placement FAILED -- no order placed.", symbol)
                print(f"   [{symbol}] ⚠️ LIVE GTT PLACEMENT FAILED. No order was placed.")
                return None

            gtt_id = gtt_result["gtt_order_id"]
            confirmation = broker.wait_for_gtt_entry(
                gtt_id, timeout_seconds=GTT_ENTRY_CONFIRM_TIMEOUT_SECONDS
            )
            if not confirmation.get("filled"):
                reason = confirmation.get("reason") or "entry not confirmed"
                logger.error("[%s] LIVE GTT entry not confirmed: %s", symbol, reason)
                print(f"   [{symbol}] ⚠️ LIVE GTT ENTRY NOT CONFIRMED: {reason}")
                return None
            order_id = confirmation.get("order_id")
            if confirmation.get("fill_price"):
                entry_price = round(float(confirmation["fill_price"]), 2)
                print(f"   [{symbol}] LIVE GTT entry filled @ ₹{entry_price} | GTT={gtt_id}")
        else:
            result = broker.place_order(contract["instrument_key"], decision.decision, quantity)
            if result is None:
                logger.error("[%s] LIVE order placement FAILED -- no position opened.", symbol)
                print(f"   [{symbol}] LIVE ORDER PLACEMENT FAILED. No position opened. Check logs/broker response.")
                return None
            order_id = result["order_id"]
    else:
        entry_price = _simulate_fill(entry_price, decision.decision)
        order_id = f"PAPER-{symbol}-{uuid.uuid4().hex[:8].upper()}"

    trade_id = f"TRD-{symbol}-{uuid.uuid4().hex[:8].upper()}"

    direction = decision.decision  # BUY or SELL
    # ---- Two-target capital ladder --------------------------------------
    # T1 = 70% of the 4% T2 objective. At 80% of the T2 path, SL moves to T1.
    # T2 is the final full-position exit.
    final_target = target_price_2 if MULTI_TARGET_ENABLED else decision.target_price

    position = {
        "trade_id": trade_id,
        "order_id": order_id,
        "gtt_order_id": gtt_id,
        "entry_time": datetime.now(IST).isoformat(),
        "strategy": decision.strategy_used,
        "strike": decision.selected_strike,
        "option_type": decision.option_type,
        "direction": direction,  # BUY or SELL
        "entry_price": entry_price,
        "stop_loss": decision.stop_loss,
        "original_stop_loss": decision.stop_loss,
        "target_price": final_target,
        "target_price_1": target_price_1,
        "target_price_2": target_price_2,
        "target_price_3": target_price_3,
        "targets_hit": [False, False],
        "pre_t2_lock_price": None,
        "pre_t2_lock_active": False,
        "confidence": getattr(decision, "confidence_score", None),
        "entry_reason": "; ".join(decision.reasons) if getattr(decision, "reasons", None) else "",
        "expiry": expiry,
        "lots": sizing["lots"],
        "original_lots": sizing["lots"],
        "lot_size": sizing["lot_size"],
        "capital_required": sizing["capital_required"],
        "capital_before": capital_before,
        "mode": TRADING_MODE,
        "underlying_instrument_key": underlying_instrument_key,
        "signal_id": signal_id,
        "learning_case_id": learning_case_id,
        # ---- lifecycle tracking (new; see FINAL REQUIREMENT in master prompt) ----
        "max_profit_during_trade": 0.0,
        "max_drawdown": 0.0,
        "trailing_stop_moves": 0,
        "sl_updates": 0,
        "target_updates": 0,
        "partial_booked": False,
        "partial_pnl_booked": 0.0,
        "trailing_active": False,  # retained only for backward-compatible JSON schema
        # ---- Target-Lock / Ratcheting Stop-Loss state (Sideways Scalping only) ----
        # highest_target_reached: 0 = none, 1 = T1, 2 = T2, 3 = T3.
        # locked_target_level: the premium level of the highest locked target
        # (None until T1 is reached). target_lock_active: True once T1 locks.
        # target_lock_history: append-only audit trail of every ratchet event,
        # persisted with the position so a restart never loses the lock state.
                "highest_target_reached": 0,
        "locked_target_level": None,
        "target_lock_active": False,
        "target_lock_history": [],
        "manual_exit_only": False,
        "target_lock_mode": "CAPITAL_T1_T2_80PCT",

    }
    with open(_open_position_file(symbol), "w", encoding="utf-8") as f:
        json.dump(position, f, indent=2)

    trade_logger.log_order_event(
        order_id=order_id, trade_id=trade_id, instrument=symbol, action=position["direction"],
        price=entry_price, quantity=quantity, sl=position["stop_loss"], tp=position["target_price"],
        confidence=position["confidence"], status="Filled", reason=position["entry_reason"],
        strike=position.get("strike"), option_type=position.get("option_type"),
        option_instrument=build_option_instrument(symbol, position.get("strike"), position.get("option_type")),
    )

    # Signal Journal: SIGNAL -> BOUGHT, linked by TradeID so close_trade_position
    # can later flip this same row to CLOSED.
    trade_logger.mark_signal_bought(signal_id, trade_id, entry_premium=entry_price)
    attach_trade(learning_case_id, trade_id)

    logger.info("[%s] TRADE OPENED (%s): %s %s %s @ %s | SL=%s T1=%s T2=%s T3=%s Lots=%s Order=%s",
                symbol, TRADING_MODE, position["direction"], position["strike"], position["option_type"],
                position["entry_price"], position["stop_loss"], position["target_price_1"],
                position["target_price_2"], position["target_price_3"], position["lots"], position["order_id"])

    if MULTI_TARGET_ENABLED:
        targets_str = (f"T1={position['target_price_1']} T2={position['target_price_2']} "
                        f"80%Lock={position.get('pre_t2_lock_price')}")
    else:
        targets_str = f"Target={position['target_price']}"

    # This is an actual BUY/SELL order -- always printed, even in QUIET_MODE.
    print(f"   [{symbol} {TRADING_MODE} BUY ORDER] {position['direction']} {position['strike']} "
          f"{position['option_type']} @ {position['entry_price']} | "
          f"SL={position['stop_loss']} {targets_str} | Lots={position['lots']} | Order={position['order_id']}")

    notify_trade_entry(symbol, position["direction"], position["strike"], position["option_type"],
                        position["entry_price"], position["lots"], position["stop_loss"],
                        position["target_price"])

    return position


def notify_order_skipped(symbol: str, decision, reason: str, signal_id: str = None, already_holding: bool = False):
    """Called when a BUY/SELL signal never becomes a trade -- either rejected
    by risk management (the 'order cancelled before placement' case), or,
    when already_holding=True, because a position was already open on this
    instrument and the signal was never even sent to the risk gate (the
    'SKIPPED -- already holding' case from candle_pipeline.py).
    signal_id, if given, flips that exact Signal Journal row to
    NOT_BOUGHT/SKIPPED with this reason -- see trade_logger.mark_signal_skipped."""
    logger.info("[%s] Order skipped/cancelled: %s", symbol, reason)
    trade_logger.log_order_event(
        order_id=f"REJECTED-{symbol}-{uuid.uuid4().hex[:6].upper()}", trade_id=None, instrument=symbol,
        action=decision.decision, price=decision.entry_price, quantity=0,
        sl=decision.stop_loss, tp=decision.target_price,
        confidence=getattr(decision, "confidence_score", None), status="Rejected", reason=reason,
        strike=getattr(decision, "selected_strike", None),
        option_type=getattr(decision, "option_type", None),
        option_instrument=build_option_instrument(
            symbol, getattr(decision, "selected_strike", None), getattr(decision, "option_type", None)
        ),
    )
    trade_logger.mark_signal_skipped(signal_id, reason, already_holding=already_holding)
    notify_order_rejected(symbol, reason)


def _ensure_trade_history_csv():
    if not os.path.exists(TRADE_HISTORY_CSV):
        with open(TRADE_HISTORY_CSV, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(TRADE_HISTORY_HEADERS)


def close_trade_position(symbol: str, position: dict, exit_price: float, exit_reason: str):
    lots = position["lots"]
    lot_size = position["lot_size"]
    entry = position["entry_price"]
    entry_time = datetime.fromisoformat(position["entry_time"])
    exit_time = datetime.now(IST)
    quantity = lots * lot_size

    if TRADING_MODE == "LIVE":
        import broker
        # If a broker-side GTT is still active, cancel it BEFORE sending a
        # manual/local exit. Otherwise the GTT could later fire and create a
        # duplicate SELL after this position has already been closed.
        gtt_id = position.get("gtt_order_id")
        if gtt_id:
            try:
                broker.cancel_gtt_order(gtt_id)
            except Exception:
                logger.exception("[%s] Failed to cancel protective GTT before local exit.", symbol)
        contract = broker.find_option_instrument_key(
            position.get("underlying_instrument_key"), position.get("expiry"), position["strike"], position["option_type"]
        )
        if contract is not None:
            result = broker.place_exit_order(contract["instrument_key"], position["direction"], quantity)
            if result is None:
                logger.error("[%s] LIVE exit order FAILED -- position file left in place for manual handling!", symbol)
                print(f"   [{symbol}] ⚠️ LIVE EXIT ORDER FAILED. Position NOT closed in our records. "
                      f"CLOSE THIS MANUALLY IN YOUR BROKER APP if it's actually still open.")
                return None
        else:
            logger.error("[%s] Could not resolve contract for LIVE exit -- manual close required!", symbol)
            print(f"   [{symbol}] ⚠️ Could not resolve exit contract. CLOSE MANUALLY IN YOUR BROKER APP.")
            return None
    else:
        # Target-lock exits are protected logical exits: paper mode records the
        # exact locked target level rather than applying artificial slippage.
        # LIVE mode still submits the broker exit order and therefore remains
        # subject to real market execution/slippage.
        if "locked exit" not in (exit_reason or "").lower():
            exit_price = _simulate_fill(exit_price, "SELL" if position["direction"] == "BUY" else "BUY")
        else:
            exit_price = round(float(exit_price), 2)

    if position["direction"] == "BUY":
        gross_pnl = (exit_price - entry) * lot_size * lots
    else:  # SELL
        gross_pnl = (entry - exit_price) * lot_size * lots

    # Use the same line-item option charge model for paper and live
    # bookkeeping so the daily target planner counts brokerage/fees instead
    # of pretending every trade has a fixed flat charge.
    charge_breakdown = compute_option_trade_charges(
        symbol, float(entry), float(exit_price), int(lot_size * lots)
    )
    charges = round(charge_breakdown.total_charges, 2)
    net_pnl = round(gross_pnl - charges, 2)

    capital_before = position.get("capital_before", get_current_capital())
    capital_after = update_capital(net_pnl)

    roi_pct = round((net_pnl / position["capital_required"]) * 100, 2) if position["capital_required"] else 0.0

    duration = exit_time - entry_time
    hours, remainder = divmod(int(duration.total_seconds()), 3600)
    minutes, seconds = divmod(remainder, 60)
    duration_str = f"{hours}h {minutes}m {seconds}s"

    risk_per_unit = abs(entry - position["original_stop_loss"]) if position.get("original_stop_loss") else abs(entry - position["stop_loss"])
    reward_per_unit = abs(position["target_price"] - entry)
    risk_pct = round((risk_per_unit / entry) * 100, 2) if entry else 0.0
    reward_pct = round((reward_per_unit / entry) * 100, 2) if entry else 0.0
    risk_reward_ratio = round(reward_per_unit / risk_per_unit, 2) if risk_per_unit else None

    _ensure_trade_history_csv()
    option_code = "CE" if position["option_type"] == "CALL" else "PE"
    symbol_str = f"{int(position['strike'])}{option_code}"
    with open(TRADE_HISTORY_CSV, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([
            entry_time.strftime("%d-%m"), symbol_str, entry, exit_price,
            lots, net_pnl, capital_after,
        ])

    trade_logger.log_closed_trade({
        "trade_id": position.get("trade_id"),
        "instrument": symbol,
        "direction": position["direction"],
        "entry_time": position["entry_time"],
        "exit_time": exit_time.isoformat(),
        "duration": duration_str,
        "entry_price": entry,
        "exit_price": exit_price,
        "quantity": quantity,
        "confidence": position.get("confidence"),
        "entry_reason": position.get("entry_reason", ""),
        "exit_reason": exit_reason,
        "risk_pct": risk_pct,
        "reward_pct": reward_pct,
        "risk_reward_ratio": risk_reward_ratio,
        "gross_profit": round(gross_pnl, 2),
        "charges": charges,
        "net_pnl": net_pnl,
        "return_pct": roi_pct,
        "max_drawdown": position.get("max_drawdown", 0.0),
        "max_profit_during_trade": position.get("max_profit_during_trade", 0.0),
        "trailing_stop_moves": position.get("trailing_stop_moves", 0),
        "sl_updates": position.get("sl_updates", 0),
        "target_updates": position.get("target_updates", 0),
    })

    trade_logger.log_order_event(
        order_id=position.get("order_id"), trade_id=position.get("trade_id"), instrument=symbol,
        action="EXIT", price=exit_price, quantity=quantity, sl=position["stop_loss"],
        tp=position["target_price"], confidence=position.get("confidence"),
        status="Closed", reason=exit_reason, pnl=net_pnl,
        strike=position.get("strike"), option_type=position.get("option_type"),
        option_instrument=build_option_instrument(symbol, position.get("strike"), position.get("option_type")),
    )

    # Signal Journal: BOUGHT -> CLOSED, matched by TradeID (set back in
    # mark_signal_bought when the position was opened).
    trade_logger.mark_signal_closed(position.get("trade_id"), exit_price, net_pnl, exit_reason)
    record_trade_outcome(position.get("trade_id"), net_pnl, roi_pct)

    open_position_path = _open_position_file(symbol)
    if os.path.exists(open_position_path):
        os.remove(open_position_path)
    trade_logger.write_open_trades_snapshot(_all_open_positions())

    risk_state.record_trade_result(net_pnl, gross_pnl=gross_pnl, charges=charges)

    # Persistent profit-recovery plan: only a winning trade replaces the
    # recovery anchor. A losing trade leaves the previous winning profit
    # intact, so the next trade attempts to recover that same amount.
    recovery_anchor = record_closed_trade(net_pnl, position.get("trade_id"))
    if recovery_anchor > 0:
        logger.info(
            "[%s] PROFIT RECOVERY ANCHOR: ₹%.2f (source trade=%s)",
            symbol, recovery_anchor, position.get("trade_id")
        )

    from risk_management import daily_target_status
    target_status = daily_target_status()
    logger.info(
        "[%s] TRADE CLOSED: exit=%s reason=%s gross=₹%.2f charges=₹%.2f net=₹%.2f "
        "| daily target net=₹%.2f gross-required=₹%.2f remaining-net=₹%.2f trades=%d",
        symbol, exit_price, exit_reason, gross_pnl, charges, net_pnl,
        target_status["base_net_target"], target_status["gross_target"],
        target_status["remaining_net"], target_status["trades"]
    )
    print(f"   [{symbol} TRADE CLOSED] Exit @ {exit_price} | Reason: {exit_reason} | "
          f"Net P&L: ₹{net_pnl:.2f} ({roi_pct}%) | Capital: ₹{capital_before:.2f} -> ₹{capital_after:.2f}")

    notify_trade_exit(symbol, exit_price, net_pnl, exit_reason)

    # "Today's Target Amount" / "Today's Max Loss Amount" (Settings -> Global
    # Risk Management) -- unlike check_daily_limits() elsewhere (which only
    # blocks new trade proposals), hitting either of these turns the bot
    # process itself off. Checked here since this is the single close path
    # shared by PAPER and LIVE, right after risk_state has the fresh P&L.
    target_or_loss_hit, halt_reason = check_daily_target_or_loss_hit()
    if target_or_loss_hit:
        logger.warning("Daily target/max-loss hit -- stopping bot: %s", halt_reason)
        notify_trading_halt(halt_reason)
        bot_process_manager.self_terminate(halt_reason)
        # self_terminate() ends the process (os._exit) and never returns.

    return net_pnl


def _all_open_positions():
    """Reads every open_position_<SYMBOL>.json currently on disk (used to
    rewrite the OPEN_TRADES_CSV snapshot after any position change)."""
    from config import INSTRUMENTS
    positions = []
    for sym in INSTRUMENTS.keys():
        p = get_open_position(sym)
        if p:
            positions.append({**p, "instrument": sym})
    return positions


def find_strike_ltp(option_chain, strike, option_type):
    if not option_chain or "strikes" not in option_chain:
        return None
    for s in option_chain["strikes"]:
        # Tolerance-based compare: strike survives a JSON round-trip
        # (open_position_<SYMBOL>.json) and a fresh API response separately,
        # so a strict float `==` can flake on tiny precision differences.
        if abs(s["strike"] - strike) < 0.01:
            side = s["call"] if option_type == "CALL" else s["put"]
            return side.get("ltp")
    return None


def _maybe_trail_stop_loss(symbol: str, position: dict, current_ltp: float) -> dict:
    """
    Once price has moved TRAILING_SL_ACTIVATION_PCT of the way from entry
    toward target, locks in TRAILING_SL_TRAIL_PCT of the favorable move made
    so far by raising (BUY) or lowering (SELL) the stop-loss. Never moves the
    stop-loss against the trade.

    The stop-loss only ever moves in discrete jumps of at least
    TRAILING_SL_MIN_STEP_POINTS (default 5) on the option premium/strike
    price -- e.g. it snaps to entry+5, entry+10, entry+15, ... rather than
    trailing by 1-2 noisy points every candle. Persists the updated position
    to disk.
    """
    if not TRAILING_SL_ENABLED:
        return position

    entry = position["entry_price"]
    target = position["target_price"]
    original_stop_loss = position.get("original_stop_loss", position["stop_loss"])
    current_sl = position["stop_loss"]
    total_move_needed = abs(target - entry)
    if total_move_needed <= 0:
        return position

    step = max(TRAILING_SL_MIN_STEP_POINTS, 0.01)

    if position["direction"] == "BUY":
        favorable_move = current_ltp - entry
        if favorable_move <= 0:
            return position
        progress_pct = (favorable_move / total_move_needed) * 100
        if progress_pct < TRAILING_SL_ACTIVATION_PCT:
            return position
        raw_candidate_sl = entry + favorable_move * (TRAILING_SL_TRAIL_PCT / 100)
        # Snap DOWN to the nearest step above original_stop_loss so the SL only ever
        # moves in whole steps of at least `step` points (never trails past raw_candidate_sl).
        steps_available = int((raw_candidate_sl - original_stop_loss) // step)
        candidate_sl = round(original_stop_loss + steps_available * step, 2)
        if steps_available < 1 or candidate_sl <= current_sl:
            return position  # not yet a full step better than where the SL already is
    else:  # SELL
        favorable_move = entry - current_ltp
        if favorable_move <= 0:
            return position
        progress_pct = (favorable_move / total_move_needed) * 100
        if progress_pct < TRAILING_SL_ACTIVATION_PCT:
            return position
        raw_candidate_sl = entry - favorable_move * (TRAILING_SL_TRAIL_PCT / 100)
        steps_available = int((original_stop_loss - raw_candidate_sl) // step)
        candidate_sl = round(original_stop_loss - steps_available * step, 2)
        if steps_available < 1 or candidate_sl >= current_sl:
            return position  # not yet a full step better than where the SL already is

    position["stop_loss"] = candidate_sl
    position["trailing_stop_moves"] = position.get("trailing_stop_moves", 0) + 1
    with open(_open_position_file(symbol), "w", encoding="utf-8") as f:
        json.dump(position, f, indent=2)

    logger.info("[%s] Stop-loss trailed: %s -> %s (LTP=%s, step=%s pts)", symbol, current_sl, candidate_sl, current_ltp, step)
    print(f"   [{symbol} TRAILING SL] Moved SL {current_sl} -> {candidate_sl} "
          f"(+{step}pt step, locking in profit as price moves favorably)")
    return position


def _update_lifecycle_tracking(symbol: str, position: dict, current_ltp: float) -> dict:
    """Updates running max-profit / max-drawdown-during-trade stats and
    persists them. Called on every check so closed_trades.csv always has
    accurate highs/lows for the trade's life, not just the exit snapshot."""
    entry, lots, lot_size = position["entry_price"], position["lots"], position["lot_size"]
    unrealized = (current_ltp - entry) * lot_size * lots if position["direction"] == "BUY" \
        else (entry - current_ltp) * lot_size * lots

    position["max_profit_during_trade"] = max(position.get("max_profit_during_trade", 0.0), unrealized)
    position["max_drawdown"] = min(position.get("max_drawdown", 0.0), unrealized)

    with open(_open_position_file(symbol), "w", encoding="utf-8") as f:
        json.dump(position, f, indent=2)
    return position


def _maybe_move_to_break_even(symbol: str, position: dict, current_ltp: float) -> dict:
    new_sl = exit_engine.check_break_even_move(position, current_ltp)
    if new_sl is None or new_sl == position["stop_loss"]:
        return position
    old_sl = position["stop_loss"]
    position["stop_loss"] = new_sl
    position["sl_updates"] = position.get("sl_updates", 0) + 1
    with open(_open_position_file(symbol), "w", encoding="utf-8") as f:
        json.dump(position, f, indent=2)
    logger.info("[%s] Stop-loss moved to break-even: %s -> %s", symbol, old_sl, new_sl)
    print(f"   [{symbol} BREAK-EVEN] SL moved to entry ({old_sl} -> {new_sl}) after favorable move.")
    return position


def _maybe_book_partial_profit(symbol: str, position: dict, current_ltp: float) -> dict:
    """Legacy single-tier partial-profit booking (used only when MULTI_TARGET_ENABLED
    is False -- see config.py). When multi-target is on, _maybe_book_multi_targets
    below replaces this."""
    lots_to_book = exit_engine.check_partial_profit_booking(position, current_ltp)
    if not lots_to_book:
        return position

    lot_size = position["lot_size"]
    entry = position["entry_price"]
    partial_pnl = ((current_ltp - entry) if position["direction"] == "BUY" else (entry - current_ltp)) \
        * lot_size * lots_to_book
    partial_pnl = round(partial_pnl, 2)

    capital_after = update_capital(partial_pnl)
    trade_logger.log_order_event(
        order_id=position.get("order_id"), trade_id=position.get("trade_id"), instrument=symbol,
        action="PARTIAL_EXIT", price=current_ltp, quantity=lots_to_book * lot_size,
        sl=position["stop_loss"], tp=position["target_price"], confidence=position.get("confidence"),
        status="Closed", reason=f"Partial profit booking ({lots_to_book} of {position['lots']} lots)",
        pnl=partial_pnl,
        strike=position.get("strike"), option_type=position.get("option_type"),
        option_instrument=build_option_instrument(symbol, position.get("strike"), position.get("option_type")),
    )

    position["lots"] -= lots_to_book
    position["partial_booked"] = True
    position["partial_pnl_booked"] = round(position.get("partial_pnl_booked", 0.0) + partial_pnl, 2)
    with open(_open_position_file(symbol), "w", encoding="utf-8") as f:
        json.dump(position, f, indent=2)

    logger.info("[%s] Partial profit booked: %s lots @ %s, pnl=%.2f, capital -> %.2f",
                symbol, lots_to_book, current_ltp, partial_pnl, capital_after)
    print(f"   [{symbol} PARTIAL PROFIT] Booked {lots_to_book} lot(s) @ {current_ltp} | "
          f"P&L: ₹{partial_pnl:.2f} | {position['lots']} lot(s) still running toward target.")
    return position


def _maybe_book_multi_targets(symbol: str, position: dict, current_ltp: float) -> dict:
    """Legacy partial-booking hook retained for compatibility.

    The active capital-target strategy is a full-position T1/T2 lifecycle;
    no partial target exits are performed.
    """
    return position


def _advance_target_lock(symbol, position, current_ltp):
    """Capital-target lifecycle:
    T2 is the final 4%-of-balance objective; T1 is 70% of T2.
    Once price reaches 80% of the entry-to-T2 path, T1 becomes the active SL.
    Reaching T2 closes the full position in the manager below.
    """
    try:
        entry=float(position["entry_price"]); t1=float(position["target_price_1"]); t2=float(position["target_price_2"])
    except (TypeError, ValueError, KeyError):
        return position, False
    direction=position.get("direction","BUY")
    progress80 = entry + (t2-entry)*0.80 if direction=="BUY" else entry - (entry-t2)*0.80
    progress80=round(progress80,2)
    position["pre_t2_lock_price"]=progress80
    reached_lock = current_ltp >= progress80 if direction=="BUY" else current_ltp <= progress80
    newly=False
    if reached_lock and not position.get("pre_t2_lock_active",False):
        old_sl=position.get("stop_loss")
        position["pre_t2_lock_active"]=True
        position["locked_target_level"]=t1
        position["target_lock_active"]=True
        position["stop_loss"]=t1
        position["sl_updates"]=position.get("sl_updates",0)+1
        position.setdefault("target_lock_history",[]).append({
            "event":"80_PERCENT_T2_PROGRESS_LOCK", "target":"T1", "target_level":t1,
            "pre_t2_lock_price":progress80, "sl_before":old_sl, "sl_after":t1,
            "ltp_at_lock":current_ltp, "time":datetime.now(IST).isoformat()})
        logger.info("[%s TARGET LOCK] 80%% of T2 path reached @ %s | SL: %s -> T1 %s | T2 final=%s", symbol,current_ltp,old_sl,t1,t2)
        print(f"   [{symbol} TARGET LOCK] 80% of T2 path reached @ ₹{current_ltp} | SL -> T1 ₹{t1} | T2 FINAL ₹{t2}")
        newly=True
    return position,newly


def _manage_universal_target_lock(symbol, position, current_ltp):
    """Hard capital-target lifecycle: initial SL -> 80% T2 progress locks SL at T1 -> T2 exits."""
    position,newly_locked=_advance_target_lock(symbol,position,current_ltp)
    if newly_locked:
        with open(_open_position_file(symbol),"w",encoding="utf-8") as f:
            json.dump(position,f,indent=2)

    t2=position.get("target_price_2")
    direction=position.get("direction","BUY")
    t2_hit = t2 is not None and (current_ltp >= t2 if direction=="BUY" else current_ltp <= t2)
    if t2_hit:
        close_trade_position(symbol,position,current_ltp,"Capital T2 4% target achieved")
        return False

    if not position.get("pre_t2_lock_active",False):
        position=_maybe_trail_stop_loss(symbol,position,current_ltp)

    sl=position["stop_loss"]
    sl_hit=current_ltp <= sl if direction=="BUY" else current_ltp >= sl
    if sl_hit and not newly_locked:
        reason=("T1 locked SL hit after 80% T2 progress" if position.get("pre_t2_lock_active")
                else ("Trailing stop-loss hit" if position.get("trailing_stop_moves",0)>0 else "Strategy stop-loss hit"))
        close_trade_position(symbol,position,sl,reason)
        return False
    trade_logger.write_open_trades_snapshot(_all_open_positions())
    return True


# ============================================================
# Sideways Scalping — own position manager (tiered trailing SL)
# ============================================================
# This runs ONLY when:
#   (a) the open position's "strategy" field starts with "Sideways Scalping"
#   (b) SIDEWAYS_SCALPING_ENABLED is True (toggle is on)
# Otherwise the existing _maybe_trail_stop_loss / _maybe_move_to_break_even /
# _maybe_book_multi_targets / exit_engine path runs unchanged.
#
# Implements the user's tiered trailing spec:
#   - Hard SL check (initial SL until moved) → exit on hit
#   - T1 hit → book partial lots, move SL to break-even (entry price)
#   - T2 hit → book partial lots, move SL to T1 price
#   - T3 hit → enable dynamic trailing (no booking — let the rest ride)
#   - After T3: SL trails behind premium by SIDEWAYS_SCALPING_TRAILING_DISTANCE
#   - If premium falls back to trailing SL → exit immediately
# Reuses: close_trade_position, update_capital, trade_logger, _open_position_file
# ============================================================
def _advance_sideways_target_lock(symbol, position, current_ltp):
    """
    Target-Lock / Ratcheting Stop-Loss helper for Sideways Scalping.

    Given the live LTP, determines every T1/T2/T3 target newly crossed
    (handling overshoot -- a single poll may jump across more than one
    target), advances highest_target_reached, and moves position["stop_loss"]
    UP to the highest newly-crossed target level. The SL can only ever move
    in the profitable direction (never back down), and this function never
    triggers an exit itself -- target advancement is always processed BEFORE
    the SL-hit check that follows it in _manage_sideways_scalping_position,
    so reaching a target on the exact same tick that would "hit" the old SL
    is correctly treated as a target achievement, not a stop-out.

    Idempotent: re-processing the same LTP (or a lower one) is a no-op once
    a given target's highest_target_reached index has already been recorded.

    Returns (position, newly_locked: bool).
    """
    entry = position["entry_price"]
    direction = position["direction"]  # "BUY" or "SELL"
    target_levels = [
        position.get("target_price_1"),
        position.get("target_price_2"),
        position.get("target_price_3"),
    ]
    highest = position.get("highest_target_reached", 0)
    newly_locked = False

    # Walk targets in ascending order (T1 -> T2 -> T3), only considering
    # targets beyond the highest already reached, so overshoot (e.g. LTP
    # jumps straight from below T1 to above T2) advances through every
    # crossed level in one pass instead of only locking the first one.
    for i in range(highest, 3):
        level = target_levels[i]
        if level is None:
            break
        reached = (current_ltp >= level) if direction == "BUY" else (current_ltp <= level)
        if not reached:
            break

        candidate_sl = level

        # SL must only ever move in the profitable direction (spec #9).
        current_sl = position["stop_loss"]
        sl_is_better = (candidate_sl > current_sl) if direction == "BUY" else (candidate_sl < current_sl)
        if not sl_is_better:
            # Should not normally happen (targets are validated strictly
            # increasing on entry), but guard against it defensively so the
            # invariant locked_sl >= previous_locked_sl can never be violated.
            highest = i + 1
            position["highest_target_reached"] = highest
            continue

        old_sl = current_sl
        position["stop_loss"] = candidate_sl
        position["highest_target_reached"] = i + 1
        position["locked_target_level"] = candidate_sl
        position["target_lock_active"] = True
        position["sl_updates"] = position.get("sl_updates", 0) + 1
        highest = i + 1
        newly_locked = True

        history_entry = {
            "target": f"T{i + 1}",
            "target_level": level,
            "sl_before": old_sl,
            "sl_after": candidate_sl,
            "ltp_at_lock": current_ltp,
            "time": datetime.now(IST).isoformat(),
        }
        position.setdefault("target_lock_history", []).append(history_entry)

        logger.info("[SS TARGET LOCK] [%s] Entry=₹%s | T%s reached @ ₹%s | SL: ₹%s → ₹%s | Locked Target=T%s",
                    symbol, entry, i + 1, current_ltp, old_sl, candidate_sl, i + 1)
        print(f"   [SS TARGET LOCK] [{symbol}] Entry=₹{entry} | T{i + 1} reached @ ₹{current_ltp} | "
              f"SL: ₹{old_sl} → ₹{candidate_sl} | Locked Target=T{i + 1}")

    return position, newly_locked


def _manage_sideways_scalping_position(symbol, position, current_ltp):
    """Backward-compatible entry point; all strategies now use the universal
    target-lock manager."""
    return _manage_universal_target_lock(symbol, position, current_ltp)


def check_and_manage_open_position(symbol: str, summary=None, latest_decision=None, force_time_exit=False,
                                    candles=None, override_ltp=None):
    """Manage an open trade using only its strategy-owned SL/T1/T2/T3 plan
    plus the pre-T1 continuous trailing SL (see _manage_universal_target_lock
    for the full priority order). Legacy time, indicator, GEMINI EXIT,
    break-even and partial-booking exits are deliberately ignored -- the
    daily settings Target/Max-Loss override (checked separately, outside
    this function) sits above all of it.
    """
    position = get_open_position(symbol)
    if position is None:
        return False

    if override_ltp is not None:
        current_ltp = override_ltp
    else:
        if summary is None:
            return True
        current_ltp = find_strike_ltp(summary.get("option_chain"), position["strike"], position["option_type"])
        if current_ltp is None:
            chain_err = (summary.get("option_chain") or {}).get("error")
            reason = chain_err if chain_err else "strike not found in option chain response"
            print(f"   [{symbol} TRADE] Could not fetch current LTP for open position ({reason}) -- skipping check. Strategy SL/T1/T2/T3 are NOT evaluated this candle.")
            return True

    position = _update_lifecycle_tracking(symbol, position, current_ltp)
    _ = latest_decision, force_time_exit, candles

    if position.get("target_price_1") is not None and position.get("target_price_2") is not None:
        return _manage_universal_target_lock(symbol, position, current_ltp)

    # Safe fallback for older single-target position files.
    sl, target, direction = position.get("stop_loss"), position.get("target_price"), position.get("direction")
    if sl is None or target is None or direction not in ("BUY", "SELL"):
        logger.error("[%s] Open position has incomplete exit state; leaving it open safely.", symbol)
        return True
    if direction == "BUY":
        if current_ltp <= sl:
            close_trade_position(symbol, position, sl, "Strategy stop-loss hit")
            return False
        if current_ltp >= target:
            close_trade_position(symbol, position, target, "Strategy target achieved")
            return False
    else:
        if current_ltp >= sl:
            close_trade_position(symbol, position, sl, "Strategy stop-loss hit")
            return False
        if current_ltp <= target:
            close_trade_position(symbol, position, target, "Strategy target achieved")
            return False
    trade_logger.write_open_trades_snapshot(_all_open_positions())
    return True

