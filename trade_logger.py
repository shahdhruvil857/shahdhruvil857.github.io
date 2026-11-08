"""
Centralized audit-trail CSV writers.

Every decision the bot makes -- BUY, SELL, WAIT, or EXIT -- gets logged here,
with full reasoning, so nothing is skipped and every number in daily_report.py
/ performance_analytics.py can be traced back to a specific row.

decisions_log.jsonl (paper_trading.log_decision) remains as the raw JSONL
audit trail; the CSVs here are the flattened, spreadsheet-friendly versions
plus a few CSVs the old JSONL never covered (wait log, order log, open
positions snapshot).
"""

import csv
import os
import uuid
from datetime import datetime, timezone, timedelta

from config import (
    DECISION_LOG_CSV, WAIT_LOG_CSV, ORDER_LOG_CSV, CLOSED_TRADES_CSV, OPEN_TRADES_CSV,
    SIGNAL_JOURNAL_CSV, CYCLE_LOG_CSV, IST,
)

DECISION_LOG_HEADERS = [
    "Time", "Instrument", "Decision", "Confidence", "Price", "Reason",
    "TrendScore", "MomentumScore", "VolumeScore", "PriceActionScore",
    "VolatilityScore", "MarketStructureScore", "RiskReward", "Source",
    # ---- Explicit option pipeline fields (see FIXES notes) ----
    # "Decision" (BUY/SELL/WAIT) is the strategy's ACTION label, not the
    # option type -- e.g. Sideways Scalping always logs "BUY" even when it
    # bought a PUT (see sideways_scalping.py). "OptionType" below is the
    # ONLY authoritative source for CE/PE; never re-derive it from Decision.
    "OptionType",       # CALL / PUT (authoritative -- maps to CE / PE)
    "Strike",           # strike price selected, if any
    "Expiry",           # expiry date actually used for this decision
    "OptionInstrument", # e.g. "BANKNIFTY 58000 CE" -- the exact contract
    "EntryPremium",     # real option premium at entry (NOT the index/spot price)
    "SLPremium",        # stop-loss, in option-premium terms
    "TargetPremium",    # target, in option-premium terms
]

# Columns that a pre-existing decision_log.csv on disk (written before this
# change) won't have. When such a file is found, its header is upgraded
# in-place (existing rows padded with blanks for the new columns) so the
# dashboard can rely on DECISION_LOG_HEADERS always being the real schema,
# without silently losing/misaligning historical rows.
_LEGACY_DECISION_LOG_HEADERS = [
    "Time", "Instrument", "Decision", "Confidence", "Price", "Reason",
    "TrendScore", "MomentumScore", "VolumeScore", "PriceActionScore",
    "VolatilityScore", "MarketStructureScore", "RiskReward", "Source",
]

WAIT_LOG_HEADERS = [
    "Time", "Instrument", "Price", "Confidence", "Reason", "FailedIndicators", "PassedIndicators",
]

ORDER_LOG_HEADERS = [
    "OrderID", "TradeID", "Time", "Instrument", "Action", "Strike", "Call/Put",
    "OptionInstrument", "Price", "Quantity", "SL", "TP", "Confidence",
    "Status", "Reason", "PnL",
]

CLOSED_TRADES_HEADERS = [
    "TradeID", "Instrument", "Direction", "EntryTime", "ExitTime", "Duration",
    "EntryPrice", "ExitPrice", "Quantity", "Confidence", "EntryReason", "ExitReason",
    "RiskPct", "RewardPct", "RiskRewardRatio", "GrossProfit", "Charges", "NetPnL",
    "ReturnPct", "MaxDrawdown", "MaxProfitDuringTrade", "TrailingStopMoves", "SLUpdates", "TargetUpdates",
]

CYCLE_LOG_HEADERS = [
    "Time", "Instrument", "Candle", "Regime", "LocalConfidence", "LocalDirection",
    "LocalTradeable", "OptionChain", "GEMINICalled", "GEMINIDecision", "GEMINIConfidence",
    "Strategy", "FinalDecision", "BlockedBy", "PositionOpen", "ElapsedSec", "Error",
]

_LEGACY_NVIDIA_CYCLE_LOG_HEADERS = [
    "Time", "Instrument", "Candle", "Regime", "LocalConfidence", "LocalDirection",
    "LocalTradeable", "OptionChain", "NVIDIACalled", "NVIDIADecision", "NVIDIAConfidence",
    "Strategy", "FinalDecision", "BlockedBy", "PositionOpen", "ElapsedSec", "Error",
]

