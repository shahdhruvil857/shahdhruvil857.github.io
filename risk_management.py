"""
Risk Management module.
Sits between market_summary generation and any trade proposal/execution.
Enforces capital limits, per-trade risk, daily loss limits, and quality gates
BEFORE a trade is allowed to be sent for execution (paper or live). Trade-count
limits are disabled in this build; there is no daily number-of-trades ceiling.

Capital is read live from capital.csv via capital_manager — never hardcoded.
Daily limits (trades/loss) are SHARED across all indices in config.INSTRUMENTS,
since they all draw from one combined capital pool.
"""

from datetime import datetime, timezone, timedelta, time as _time
from pathlib import Path
import json

from capital_manager import get_current_capital
from settings_store import load_risk_management as _load_risk_management
from ntfy_notifier import notify_trading_halt
from profit_recovery import current_recovery_profit, recovery_stop_for_lots
from charges import compute_option_trade_charges
from config import (
    MAX_CONSECUTIVE_LOSSES,
    MIN_OPTION_OI,
    MAX_BID_ASK_SPREAD_PCT,
    MIN_CONFIDENCE_TO_TRADE,
    SCALP_MODE_ENABLED,
    SCALP_MAX_TRADES_PER_DAY,
    SCALP_MIN_TRADES_PER_DAY,
    SCALP_CONFIDENCE_FLOOR,
    SCALP_RELAX_CHECKPOINTS,
    IST,
    COMPOUND_DAILY_TARGET_ENABLED, COMPOUND_TARGET_RATE_PCT, COMPOUND_TARGET_STAGES,
)

# NOTE: MAX_RISK_PER_TRADE_PCT, MAX_TRADES_PER_DAY, MAX_DAILY_LOSS_PCT,
# MAX_LOSS_PER_TRADE_RUPEES, MIN_REWARD_RISK_RATIO and ENFORCE_RISK_PCT_CAP
# are intentionally NOT imported from config.py here. Those are hardcoded
# code defaults only. The values actually enforced below are read LIVE from
# the dashboard's Settings -> "Global Risk Management" panel (see
# settings_store.load_risk_management / save_risk_management) every time a
# trade is evaluated -- so whatever the user sets/edits on the dashboard is
# what counts, not whatever is hardcoded in config.py. If the user has never
# touched that panel, load_risk_management() itself falls back to the same
# numbers config.py used to hardcode, so behaviour is unchanged until the
# user actually customizes something from the UI.


def _risk_params():
    """Fetch the current Global Risk Management parameters straight from the
    dashboard (.env-backed, no caching) -- always fresh, no restart needed."""
    return _load_risk_management()


class RiskState:
    """Tracks the day's trading activity across ALL indices. Resets at day rollover."""
    def __init__(self):
        self.trades_today = 0
        self.realized_pnl_today = 0.0
        self.gross_pnl_today = 0.0
        self.charges_today = 0.0
        self.consecutive_losses = 0
        self.session_date = datetime.now(IST).date()
        self.opening_capital = float(get_current_capital())
        self.compound_stage = 1
        self.halt_notified = False
        self.shutdown_triggered = False
        self._load_compound_state()

    @property
    def _compound_state_path(self):
        return Path(__file__).resolve().parent / "daily_compound_target_state.json"

    def _load_compound_state(self):
        if not COMPOUND_DAILY_TARGET_ENABLED:
            return
        try:
            data = json.loads(self._compound_state_path.read_text(encoding="utf-8"))
            if data.get("date") == str(self.session_date):
                self.opening_capital = float(data.get("opening_capital", self.opening_capital))
                self.compound_stage = int(data.get("stage", 1))
        except Exception:
            self._persist_compound_state()

    def _persist_compound_state(self):
        if not COMPOUND_DAILY_TARGET_ENABLED:
            return
        try:
            self._compound_state_path.write_text(json.dumps({
                "date": str(self.session_date),
                "opening_capital": round(self.opening_capital, 2),
                "stage": int(self.compound_stage),
            }, indent=2), encoding="utf-8")
        except Exception:
            pass

    def reset_if_new_day(self):
        today = datetime.now(IST).date()
        if today != self.session_date:
            self.trades_today = 0
            self.realized_pnl_today = 0.0
            self.gross_pnl_today = 0.0
            self.charges_today = 0.0
            self.consecutive_losses = 0
            self.session_date = today
            self.opening_capital = float(get_current_capital())
            self.compound_stage = 1
            self.halt_notified = False
            self.shutdown_triggered = False
            self._persist_compound_state()

    def maybe_advance_compound_stage(self):
        if not COMPOUND_DAILY_TARGET_ENABLED:
            return
        # Stage 2 is unlocked only after the first 3% NET objective is actually
        # achieved. Its target is then calculated from the capital after Stage 1.
        stage1 = self.opening_capital * COMPOUND_TARGET_RATE_PCT / 100.0
        if self.compound_stage == 1 and self.realized_pnl_today >= stage1:
            self.compound_stage = 2
            self._persist_compound_state()


    def record_trade_result(self, pnl, gross_pnl=None, charges=0.0):
        """Record a closed trade using NET P&L for the capital/risk ledger.

        gross_pnl and charges are retained separately so the daily target can
        be displayed/enforced as: NET target + all actual charges incurred
        today. This makes a ₹609 net target become roughly ₹700 gross after
        one sufficiently costly trade, and rise naturally when more trades
        incur more charges.
        """
        self.reset_if_new_day()
        self.trades_today += 1
        self.realized_pnl_today += float(pnl or 0.0)
        self.gross_pnl_today += float(gross_pnl if gross_pnl is not None else pnl or 0.0)
        self.charges_today += float(charges or 0.0)
        if pnl < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0
        self.maybe_advance_compound_stage()


