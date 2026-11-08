"""
Structured entry diagnostic.

WHY THIS EXISTS
---------------
Every WAIT decision the bot produces used to log a free-text reason string
(e.g. "Confidence 58 below minimum tradeable threshold (60)" or
"Sideways Scalping: ADX=22 >= 20 → market trending"). That made it
impossible to tell from the logs WHICH gate blocked each trade -- you had
to read the source to know whether "WAIT" meant the local score was too
low, the GEMINI gate didn't fire, the SS RSI didn't trigger, or the
option chain was empty.

This module produces a single, machine-readable diagnostic block in a
fixed shape so every WAIT (and every BUY/SELL candidate) prints the same
breakdown the user asked for:

    [SENSEX] ENTRY DIAGNOSTIC
      ADX:          PASS  (16.5 < 20, sideways OK)
      VWAP*:        FAIL  (distance -8.2, need ±10)  [*session avg proxy]
      RSI(14):      PASS  (33.2 < 35)
      Reversal:     PASS  (bullish)
      Local score:  PASS  (62.5, WEAK_BUY, BULLISH)
      GEMINI:       SKIP  (local score below STANDARD, no event signal)
      Option chain: PASS  (spot=79850, 12 strikes near ATM)
      Final:        WAIT
      Blocked by:   VWAP distance

Design notes:
- Pure formatting, no side effects, no API calls.
- Each gate's PASS/FAIL/SKIP is computed by the CALLER (which already has
  all the data); this module just formats and prints/returns the string.
- The block is appended to the WAIT decision's `reasons` list so it lands
  in decisions_log.jsonl + decision_log.csv + wait_log.csv automatically
  via paper_trading.log_decision -- no new log channel.
- Also returned as a dict so callers (and tests) can assert on the
  individual gate results without re-parsing the string.
"""

from __future__ import annotations

from typing import Optional


# Canonical gate names -- order matters for the printed block.
GATE_NAMES = [
    "ADX", "VWAP", "RSI", "Reversal",
    "Local score", "GEMINI", "Option chain", "Final",
]


def format_diagnostic(symbol: str, gates: list[dict]) -> str:
    """Format a list of gate dicts into the canonical diagnostic block.

    Each gate dict: {"name": str, "status": "PASS"|"FAIL"|"SKIP"|"N/A",
                      "detail": str}

    The "Final" gate's status is the overall decision (WAIT/BUY/SELL).
    The "Blocked by" line is auto-derived from the first FAIL gate before
    "Final" (or "none" if all gates PASS).
    """
    lines = [f"[{symbol}] ENTRY DIAGNOSTIC"]
    blocker = None
    for g in gates:
        name = g.get("name", "?")
        status = g.get("status", "?")
        detail = g.get("detail", "")
        detail_str = f"  ({detail})" if detail else ""
        lines.append(f"  {name + ':':<14} {status:<5} {detail_str}".rstrip())
        # The first FAIL (excluding Final itself) is the blocker.
        if blocker is None and status == "FAIL" and name != "Final":
            blocker = name
    # Final status is the overall decision
    final_status = next((g["status"] for g in gates if g.get("name") == "Final"), "?")
    if final_status in ("WAIT", "REJECTED"):
        lines.append(f"  Blocked by:   {blocker or 'unknown'}")
    else:
        lines.append(f"  Cleared by:   all gates PASS")
    return "\n".join(lines)


def build_local_score_gate(score_result) -> dict:
    """Gate: Local multi-factor score (from scoring_engine.compute_score).

    PASS = confidence_tier >= LOCAL_SCORE_MIN_TO_CALL_GEMINI (default WEAK)
           AND score_result.tradeable is True (no ADX hard-block).
    FAIL = confidence too low OR ADX hard-blocked.
    SKIP = score_result is None (not enough candles).
    """
    if score_result is None:
        return {"name": "Local score", "status": "SKIP",
                "detail": "not enough candle history"}
    detail = f"confidence={score_result.confidence}, tier={score_result.confidence_tier}, dir={score_result.direction}"
    if not score_result.tradeable:
        return {"name": "Local score", "status": "FAIL",
                "detail": f"{detail} -- hard-blocked (ADX below minimum or non-tradeable)"}
    # PASS/FAIL based on the tier will be decided by the caller (which
    # knows LOCAL_SCORE_MIN_TO_CALL_GEMINI). Default to PASS for tradeable
    # scores >= wait threshold.
    return {"name": "Local score", "status": "PASS", "detail": detail}