OPEN_TRADES_HEADERS = [
    "TradeID", "Instrument", "Direction", "EntryTime", "EntryPrice", "CurrentPrice",
    "CurrentProfit", "CurrentLoss", "StopLoss", "Target", "TrailingStop", "Confidence", "HoldingTime",
]

# ---------------------------------------------------------------------------
# SIGNAL JOURNAL -- the "did this signal actually become a trade?" table.
#
# One row per BUY/SELL SIGNAL (WAIT candles never get a row here -- that's
# what wait_log.csv is for). The row is written once, the moment the signal
# fires, then UPDATED IN PLACE (never duplicated) as the signal moves through
# its lifecycle:
#
#   SIGNAL  ---(risk gates)--->  BOUGHT  ---(exit)--->  CLOSED
#               \--------------> NOT_BOUGHT (with a reason)
#
# Stage values: "SIGNAL" (just fired, not yet resolved -- should not persist,
# since resolution happens synchronously, but kept as a safety default),
# "BOUGHT" (order filled, position open), "NOT_BOUGHT" (risk gate rejected it
# before any order was placed), "SKIPPED" (rejected specifically because a
# position was already open on that instrument), "CLOSED" (a BOUGHT position
# that has since been exited).
#
# SkipReasonCategory buckets the free-text SkipReason into one of a small,
# stable set the dashboard can count on: "Already have open position",
# "Risk limit reached", "Insufficient capital", "Option data unavailable",
# or "Other" (raw reason still preserved in SkipReason for full detail).
# ---------------------------------------------------------------------------
SIGNAL_JOURNAL_HEADERS = [
    "SignalID", "Time", "Instrument", "CE/PE", "Strike", "Expiry", "OptionInstrument",
    "Signal", "Confidence", "Source", "Stage", "Executed",
    "SkipReason", "SkipReasonCategory",
    "TradeID", "Entry", "SL", "Target", "Exit", "ExitTime", "ExitReason", "PnL",
]


def _new_signal_id(instrument):
    return f"SIG-{instrument}-{uuid.uuid4().hex[:8].upper()}"


def _categorize_skip_reason(reason: str) -> str:
    """Maps the free-text skip/rejection reason (from risk_management.py or
    the 'already holding' check in candle_pipeline.py) into one of a small,
    stable set of buckets for the dashboard funnel. The raw reason is always
    preserved separately in SkipReason -- this is purely a display bucket."""
    if not reason:
        return "Other"
    r = reason.lower()
    if "already" in r and ("open position" in r or "holding" in r):
        return "Already have open position"
    if "capital" in r:
        return "Insufficient capital"
    if any(kw in r for kw in (
        "risk per lot", "max risk", "max-loss-per-trade", "max loss", "daily loss",
        "consecutive loss", "daily limit", "risk limit", "reward:risk", "reward risk",
    )):
        return "Risk limit reached"
    if any(kw in r for kw in (
        "option_chain", "option chain", "strike not found", "lot size", "liquidity",
        "bid-ask", "bid/ask", "open interest", " oi ", "no live ltp", "not found in option_chain",
    )):
        return "Option data unavailable"
    return "Other"