risk_state = RiskState()


def _max_loss_per_trade_rupees(rp):
    """Hard rupee ceiling -- scalp mode gets its own dashboard-editable value
    (RISK_SCALP_MAX_LOSS_PER_TRADE_RUPEES) instead of sharing the normal-mode
    figure, same pattern as scalp_risk_per_trade_pct."""
    return rp["scalp_max_loss_per_trade_rupees"] if SCALP_MODE_ENABLED else rp["max_loss_per_trade_rupees"]


def _min_reward_risk_ratio(rp):
    return rp["scalp_min_reward_risk_ratio"] if SCALP_MODE_ENABLED else rp["min_reward_risk_ratio"]


def _max_daily_loss_pct(rp):
    return rp["scalp_max_daily_loss_pct"] if SCALP_MODE_ENABLED else rp["max_daily_loss_pct"]


def max_risk_amount():
    """Smaller of (a) the risk-% of current capital and (b) the hard rupee
    ceiling max_loss_per_trade_rupees -- the rupee ceiling always applies,
    the % figure is only used for sizing when enforce_risk_pct_cap is True
    (see size_position below). Both figures come live from the dashboard's
    Risk Management panel, and both switch to their scalp-mode-specific
    values when SCALP_MODE_ENABLED is on."""
    rp = _risk_params()
    risk_pct = rp["scalp_risk_per_trade_pct"] if SCALP_MODE_ENABLED else rp["max_risk_per_trade_pct"]
    pct_amount = get_current_capital() * risk_pct / 100
    return round(min(pct_amount, _max_loss_per_trade_rupees(rp)), 2)


def max_daily_loss_amount():
    rp = _risk_params()
    return round(get_current_capital() * _max_daily_loss_pct(rp) / 100, 2)


def compound_daily_target_breakdown():
    """Return the two sequential 3% targets and the combined NET objective.

    Example with ₹10,000 opening capital:
      Stage 1 = ₹300
      Capital after Stage 1 = ₹10,300
      Stage 2 = ₹309
      Total NET target = ₹609

    The target is fixed from the day's opening capital, so a losing trade does
    not accidentally shrink today's objective. Charges are added separately by
    daily_target_gross_required().
    """
    risk_state.reset_if_new_day()
    opening = max(float(risk_state.opening_capital), 0.0)
    rate = max(float(COMPOUND_TARGET_RATE_PCT), 0.0) / 100.0
    stages = max(int(COMPOUND_TARGET_STAGES), 1)
    capital = opening
    stage_targets = []
    for i in range(stages):
        profit = capital * rate
        stage_targets.append(round(profit, 2))
        capital += profit
    total = round(capital - opening, 2)
    stage1 = stage_targets[0] if stage_targets else 0.0
    stage2 = stage_targets[1] if len(stage_targets) > 1 else 0.0
    return {
        "opening_capital": round(opening, 2),
        "rate_pct": round(float(COMPOUND_TARGET_RATE_PCT), 4),
        "stages": stages,
        "stage_1_target": stage1,
        "stage_2_target": stage2,
        "compound_net_target": total,
        "current_stage": risk_state.compound_stage,
    }