def build_gemini_gate(allowed: bool, reason: str) -> dict:
    """Gate: GEMINI call gate (gemini_gate.should_call_gemini).

    PASS = GEMINI was called and returned a decision.
    SKIP = GEMINI was not called (rate limit, no signal, daily budget).
    FAIL = GEMINI call raised an exception.
    """
    if allowed:
        return {"name": "GEMINI", "status": "PASS", "detail": reason}
    return {"name": "GEMINI", "status": "SKIP", "detail": reason}


def build_option_chain_gate(option_chain: dict | None) -> dict:
    """Gate: Option chain availability.

    PASS = spot + strikes returned, data is usable.
    FAIL = option_chain is None, has 'error', or has no strikes.
    """
    if not option_chain:
        return {"name": "Option chain", "status": "FAIL", "detail": "no data returned"}
    if option_chain.get("error"):
        return {"name": "Option chain", "status": "FAIL",
                "detail": f"error: {option_chain['error']}"}
    strikes = option_chain.get("strikes") or []
    spot = option_chain.get("spot_price")
    if not strikes or spot is None:
        return {"name": "Option chain", "status": "FAIL",
                "detail": "spot or strikes missing"}
    return {"name": "Option chain", "status": "PASS",
            "detail": f"spot={spot}, {len(strikes)} strikes near ATM"}


def build_risk_gate(risk_result: dict | None) -> dict:
    """Gate: Final risk-management gate (risk_management.evaluate_trade_proposal).

    PASS = trade approved.
    FAIL = trade rejected (reason in detail).
    N/A  = risk gate wasn't reached (no BUY/SELL candidate to evaluate).
    """
    if risk_result is None:
        return {"name": "Final", "status": "N/A",
                "detail": "no BUY/SELL candidate to risk-check"}
    if risk_result.get("approved"):
        return {"name": "Final", "status": "PASS",
                "detail": f"approved, lots={risk_result.get('sizing', {}).get('lots')}"}
    return {"name": "Final", "status": "FAIL",
            "detail": f"rejected: {risk_result.get('reason')}"}


# ============================================================================
# FULL PER-CANDLE DIAGNOSTIC (user-requested format, 2026-08-10)
# ----------------------------------------------------------------------------
# Prints on EVERY candle close, regardless of QUIET_MODE, so the user can
# see exactly which gate blocked each of the 95 rejected trades instead of
# guessing. The format is:
#
#   NIFTY 13:30
#
#   ADX:              PASS
#   ADX value:        17.46
#
#   VWAP:
#   distance:         +32.38
#   condition:        PASS/FAIL
#
#   RSI:
#   value:            XX
#   condition:        PASS/FAIL
#
#   EMA:
#   condition:        PASS/FAIL
#
#   Trend score:      XX/35
#   Momentum score:   XX/25
#   Volume score:     XX/0
#   Price action:     PASS/FAIL
#
#   GEMINI:
#   decision:         WAIT
#   confidence:       XX%
#
#   Option chain:     PASS
#
#   FINAL:
#   ❌ NO TRADE
#
#   BLOCKED BY:
#   <exact condition>
#
# This is a PURE FORMATTING function -- it never crashes, never calls the
# broker, never imports anything heavy. All values are passed in by the
# caller (candle_pipeline), which already has them in memory.
# ============================================================================

def _fmt_num(v, prec=2, signed=False):
    """Format a number for the diagnostic. None -> '—'. Handles floats/ints."""
    if v is None:
        return "—"
    try:
        if signed and isinstance(v, (int, float)):
            return f"{v:+.{prec}f}"
        if isinstance(v, float):
            return f"{v:.{prec}f}"
        return str(v)
    except Exception:
        return str(v)


def _fmt_pct(v, prec=1):
    """Format a number as a percentage."""
    if v is None:
        return "—"
    try:
        return f"{float(v):.{prec}f}%"
    except Exception:
        return str(v)


def _pass_fail(condition: bool | None) -> str:
    """True -> 'PASS', False -> 'FAIL', None -> 'N/A'."""
    if condition is None:
        return "N/A"
    return "PASS" if condition else "FAIL"