def _read_signal_journal_rows():
    if not os.path.exists(SIGNAL_JOURNAL_CSV):
        return []
    with open(SIGNAL_JOURNAL_CSV, "r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _write_signal_journal_rows(rows):
    with open(SIGNAL_JOURNAL_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SIGNAL_JOURNAL_HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow({h: row.get(h, "") for h in SIGNAL_JOURNAL_HEADERS})


def log_signal(instrument, decision_label, option_type, strike, expiry, option_instrument,
                confidence, source, entry_premium=None, sl=None, target=None):
    """Call the MOMENT a BUY/SELL signal fires -- before risk management even
    runs. Writes a new row with Stage='SIGNAL', Executed='PENDING'. Returns
    the new SignalID so the caller can pass it to mark_signal_bought /
    mark_signal_skipped once the risk gate resolves (synchronously, same
    candle -- so 'SIGNAL' as a Stage should never actually persist to disk,
    but the row always exists even if something raises in between, so a
    signal can never silently vanish from the journal)."""
    _ensure_csv(SIGNAL_JOURNAL_CSV, SIGNAL_JOURNAL_HEADERS)
    signal_id = _new_signal_id(instrument)
    ce_pe = "CE" if option_type == "CALL" else ("PE" if option_type == "PUT" else "")
    with open(SIGNAL_JOURNAL_CSV, "a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=SIGNAL_JOURNAL_HEADERS).writerow({
            "SignalID": signal_id, "Time": _now_str(), "Instrument": instrument,
            "CE/PE": ce_pe, "Strike": strike if strike is not None else "",
            "Expiry": expiry or "", "OptionInstrument": option_instrument or "",
            "Signal": decision_label, "Confidence": confidence, "Source": source,
            "Stage": "SIGNAL", "Executed": "PENDING",
            "SkipReason": "", "SkipReasonCategory": "",
            "TradeID": "", "Entry": entry_premium if entry_premium is not None else "",
            "SL": sl if sl is not None else "", "Target": target if target is not None else "",
            "Exit": "", "ExitTime": "", "ExitReason": "", "PnL": "",
        })
    return signal_id


def mark_signal_bought(signal_id, trade_id, entry_premium=None):
    """Signal -> BOUGHT. Called right after a position is actually opened
    (order filled, paper or live)."""
    if not signal_id:
        return
    rows = _read_signal_journal_rows()
    for row in rows:
        if row.get("SignalID") == signal_id:
            row["Stage"] = "BOUGHT"
            row["Executed"] = "YES"
            row["TradeID"] = trade_id
            if entry_premium is not None:
                row["Entry"] = entry_premium
            break
    _write_signal_journal_rows(rows)


def mark_signal_failed(signal_id, reason):
    """Signal -> FAILED. This is the terminal state for a signal that never
    reached a clean APPROVED/SKIPPED risk-gate outcome because something
    raised (broker/network error, malformed option-chain data, a
    persistence error, etc) -- see the try/finally wrapper in
    candle_pipeline.py. Distinct from NOT_BOUGHT (a clean, expected risk
    rejection with a known reason) so the dashboard can tell 'the system
    correctly said no' apart from 'something broke.'"""
    if not signal_id:
        return
    rows = _read_signal_journal_rows()
    for row in rows:
        if row.get("SignalID") == signal_id:
            # Never downgrade a row that already reached a real terminal
            # outcome (e.g. it succeeded, then something unrelated raised
            # afterwards) -- FAILED only applies while still unresolved.
            if row.get("Stage") in ("BOUGHT", "CLOSED", "NOT_BOUGHT", "SKIPPED", "FAILED"):
                break
            row["Stage"] = "FAILED"
            row["Executed"] = "NO"
            row["SkipReason"] = reason or ""
            row["SkipReasonCategory"] = "Other"
            break
    _write_signal_journal_rows(rows)


def mark_signal_skipped(signal_id, reason, already_holding=False):
    """Signal -> NOT_BOUGHT (risk gate rejected it) or SKIPPED (a position
    was already open on that instrument, so the signal was never even sent
    to the risk gate)."""
    if not signal_id:
        return
    rows = _read_signal_journal_rows()
    for row in rows:
        if row.get("SignalID") == signal_id:
            row["Stage"] = "SKIPPED" if already_holding else "NOT_BOUGHT"
            row["Executed"] = "NO"
            row["SkipReason"] = reason or ""
            row["SkipReasonCategory"] = _categorize_skip_reason(reason)
            break
    _write_signal_journal_rows(rows)


def mark_signal_closed(trade_id, exit_price, pnl, exit_reason):
    """BOUGHT -> CLOSED. Matched by TradeID (set in mark_signal_bought), so
    this works regardless of how much time/how many candles have passed
    since the signal fired. No-op if trade_id is falsy or not found (e.g. a
    position that existed before the signal journal was introduced)."""
    if not trade_id:
        return
    rows = _read_signal_journal_rows()
    found = False
    for row in rows:
        if row.get("TradeID") == trade_id:
            row["Stage"] = "CLOSED"
            row["Exit"] = exit_price
            row["ExitTime"] = _now_str()
            row["ExitReason"] = exit_reason
            row["PnL"] = pnl
            found = True
            break
    if found:
        _write_signal_journal_rows(rows)


def _ensure_csv(path, headers):
    if not os.path.exists(path):
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(headers)


def _ensure_cycle_log_csv():
    """Ensure cycle_log.csv always uses the Gemini-only schema.

    Older builds wrote NVIDIA-named columns. Those labels are misleading after
    the provider was changed to Gemini, so migrate the header and blank only
    the old provider-specific values rather than presenting NVIDIA decisions as
    Gemini decisions. All other audit fields are preserved.
    """
    if not os.path.exists(CYCLE_LOG_CSV):
        with open(CYCLE_LOG_CSV, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(CYCLE_LOG_HEADERS)
        return
    with open(CYCLE_LOG_CSV, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if not rows:
        with open(CYCLE_LOG_CSV, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(CYCLE_LOG_HEADERS)
        return
    header = rows[0]
    if header == CYCLE_LOG_HEADERS:
        return
    if header != _LEGACY_NVIDIA_CYCLE_LOG_HEADERS:
        # Unknown schema: don't silently rewrite it. New rows will be handled
        # by the normal writer after this warning-free no-op.
        return
    migrated = [CYCLE_LOG_HEADERS]
    for row in rows[1:]:
        row = list(row) + [""] * max(0, len(CYCLE_LOG_HEADERS) - len(row))
        # Preserve all non-provider audit data, but do not relabel historical
        # NVIDIA decisions as Gemini decisions.
        row[8] = ""
        row[9] = ""
        row[10] = ""
        migrated.append(row[:len(CYCLE_LOG_HEADERS)])
    with open(CYCLE_LOG_CSV, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(migrated)


def _ensure_decision_log_csv():
    """Like _ensure_csv, but additionally migrates an older decision_log.csv
    (written before the OptionType/Strike/Expiry/OptionInstrument/Premium
    columns existed) in-place: the header is rewritten to the current
    DECISION_LOG_HEADERS and every existing row is padded with blank values
    for the new trailing columns. Row *count* and all existing values are
    left untouched -- only new columns are added, so nothing already logged
    is lost or shifted."""
    if not os.path.exists(DECISION_LOG_CSV):
        with open(DECISION_LOG_CSV, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(DECISION_LOG_HEADERS)
        return

    with open(DECISION_LOG_CSV, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if not rows:
        with open(DECISION_LOG_CSV, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(DECISION_LOG_HEADERS)
        return

    existing_header = rows[0]
    if existing_header == DECISION_LOG_HEADERS:
        return  # already current schema, nothing to do

    pad = len(DECISION_LOG_HEADERS) - len(existing_header)
    if pad < 0:
        # Unexpected: file has MORE columns than we know about -- don't touch it.
        return

    migrated = [DECISION_LOG_HEADERS] + [row + [""] * pad for row in rows[1:]]
    with open(DECISION_LOG_CSV, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(migrated)


def _now_str():
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def log_decision_row(instrument, decision, confidence, price, reason, score_result=None,
                      risk_reward=None, source="GEMINI", option_type=None, strike=None,
                      expiry=None, option_instrument=None, entry_premium=None,
                      sl_premium=None, target_premium=None):
    """Log EVERY signal (BUY, SELL, WAIT, EXIT) -- nothing is skipped.

    option_type/strike/expiry/option_instrument/*_premium are the explicit,
    already-resolved option-pipeline fields (see paper_trading.log_decision,
    which computes them from the SAME option_type the strategy itself set --
    never re-derived from the BUY/SELL decision text here or downstream)."""
    _ensure_decision_log_csv()
    factor_scores = {}
    if score_result and getattr(score_result, "factors", None):
        for f in score_result.factors:
            if hasattr(f, "name"):
                factor_scores[f.name] = getattr(f, "score_pct", 0)
            elif isinstance(f, dict):
                name = f.get("name")
                if name:
                    factor_scores[name] = f.get("score_pct", 0)
    with open(DECISION_LOG_CSV, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([
            _now_str(), instrument, decision, confidence, price,
            reason if isinstance(reason, str) else "; ".join(reason),
            factor_scores.get("Trend", ""), factor_scores.get("Momentum", ""),
            factor_scores.get("Volume", ""), factor_scores.get("Price Action", ""),
            factor_scores.get("Volatility", ""), factor_scores.get("Market Structure", ""),
            risk_reward, source,
            option_type or "", strike if strike is not None else "",
            expiry or "", option_instrument or "",
            entry_premium if entry_premium is not None else "",
            sl_premium if sl_premium is not None else "",
            target_premium if target_premium is not None else "",
        ])


def log_wait(instrument, price, confidence, reasons, failed_indicators=None, passed_indicators=None):
    """Every WAIT decision, with the exact reason(s) -- multiple reasons allowed."""
    _ensure_csv(WAIT_LOG_CSV, WAIT_LOG_HEADERS)
    if isinstance(reasons, str):
        reasons = [reasons]
    with open(WAIT_LOG_CSV, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([
            _now_str(), instrument, price, confidence,
            "; ".join(reasons),
            "; ".join(failed_indicators or []),
            "; ".join(passed_indicators or []),
        ])


def log_order_event(order_id, trade_id, instrument, action, price, quantity,
                     sl=None, tp=None, confidence=None, status="Filled", reason="", pnl=None,
                     strike=None, option_type=None, option_instrument=None):
    """Log every order lifecycle event with the actual option strike and CALL/PUT."""
    _ensure_csv(ORDER_LOG_CSV, ORDER_LOG_HEADERS)
    # Keep legacy CSVs usable: if an older header exists, upgrade it before appending.
    try:
        with open(ORDER_LOG_CSV, "r", newline="", encoding="utf-8") as existing:
            current_headers = next(csv.reader(existing), [])
    except Exception:
        current_headers = []
    if current_headers != ORDER_LOG_HEADERS:
        rows = []
        try:
            with open(ORDER_LOG_CSV, "r", newline="", encoding="utf-8") as existing:
                rows = list(csv.DictReader(existing))
        except Exception:
            rows = []
        with open(ORDER_LOG_CSV, "w", newline="", encoding="utf-8") as upgraded:
            writer = csv.DictWriter(upgraded, fieldnames=ORDER_LOG_HEADERS)
            writer.writeheader()
            for row in rows:
                writer.writerow({h: row.get(h, "") for h in ORDER_LOG_HEADERS})
    with open(ORDER_LOG_CSV, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([
            order_id, trade_id, _now_str(), instrument, action,
            strike if strike is not None else "",
            option_type or "",
            option_instrument or "",
            price, quantity, sl, tp, confidence, status, reason, pnl,
        ])


def log_closed_trade(trade: dict):
    """
    Full detail row for one closed trade. `trade` is expected to carry all the
    keys in CLOSED_TRADES_HEADERS (see paper_trading.close_trade_position,
    which assembles this dict from the position's lifecycle tracking fields).
    """
    _ensure_csv(CLOSED_TRADES_CSV, CLOSED_TRADES_HEADERS)
    with open(CLOSED_TRADES_CSV, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([
            trade.get("trade_id"), trade.get("instrument"), trade.get("direction"),
            trade.get("entry_time"), trade.get("exit_time"), trade.get("duration"),
            trade.get("entry_price"), trade.get("exit_price"), trade.get("quantity"),
            trade.get("confidence"), trade.get("entry_reason"), trade.get("exit_reason"),
            trade.get("risk_pct"), trade.get("reward_pct"), trade.get("risk_reward_ratio"),
            trade.get("gross_profit"), trade.get("charges"), trade.get("net_pnl"),
            trade.get("return_pct"), trade.get("max_drawdown"), trade.get("max_profit_during_trade"),
            trade.get("trailing_stop_moves"), trade.get("sl_updates"), trade.get("target_updates"),
        ])


def log_cycle_event(instrument, candle=None, regime=None, local_confidence=None,
                    local_direction=None, local_tradeable=None, option_chain=None,
                    gemini_called=False, gemini_decision=None, gemini_confidence=None,
                    strategy=None, final_decision=None, blocked_by=None,
                    position_open=False, elapsed_sec=None, error=None):
    """Write one audit row for every completed candle-analysis cycle."""
    _ensure_cycle_log_csv()
    with open(CYCLE_LOG_CSV, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([
            _now_str(), instrument, candle or "", regime or "",
            local_confidence if local_confidence is not None else "",
            local_direction or "",
            local_tradeable if local_tradeable is not None else "",
            "PASS" if option_chain else "FAIL",
            bool(gemini_called), gemini_decision or "",
            gemini_confidence if gemini_confidence is not None else "",
            strategy or "", final_decision or "", blocked_by or "",
            bool(position_open),
            round(float(elapsed_sec), 3) if elapsed_sec is not None else "",
            error or "",
        ])


def write_open_trades_snapshot(open_positions: list):
    """
    Rewrites OPEN_TRADES_CSV from scratch with the current set of open
    positions (one row per instrument with an open trade). Call this after
    every position update (new trade, trailing SL move, price refresh).
    """
    with open(OPEN_TRADES_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(OPEN_TRADES_HEADERS)
        for p in open_positions:
            writer.writerow([
                p.get("trade_id"), p.get("instrument"), p.get("direction"),
                p.get("entry_time"), p.get("entry_price"), p.get("current_price"),
                p.get("current_profit"), p.get("current_loss"), p.get("stop_loss"),
                p.get("target_price"), p.get("trailing_stop"), p.get("confidence"),
                p.get("holding_time"),
            ])
