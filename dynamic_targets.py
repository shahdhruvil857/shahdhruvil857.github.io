"""
Dynamic option target/stop engine.

Targets are derived from the current index structure, ATR, selected option
delta/IV and nearby option-chain OI walls. No fixed 5/10/20 premium offsets
are used.
"""
from math import isfinite


def _num(v):
    try:
        x = float(v)
        return x if isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _nearest_wall(chain, spot, direction, option_type):
    """Return the nearest meaningful OI wall in the profitable direction."""
    strikes = (chain or {}).get("strikes") or []
    candidates = []
    for row in strikes:
        strike = _num(row.get("strike"))
        if strike is None:
            continue
        leg = row.get("call" if option_type == "CALL" else "put") or {}
        oi = _num(leg.get("oi")) or 0
        if oi <= 0:
            continue
        if direction == "BUY" and strike > spot:
            candidates.append((strike, oi))
        elif direction == "SELL" and strike < spot:
            candidates.append((strike, oi))
    if not candidates:
        return None
    # Prefer the closest wall; OI is used as a tie breaker.
    return sorted(candidates, key=lambda x: (abs(x[0] - spot), -x[1]))[0][0]


def _swing_level(candles, direction, spot):
    if not candles:
        return None
    recent = candles[-30:]
    vals = []
    if direction == "BUY":
        vals = [_num(c.get("high")) for c in recent]
        vals = [x for x in vals if x is not None and x > spot]
        return min(vals) if vals else None
    vals = [_num(c.get("low")) for c in recent]
    vals = [x for x in vals if x is not None and x < spot]
    return max(vals) if vals else None


def calculate_dynamic_levels(entry_price, direction, indicators=None,
                             option_data=None, option_chain=None, candles=None):
    """
    Returns option-premium levels:
      stop_loss, target_price_1, target_price_2, target_price_3

    The underlying ATR/structure is translated into option-premium movement
    through the selected option's delta. IV expands the risk estimate when
    volatility is elevated. OI walls and recent swing structure constrain T3.
    """
    entry = _num(entry_price)
    if entry is None or entry <= 0:
        raise ValueError("entry_price must be positive")

    direction = str(direction).upper()
    if direction not in ("BUY", "SELL"):
        raise ValueError("direction must be BUY or SELL")

    indicators = indicators or {}
    option_data = option_data or {}
    option_chain = option_chain or {}

    atr_value = _num(indicators.get("atr14"))
    delta = abs(_num(option_data.get("delta")) or 0.5)
    iv = _num(option_data.get("iv")) or 0.0
    spot = _num(option_chain.get("spot_price"))

    # Underlying volatility translated through option delta.
    atr_premium = (atr_value or 0.0) * delta
    iv_factor = 1.0 + _clamp(iv / 100.0, 0.0, 1.0) * 0.50

    # A premium-risk estimate that adapts to the actual option price and
    # underlying volatility. This is deliberately a percentage/risk model,
    # not a fixed point offset.
    risk = max(entry * 0.025, atr_premium * 0.55 * iv_factor)
    risk = min(risk, entry * 0.30)

    # Market-structure room from recent candles and OI walls.
    structural_room = None
    if spot is not None:
        swing = _swing_level(candles, direction, spot)
        wall = _nearest_wall(option_chain, spot, direction,
                             str(option_data.get("option_type") or "CALL"))
        distances = [abs(x - spot) for x in (swing, wall) if x is not None and abs(x - spot) > 0]
        if distances:
            structural_room = min(distances) * delta

    # T1/T2/T3 are progressive fractions of the available structural/volatility
    # opportunity. They are calculated fresh for every trade.
    base_reward = max(risk * 1.35, atr_premium * 0.80 if atr_premium else 0.0)
    if structural_room:
        base_reward = min(max(base_reward, structural_room * 0.35), structural_room * 0.85)

    t1_move = max(risk * 1.10, base_reward * 0.45)
    t2_move = max(t1_move + risk * 0.60, base_reward * 0.72)
    t3_move = max(t2_move + risk * 0.60, base_reward)

    # Keep the ladder inside a sensible fraction of premium so targets remain
    # reachable for low-priced options.
    t3_move = min(t3_move, entry * 0.80)
    t2_move = min(t2_move, t3_move * 0.82)
    t1_move = min(t1_move, t2_move * 0.70)

    # Enforce strict ordering after all clamps.
    minimum_step = max(entry * 0.005, 0.05)
    t1_move = max(t1_move, minimum_step)
    t2_move = max(t2_move, t1_move + minimum_step)
    t3_move = max(t3_move, t2_move + minimum_step)

    if direction == "BUY":
        sl = round(max(entry - risk, entry * 0.50), 2)
        t1 = round(entry + t1_move, 2)
        t2 = round(entry + t2_move, 2)
        t3 = round(entry + t3_move, 2)
    else:
        sl = round(entry + risk, 2)
        t1 = round(entry - t1_move, 2)
        t2 = round(entry - t2_move, 2)
        t3 = round(entry - t3_move, 2)

    return {
        "stop_loss": sl,
        "target_price_1": t1,
        "target_price_2": t2,
        "target_price_3": t3,
        "target_price": t3,
        "risk_per_unit": round(abs(entry - sl), 4),
        "source": "dynamic_market_option_chain",
        "inputs": {
            "atr14": atr_value,
            "option_delta": delta,
            "option_iv": iv,
            "spot_price": spot,
            "nearest_oi_wall": _nearest_wall(
                option_chain, spot, direction,
                str(option_data.get("option_type") or "CALL")
            ) if spot is not None else None,
        },
    }


def calculate_capital_target_ladder(entry_price, balance, quantity, direction="BUY"):
    """Build the user's capital-based two-target plan.

    T2 = 4% of latest balance.
    T1 = 70% of T2 (2.8% of latest balance).
    At 80% progress from entry to T2, T1 becomes the protected SL.
    T2 is the final full-exit target.
    """
    try:
        entry=float(entry_price); bal=float(balance); qty=int(quantity)
    except (TypeError, ValueError):
        return None
    if entry <= 0 or bal <= 0 or qty <= 0:
        return None
    t2_profit=round(bal*0.04, 2)
    t1_profit=round(t2_profit*0.70, 2)
    t2_move=t2_profit/qty
    t1_move=t1_profit/qty
    prelock_move=t2_move*0.80
    tick=0.05
    def rt(x): return round(round(x/tick)*tick,2)
    if direction == "BUY":
        t1=rt(entry+t1_move); t2=rt(entry+t2_move); pre=rt(entry+prelock_move)
    else:
        t1=rt(entry-t1_move); t2=rt(entry-t2_move); pre=rt(entry-prelock_move)
    return {
        "target_price_1": t1,
        "target_price_2": t2,
        "target_price_3": None,
        "target_price": t2,
        "pre_t2_lock_price": pre,
        "t1_profit_rupees": t1_profit,
        "t2_profit_rupees": t2_profit,
        "t1_percent_of_t2": 70.0,
        "pre_t2_lock_percent": 80.0,
        "balance": round(bal,2),
        "quantity": qty,
    }