def daily_target_amount():
    """Return today's NET target. Compound mode uses sequential 3% targets."""
    if COMPOUND_DAILY_TARGET_ENABLED:
        return compound_daily_target_breakdown()["compound_net_target"]
    return round(_risk_params().get("daily_target_amount", 0.0), 2)

def daily_target_gross_required():
    """Gross profit that must be generated today to leave the configured NET
    target after the charges actually incurred by completed trades.

    Example: ₹609 NET target + ₹91 accumulated charges => ₹700 gross target.
    If a second trade adds another ₹59 of charges, the gross requirement
    automatically becomes ₹759. No fixed 'number of trades' assumption is
    made; the target follows the real charges incurred.
    """
    return round(daily_target_amount() + risk_state.charges_today, 2)


def daily_target_remaining_net():
    return round(max(daily_target_amount() - risk_state.realized_pnl_today, 0.0), 2)


def daily_target_status():
    base = daily_target_amount()
    required_gross = daily_target_gross_required()
    gross = round(risk_state.gross_pnl_today, 2)
    net = round(risk_state.realized_pnl_today, 2)
    remaining = daily_target_remaining_net()
    breakdown = compound_daily_target_breakdown() if COMPOUND_DAILY_TARGET_ENABLED else {}
    return {
        "base_net_target": base,
        "gross_target": required_gross,
        "gross_pnl": gross,
        "net_pnl": net,
        "charges": round(risk_state.charges_today, 2),
        "remaining_net": remaining,
        "trades": risk_state.trades_today,
        "compound_enabled": COMPOUND_DAILY_TARGET_ENABLED,
        "opening_capital": breakdown.get("opening_capital"),
        "compound_rate_pct": breakdown.get("rate_pct"),
        "stage_1_target": breakdown.get("stage_1_target"),
        "stage_2_target": breakdown.get("stage_2_target"),
        "compound_stage": breakdown.get("current_stage"),
    }


def daily_max_loss_amount():
    """Today's fixed-rupee max-loss cutoff, straight from the dashboard's
    Risk Management panel. 0 = disabled. Distinct from max_daily_loss_amount()
    above, which is a %-of-capital figure and only blocks NEW trades -- this
    one is a plain rupee amount and, once hit, stops the bot process itself
    (see check_daily_target_or_loss_hit)."""
    return round(_risk_params().get("daily_max_loss_amount", 0.0), 2)


def check_daily_target_or_loss_hit(current_pnl=None):
    """Call this after ANY trade closes (paper or live), or periodically
    with a live total-P&L figure (see candle_pipeline.check_total_pnl_and_maybe_shutdown,
    which is what actually matches the dashboard's "Total Live P&L" card --
    realized + unrealized on any still-open positions).

    Compares that P&L figure against the user-set "Today's Target Amount" /
    "Today's Max Loss Amount" fields. Either being 0 disables that side of
    the check.

    Unlike check_daily_limits() (which only blocks new trade PROPOSALS while
    leaving the bot process running), a hit here means the caller should shut
    the whole bot down for the day -- see bot_process_manager.self_terminate().

    current_pnl: if omitted, uses risk_state.realized_pnl_today (realized-only
    -- correct when called right after a close with no other open positions).
    Pass an explicit combined (realized + unrealized) figure when checking
    while positions are still open.

    Returns (hit: bool, reason: str | None). shutdown_triggered latches once
    hit so a caller can't double-trigger if this is checked more than once
    around the same event.
    """
    risk_state.reset_if_new_day()
    if risk_state.shutdown_triggered:
        return False, None

    target = daily_target_amount()
    max_loss = daily_max_loss_amount()
    pnl = risk_state.realized_pnl_today if current_pnl is None else current_pnl

    if target > 0 and pnl >= target:
        risk_state.shutdown_triggered = True
        gross_target = daily_target_gross_required()
        return True, (f"Today's NET target of ₹{target:,.2f} reached after "
                       f"₹{risk_state.charges_today:,.2f} charges "
                       f"(gross target ₹{gross_target:,.2f}; today's NET P&L: ₹{pnl:,.2f}). "
                       f"Bot stopped for today.")

    if max_loss > 0 and pnl <= -max_loss:
        risk_state.shutdown_triggered = True
        return True, (f"Today's Max Loss Amount of ₹{max_loss:,.2f} reached "
                       f"(today's P&L: ₹{pnl:,.2f}). Bot stopped for today.")

    return False, None