def format_full_diagnostic(symbol: str, candle_time: str, data: dict) -> str:
    """Format the full per-candle diagnostic block.

    Parameters
    ----------
    symbol : str
        Instrument symbol (NIFTY / BANKNIFTY / SENSEX).
    candle_time : str
        Candle close timestamp (e.g. "13:30" or "2026-08-10 13:30:00").
    data : dict
        All the per-candle values. See the call site in
        candle_pipeline.process_candle_close for the full key list. Missing
        keys are rendered as '—'.

    Returns
    -------
    str
        The multi-line diagnostic block.
    """
    L = []  # lines

    # ---- Header ----
    L.append(f"{symbol} {candle_time}")
    regime = data.get("regime")
    if regime:
        L.append(f"Regime: {regime}  ({data.get('regime_reason', '')})")
    L.append("")

    # ---- ADX ----
    adx_val = data.get("adx_value")
    adx_pass = data.get("adx_pass")  # True/False/None
    # For the GEMINI path, "ADX pass" means ADX >= MIN_ADX_FOR_TREND (no hard-block).
    # For the SS path, "ADX pass" means ADX < SIDEWAYS_SCALPING_ADX_THRESHOLD (sideways).
    # The caller decides which one and passes the boolean here.
    L.append(f"ADX:              {_pass_fail(adx_pass)}")
    L.append(f"ADX value:        {_fmt_num(adx_val)}")
    L.append("")

    # ---- VWAP ----
    vwap_dist = data.get("vwap_distance")
    vwap_pass = data.get("vwap_pass")
    L.append("VWAP:")
    L.append(f"distance:         {_fmt_num(vwap_dist, prec=2, signed=True)}")
    L.append(f"condition:        {_pass_fail(vwap_pass)}")
    L.append("")

    # ---- RSI ----
    rsi_val = data.get("rsi_value")
    rsi_pass = data.get("rsi_pass")
    L.append("RSI:")
    L.append(f"value:            {_fmt_num(rsi_val)}")
    L.append(f"condition:        {_pass_fail(rsi_pass)}")
    L.append("")

    # ---- EMA ----
    ema_pass = data.get("ema_pass")
    ema_detail = data.get("ema_detail", "")
    L.append("EMA:")
    L.append(f"condition:        {_pass_fail(ema_pass)}"
             + (f"  ({ema_detail})" if ema_detail else ""))
    L.append("")

    # ---- Per-factor scores ----
    factors = data.get("factors") or {}
    # factors is a dict like {"Trend": {"score_pct": 75.0, "weight": 35, "contribution": 26.25}, ...}
    trend = factors.get("Trend", {})
    momentum = factors.get("Momentum", {})
    volume = factors.get("Volume", {})
    price_action = factors.get("Price Action", {})

    L.append(f"Trend score:      {_fmt_num(trend.get('score_pct'), prec=1)}/{trend.get('weight', '?')}")
    L.append(f"Momentum score:   {_fmt_num(momentum.get('score_pct'), prec=1)}/{momentum.get('weight', '?')}")
    L.append(f"Volume score:     {_fmt_num(volume.get('score_pct'), prec=1)}/{volume.get('weight', '?')}")
    # Price action is a PASS/FAIL gate (uses its score_pct >= 50 as the threshold)
    pa_score = price_action.get("score_pct")
    pa_pass = pa_score is not None and pa_score >= 50
    L.append(f"Price action:     {_pass_fail(pa_pass)}"
             + (f"  ({_fmt_num(pa_score, prec=1)}%)" if pa_score is not None else ""))
    L.append("")

    # ---- Local confidence summary (extra, useful context) ----
    confidence = data.get("local_confidence")
    confidence_tier = data.get("local_confidence_tier", "—")
    direction = data.get("local_direction", "—")
    L.append(f"Local confidence: {_fmt_num(confidence)} ({confidence_tier}, {direction})")
    L.append("")

    # ---- GEMINI ----
    gemini_decision = data.get("gemini_decision")  # "WAIT" / "BUY" / "SELL" / "SKIP" / "N/A"
    gemini_confidence = data.get("gemini_confidence")
    gemini_reason = data.get("gemini_reason", "")
    L.append("GEMINI:")
    L.append(f"decision:         {gemini_decision or 'N/A'}")
    if gemini_reason and gemini_decision in ("SKIP", "N/A", "ERROR"):
        L.append(f"error/reason:     {gemini_reason}")
    L.append(f"confidence:       {_fmt_pct(gemini_confidence)}")
    L.append("")

    # ---- Option chain ----
    option_chain_pass = data.get("option_chain_pass")
    option_chain_detail = data.get("option_chain_detail", "")
    L.append(f"Option chain:     {_pass_fail(option_chain_pass)}"
             + (f"  ({option_chain_detail})" if option_chain_detail else ""))
    L.append("")

    # ---- FINAL ----
    final_decision = data.get("final_decision", "WAIT")
    if final_decision in ("BUY", "SELL"):
        L.append("FINAL:")
        L.append(f"✅ TRADE  ({final_decision})")
    elif final_decision == "WAIT":
        L.append("FINAL:")
        L.append("❌ NO TRADE")
    else:
        L.append("FINAL:")
        L.append(f"⚠️ {final_decision}")
    L.append("")

    # ---- BLOCKED BY ----
    blocked_by = data.get("blocked_by")
    if final_decision in ("BUY", "SELL"):
        L.append("CLEARED BY:")
        L.append("all gates PASS")
    elif blocked_by:
        L.append("BLOCKED BY:")
        L.append(blocked_by)
    else:
        L.append("BLOCKED BY:")
        L.append("unknown")

    return "\n".join(L)