def check_daily_limits():
    """Returns (allowed: bool, reason: str). Call before proposing ANY new trade
    on ANY index — this cap is shared across NIFTY/BANKNIFTY/SENSEX combined."""
    risk_state.reset_if_new_day()

    rp = _risk_params()
    # Trade-count limits are intentionally disabled in this build. The bot may
    # take 0, 1, or many qualified trades in a day; every individual setup
    # must still pass the confidence, quality, liquidity, reward/risk, capital,
    # daily-loss and consecutive-loss protections below.
    daily_cap = 0
    if daily_cap > 0 and risk_state.trades_today >= daily_cap:
        mode_label = "SCALP MODE" if SCALP_MODE_ENABLED else "normal mode"
        reason = f"Max trades per day reached ({daily_cap}, {mode_label}, all indices combined). No more trades today."
        if not risk_state.halt_notified:
            notify_trading_halt(reason)
            risk_state.halt_notified = True
        return False, reason

    if risk_state.realized_pnl_today <= -max_daily_loss_amount():
        reason = (f"Daily loss limit hit (₹{-risk_state.realized_pnl_today:.2f} lost, "
                  f"limit ₹{max_daily_loss_amount():.2f}). Trading halted for today.")
        if not risk_state.halt_notified:
            notify_trading_halt(reason)
            risk_state.halt_notified = True
        return False, reason

    if risk_state.consecutive_losses >= MAX_CONSECUTIVE_LOSSES:
        reason = (f"{risk_state.consecutive_losses} consecutive losing trades "
                  f"(limit {MAX_CONSECUTIVE_LOSSES}). Trading halted for today "
                  f"to avoid revenge-trading into a losing session.")
        if not risk_state.halt_notified:
            notify_trading_halt(reason)
            risk_state.halt_notified = True
        return False, reason

    return True, "OK"


def check_strike_liquidity(option_data):
    """
    option_data: dict like the 'call' or 'put' entries from your market_summary
    (must have 'oi', 'bid', 'ask', 'ltp').
    Returns (allowed: bool, reason: str).
    """
    oi = option_data.get("oi") or 0
    bid = option_data.get("bid") or 0
    ask = option_data.get("ask") or 0
    ltp = option_data.get("ltp") or 0

    if oi < MIN_OPTION_OI:
        return False, f"OI too low ({oi:,.0f} < {MIN_OPTION_OI:,.0f}) — illiquid, reject."

    if ltp <= 0:
        return False, "LTP is zero/invalid — reject."

    spread = ask - bid
    spread_pct = (spread / ltp) * 100 if ltp else 100

    if spread_pct > MAX_BID_ASK_SPREAD_PCT:
        return False, f"Bid-ask spread too wide ({spread_pct:.2f}% > {MAX_BID_ASK_SPREAD_PCT}%) — reject."

    return True, "OK"


def effective_min_confidence():
    """Return the single hard confidence floor for every trade path.

    Confidence must never be relaxed because of scalp quotas, checkpoints,
    trade count, or daily targets. The configured minimum is authoritative.
    """
    return float(MIN_CONFIDENCE_TO_TRADE)

def check_confidence(confidence_score):
    """Rejects signals below the effective minimum confidence (see effective_min_confidence)."""
    if confidence_score is None:
        return False, "No confidence score provided — reject."
    threshold = effective_min_confidence()
    if confidence_score < threshold:
        note = " (relaxed for scalp quota)" if SCALP_MODE_ENABLED and threshold < MIN_CONFIDENCE_TO_TRADE else ""
        return False, f"Confidence {confidence_score} below minimum required ({threshold}){note}."
    return True, "OK"


def check_reward_risk_ratio(entry_price, stop_loss_price, target_price, direction):
    """Rejects trades where the potential reward isn't worth the risk being taken,
    AND rejects trades where stop-loss/target are on the wrong side of entry.

    Uses abs() for the ratio math (magnitude only), but first verifies the
    correct BUY/SELL ordering directionally -- otherwise a stop-loss placed
    above target for a BUY (or below target for a SELL) could still pass a
    magnitude-only reward:risk check even though it's structurally backwards
    (the position could never hit a real target before "stop-loss" fires,
    and if the connectivity is choppy it can sit open indefinitely with no
    valid exit path)."""
    if direction == "BUY":
        if not (stop_loss_price < entry_price < target_price):
            return False, (f"Invalid BUY structure: expected stop_loss ({stop_loss_price}) < entry "
                            f"({entry_price}) < target ({target_price}).")
    elif direction == "SELL":
        if not (target_price < entry_price < stop_loss_price):
            return False, (f"Invalid SELL structure: expected target ({target_price}) < entry "
                            f"({entry_price}) < stop_loss ({stop_loss_price}).")

    risk = abs(entry_price - stop_loss_price)
    reward = abs(target_price - entry_price)
    if risk <= 0:
        return False, "Risk is zero (entry == stop-loss) — cannot compute reward:risk ratio."
    ratio = round(reward / risk, 2)
    min_rr = _min_reward_risk_ratio(_risk_params())
    if ratio < min_rr:
        return False, f"Reward:Risk ratio {ratio} below minimum required ({min_rr})."
    return True, f"Reward:Risk ratio {ratio} OK."