def derive_blocker(data: dict) -> str:
    """Walk the diagnostic data dict in gate order and return the FIRST
    failing gate's name + a short reason. Used by the caller to populate
    the 'blocked_by' field.

    Gate order (matching the printed block):
      ADX -> VWAP -> RSI -> EMA -> Local score -> GEMINI -> Option chain -> Final risk

    NOTE on ordering: the "Blocked by" line should reflect the FIRST gate
    that ACTUALLY blocked the trade, not just the first gate that shows
    FAIL. For example:
      - If local_confidence is WAIT-tier, that's the blocker (we never
        even called GEMINI).
      - If GEMINI was skipped (rate-limit / no event), that's the blocker
        (we never got a BUY/SELL to risk-check).
      - If GEMINI returned WAIT, that's the blocker.
      - Only when local score passed AND GEMINI returned BUY/SELL do the
        option-chain / risk gates become the potential blocker.

    The RSI/EMA PASS-FAIL values in the diagnostic are INFORMATIONAL (they
    show the indicator's state) -- they're not hard gates on the GEMINI
    path (RSI is already factored into the Momentum sub-score). So we
    check local_confidence and GEMINI BEFORE checking RSI/EMA.
    """
    # 1. ADX hard-block (always a real gate -- both GEMINI and SS paths)
    if data.get("adx_pass") is False:
        adx_val = data.get("adx_value")
        adx_threshold_note = data.get("adx_threshold_note", "")
        return f"ADX (value={_fmt_num(adx_val)}{'; ' + adx_threshold_note if adx_threshold_note else ''})"

    # 2. Local confidence below threshold (WAIT tier) -- this is the gate
    #    that blocks most candles. Check this BEFORE RSI/EMA because RSI/EMA
    #    are informational, not hard gates.
    confidence = data.get("local_confidence")
    confidence_tier = data.get("local_confidence_tier")
    if confidence is not None and confidence_tier in ("WAIT", None):
        return f"Local score (confidence={_fmt_num(confidence)}, tier={confidence_tier or 'WAIT'})"

    # 3. GEMINI gate -- if GEMINI was skipped or returned WAIT, that's the blocker.
    gemini_decision = data.get("gemini_decision")
    if gemini_decision == "SKIP":
        return f"GEMINI gate ({data.get('gemini_reason', 'skipped')})"
    if gemini_decision == "WAIT":
        return f"GEMINI decision (returned WAIT, confidence={_fmt_pct(data.get('gemini_confidence'))})"
    if gemini_decision == "ERROR":
        return f"GEMINI call ({data.get('gemini_reason', 'error')})"

    # 4. SS-specific gates (only relevant when ss_path=True)
    if data.get("ss_path"):
        # For SS, VWAP / RSI / Reversal are real gates (not just informational)
        if data.get("reversal_pass") is False:
            return "Reversal candle (none confirmed)"
        if data.get("vwap_pass") is False and data.get("rsi_pass") is False:
            return "VWAP distance and RSI extreme (both missed)"
        if data.get("vwap_pass") is False:
            return f"VWAP distance (distance={_fmt_num(data.get('vwap_distance'), prec=2, signed=True)})"
        if data.get("rsi_pass") is False:
            return f"RSI (value={_fmt_num(data.get('rsi_value'))})"

    # 5. Option chain
    if data.get("option_chain_pass") is False:
        return f"Option chain ({data.get('option_chain_detail', 'no data')})"

    # 6. Final risk management
    risk_reason = data.get("risk_reject_reason")
    if risk_reason:
        return f"Risk management ({risk_reason})"

    # 7. Fallback: if we get here and the decision is WAIT, report unknown
    #    (this shouldn't happen, but never return "unknown" silently)
    if data.get("final_decision") == "WAIT":
        return "unknown (all gates reported PASS but decision is WAIT)"
    return "unknown"