def size_position(entry_price, stop_loss_price, lot_size, capital_multiplier=1.0):
    """
    Given an entry price and stop-loss for one lot of an option contract,
    calculate how many lots fit within current capital (and, if
    ENFORCE_RISK_PCT_CAP is True, also within max risk per trade).
    lot_size MUST be passed explicitly by the caller — fetch it live per index
    via lot_size_fetcher.get_lot_size(instrument_key) rather than assuming a value.

    Always returns a dict with the full diagnostic numbers (risk_per_lot,
    max_risk_allowed, capital_required, capital_available, lots). If lots < 1,
    the trade can't be sized — check the "lots" and "rejection_reason" fields.
    """
    rp = _risk_params()
    max_loss_per_trade_rupees = _max_loss_per_trade_rupees(rp)
    enforce_risk_pct_cap = rp["enforce_risk_pct_cap"]

    risk_per_unit = abs(entry_price - stop_loss_price)
    risk_per_lot = round(risk_per_unit * lot_size, 2)
    capital_per_lot = round(entry_price * lot_size, 2)

    total_capital = get_current_capital()
    max_risk = max_risk_amount()   # already min(risk_pct, max_loss_per_trade_rupees)
    risk_pct_used = rp["scalp_risk_per_trade_pct"] if SCALP_MODE_ENABLED else rp["max_risk_per_trade_pct"]

    if risk_per_lot <= 0:
        return {
            "lots": 0, "lot_size": lot_size, "capital_required": 0, "monetary_risk": 0,
            "risk_per_lot": risk_per_lot, "max_risk_allowed": max_risk,
            "capital_available": total_capital, "capital_required_per_lot": capital_per_lot,
            "rejection_reason": "risk_per_lot is zero or negative (entry == stop-loss?)",
        }

    # Hard rupee ceiling (max_loss_per_trade_rupees) is ALWAYS applied, on top
    # of whatever the %-based cap would allow -- controlled losses first.
    max_lots_by_rupee_cap = int(max_loss_per_trade_rupees // risk_per_lot)
    max_lots_by_risk = int(max_risk // risk_per_lot)
    max_lots_by_capital = int(total_capital // capital_per_lot) if capital_per_lot else 0

    lots = min(max_lots_by_risk, max_lots_by_capital) if enforce_risk_pct_cap else max_lots_by_capital
    lots = min(lots, max_lots_by_rupee_cap)
    # Quality engine may REDUCE deployment, never increase it beyond normal risk sizing.
    try:
        qmult = max(0.0, min(1.0, float(capital_multiplier)))
    except Exception:
        qmult = 1.0
    if lots > 0 and qmult < 1.0:
        lots = max(1, int(lots * qmult))

    if lots < 1:
        if max_lots_by_rupee_cap < 1:
            reason = (f"Risk per lot (₹{risk_per_lot:,.2f}) exceeds the hard max-loss-per-trade "
                      f"ceiling (₹{max_loss_per_trade_rupees:,.2f}).")
        elif enforce_risk_pct_cap and max_lots_by_risk < 1:
            reason = (f"Risk per lot (₹{risk_per_lot:,.2f}) exceeds max risk allowed per trade "
                      f"(₹{max_risk:,.2f}, {risk_pct_used}% of ₹{total_capital:,.2f} capital).")
        else:
            reason = (f"Capital required for 1 lot (₹{capital_per_lot:,.2f}) exceeds available "
                      f"capital (₹{total_capital:,.2f}).")
        return {
            "lots": 0, "lot_size": lot_size, "capital_required": 0, "monetary_risk": 0,
            "risk_per_lot": risk_per_lot, "max_risk_allowed": max_risk,
            "capital_available": total_capital, "capital_required_per_lot": capital_per_lot,
            "rejection_reason": reason,
        }

    return {
        "lots": lots,
        "lot_size": lot_size,
        "capital_required": round(capital_per_lot * lots, 2),
        "monetary_risk": round(risk_per_lot * lots, 2),
        "risk_per_lot": risk_per_lot,
        "max_risk_allowed": max_risk,
        "capital_available": total_capital,
        "capital_required_per_lot": capital_per_lot,
        "rejection_reason": None,
    }


def _recovery_sizing(entry_price: float, target_price: float, lot_size: int, direction: str):
    """Size a recovery trade after the recovery rupee budget is known.

    We choose the largest whole-lot count affordable by capital while keeping
    at least one tick of stop distance. The resulting premium SL is then
    calculated so the total gross stop risk is the previous winning profit.
    """
    budget = current_recovery_profit()
    if budget <= 0:
        return None
    total_capital = get_current_capital()
    if entry_price <= 0 or lot_size <= 0 or total_capital <= 0:
        return None
    capital_per_lot = round(entry_price * lot_size, 2)
    if capital_per_lot <= 0:
        return None

    # Maximum lots affordable, plus a tick-distance constraint so the recovery
    # stop can actually be represented by the option's tick size.
    max_lots_by_capital = int(total_capital // capital_per_lot)
    max_lots_by_tick = int(budget // (0.05 * lot_size))
    lots = min(max_lots_by_capital, max_lots_by_tick)
    if lots < 1:
        return None

    recovery_sl = recovery_stop_for_lots(entry_price, direction, lots, lot_size)
    if recovery_sl is None:
        return None

    risk_per_unit = abs(entry_price - recovery_sl)
    risk_per_lot = round(risk_per_unit * lot_size, 2)
    monetary_risk = round(risk_per_lot * lots, 2)
    if risk_per_lot <= 0 or monetary_risk <= 0 or monetary_risk > budget:
        return None

    capital_required = round(capital_per_lot * lots, 2)
    return {
        "lots": lots,
        "lot_size": lot_size,
        "capital_required": capital_required,
        "monetary_risk": monetary_risk,
        "risk_per_lot": risk_per_lot,
        "max_risk_allowed": budget,
        "capital_available": total_capital,
        "capital_required_per_lot": capital_per_lot,
        "rejection_reason": None,
        "recovery_profit": budget,
        "recovery_stop_loss": recovery_sl,
    }


def target_fit_plan(symbol, entry_price, target_price, lot_size, proposed_lots, direction="BUY"):
    """Return a deterministic plan for how the current qualified setup fits
    the remaining daily NET target. It never lowers confidence/quality gates.

    The planner estimates charges at the strategy target and reports how many
    whole trades of this same size would be needed. It is intentionally a
    planning/logging layer rather than a quota: bad setups are still rejected
    by the normal confidence, liquidity, RR and quality gates.
    """
    try:
        remaining = daily_target_remaining_net()
        qty = max(1, int(lot_size) * max(1, int(proposed_lots)))
        gross = abs(float(target_price) - float(entry_price)) * qty
        charges = compute_option_trade_charges(symbol, float(entry_price), float(target_price), qty).total_charges
        net = gross - charges
        trades_needed = 0 if remaining <= 0 else (int((remaining + max(net, 0.01) - 1e-9) // max(net, 0.01)))
        # ceil without floating-point surprises
        if remaining > 0 and net > 0:
            import math
            trades_needed = math.ceil(remaining / net)
        elif remaining > 0:
            trades_needed = None
        breakdown = compound_daily_target_breakdown() if COMPOUND_DAILY_TARGET_ENABLED else {}
        return {
            "remaining_net_target": round(remaining, 2),
            "estimated_gross_profit": round(gross, 2),
            "estimated_charges": round(charges, 2),
            "estimated_net_profit": round(net, 2),
            "estimated_trades_needed": trades_needed,
            "base_net_target": daily_target_amount(),
            "gross_daily_target": daily_target_gross_required(),
            "compound_enabled": COMPOUND_DAILY_TARGET_ENABLED,
            "opening_capital": breakdown.get("opening_capital"),
            "compound_rate_pct": breakdown.get("rate_pct"),
            "stage_1_target": breakdown.get("stage_1_target"),
            "stage_2_target": breakdown.get("stage_2_target"),
            "compound_stage": breakdown.get("current_stage"),
        }
    except Exception:
        return {
            "remaining_net_target": daily_target_remaining_net(),
            "estimated_gross_profit": None,
            "estimated_charges": None,
            "estimated_net_profit": None,
            "estimated_trades_needed": None,
            "base_net_target": daily_target_amount(),
            "gross_daily_target": daily_target_gross_required(),
            "compound_enabled": COMPOUND_DAILY_TARGET_ENABLED,
        }


def _cap_initial_stop_to_rupee_budget(entry_price: float, stop_loss_price: float,
                                    lot_size: int, direction: str, budget: float,
                                    tick_size: float = 0.05):
    """Clamp a first-trade technical SL so one lot cannot exceed the hard rupee budget.

    This is intentionally applied only when there is no profit-recovery anchor.
    Recovery trades already derive their stop directly from the previous winning
    profit. BUY-only entries are supported; SELL is retained only for legacy callers.
    """
    try:
        entry = float(entry_price)
        stop = float(stop_loss_price)
        lot = int(lot_size)
        cap = float(budget)
        tick = max(float(tick_size or 0.05), 0.05)
    except (TypeError, ValueError):
        return stop_loss_price
    if entry <= 0 or stop <= 0 or lot <= 0 or cap <= 0:
        return stop_loss_price
    max_distance = cap / lot
    ticks = int(max_distance / tick)
    if ticks < 1:
        return None
    max_distance = round(ticks * tick, 2)
    if direction == "BUY":
        capped = round(entry - max_distance, 2)
        return capped if capped > 0 else None
    if direction == "SELL":
        capped = round(entry + max_distance, 2)
        return capped
    return stop_loss_price


def evaluate_trade_proposal(option_data, entry_price, stop_loss_price, target_price, confidence_score, lot_size,
                             direction, trade_quality=None, symbol=None):
    """Final deterministic gate before paper/live execution.

    Order of operations is intentional:
      1) session/daily risk
      2) confidence + reward/risk + liquidity
      3) optional quality gate
      4) position sizing with quality multiplier
      5) optional profit-recovery sizing

    AI/GEMINI output can never bypass these hard controls.
    """
    daily_ok, daily_reason = check_daily_limits()
    if not daily_ok:
        return {"approved": False, "reason": daily_reason, "sizing": None, "trade_quality": trade_quality}

    confidence_ok, confidence_reason = check_confidence(confidence_score)
    if not confidence_ok:
        return {"approved": False, "reason": confidence_reason, "sizing": None, "trade_quality": trade_quality}

    # Never open a short option position. Bearish setups are represented as BUY PUT.
    if direction == "SELL":
        return {"approved": False, "reason": "SELL entry disabled: BUY-only option entries are enabled.", "sizing": None, "trade_quality": trade_quality}

    # First trade: hard ₹600 loss budget. Clamp the local technical stop to a
    # tick-valid level that cannot exceed the budget for one lot. This removes
    # repeated 681/504-vs-600/250 sizing rejections while keeping the rupee cap.
    recovery_budget = current_recovery_profit()
    effective_stop_loss = stop_loss_price
    if recovery_budget <= 0:
        hard_budget = _max_loss_per_trade_rupees(_risk_params())
        capped = _cap_initial_stop_to_rupee_budget(entry_price, stop_loss_price, lot_size, direction, hard_budget)
        if capped is None:
            return {"approved": False, "reason": f"Cannot represent the ₹{hard_budget:,.2f} first-trade SL budget with one option lot.", "sizing": None, "trade_quality": trade_quality}
        if abs(float(capped) - float(stop_loss_price)) > 1e-9:
            effective_stop_loss = capped

    rr_ok, rr_reason = check_reward_risk_ratio(entry_price, effective_stop_loss, target_price, direction)
    if not rr_ok:
        return {"approved": False, "reason": rr_reason, "sizing": None, "trade_quality": trade_quality,
                "effective_stop_loss": effective_stop_loss}

    liquidity_ok, liquidity_reason = check_strike_liquidity(option_data)
    if not liquidity_ok:
        return {"approved": False, "reason": liquidity_reason, "sizing": None, "trade_quality": trade_quality}

    quality_multiplier = 1.0
    if trade_quality is not None:
        if not trade_quality.get("approved", False):
            reasons = trade_quality.get("reasons") or ["quality gate rejected"]
            return {
                "approved": False,
                "reason": "Quality gate rejected: " + "; ".join(reasons[-3:]),
                "sizing": None,
                "trade_quality": trade_quality,
            }
        try:
            quality_multiplier = max(0.0, min(1.0, float(trade_quality.get("capital_multiplier", 1.0))))
        except (TypeError, ValueError):
            quality_multiplier = 1.0

    # Recovery mode is a separate capital-preservation mechanism. Its sizing
    # must still obey the quality multiplier; it can never enlarge normal risk.
    if recovery_budget > 0:
        sizing = _recovery_sizing(entry_price, target_price, lot_size, direction)
        if sizing is None:
            return {
                "approved": False,
                "reason": (f"Profit-recovery sizing failed: previous winning profit "
                           f"₹{recovery_budget:,.2f} cannot be represented safely with the selected option/lot size."),
                "sizing": None,
                "trade_quality": trade_quality,
            }
        if quality_multiplier < 1.0:
            sizing["lots"] = max(1, int(sizing["lots"] * quality_multiplier))
            sizing["capital_required"] = round(sizing["capital_required_per_lot"] * sizing["lots"], 2)
            sizing["monetary_risk"] = round(sizing["risk_per_lot"] * sizing["lots"], 2)
            if sizing["monetary_risk"] > recovery_budget:
                sizing["lots"] = max(1, int(recovery_budget // sizing["risk_per_lot"]))
                sizing["capital_required"] = round(sizing["capital_required_per_lot"] * sizing["lots"], 2)
                sizing["monetary_risk"] = round(sizing["risk_per_lot"] * sizing["lots"], 2)
        sizing["quality_score"] = trade_quality.get("score") if trade_quality else None
        sizing["quality_grade"] = trade_quality.get("grade") if trade_quality else None
        sizing["capital_multiplier"] = quality_multiplier
        sizing["daily_target_plan"] = target_fit_plan(
            symbol or option_data.get("symbol") or option_data.get("underlying") or "NIFTY",
            entry_price, target_price, lot_size, sizing.get("lots", 1), direction
        )
        actual_sl = sizing.get("recovery_stop_loss")
        actual_rr_ok, actual_rr_reason = check_reward_risk_ratio(entry_price, actual_sl, target_price, direction)
        if not actual_rr_ok:
            return {"approved": False, "reason": actual_rr_reason, "sizing": sizing, "trade_quality": trade_quality}
        return {"approved": True, "reason": "OK", "sizing": sizing, "trade_quality": trade_quality,
                "effective_stop_loss": effective_stop_loss}

    # MAX-CAPITAL policy: use the maximum whole-lot deployment that is
    # affordable and within the hard SL/risk budget. Quality scoring may
    # block a trade, but it must not silently under-deploy capital after the
    # trade has already passed the quality gate.
    sizing = size_position(entry_price, effective_stop_loss, lot_size, capital_multiplier=1.0)
    if sizing["lots"] < 1:
        return {"approved": False, "reason": sizing["rejection_reason"], "sizing": sizing, "trade_quality": trade_quality}
    sizing["quality_score"] = trade_quality.get("score") if trade_quality else None
    sizing["quality_grade"] = trade_quality.get("grade") if trade_quality else None
    sizing["capital_multiplier"] = quality_multiplier
    sizing["daily_target_plan"] = target_fit_plan(
        symbol or option_data.get("symbol") or option_data.get("underlying") or "NIFTY",
        entry_price, target_price, lot_size, sizing.get("lots", 1), direction
    )
    return {"approved": True, "reason": "OK", "sizing": sizing, "trade_quality": trade_quality,
            "effective_stop_loss": effective_stop_loss}

