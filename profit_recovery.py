"""Persistent profit-recovery risk state.

Rule:
- After a profitable closed trade, 80% of its NET profit becomes the rupee loss
  budget for the next trade.
- If that next trade loses, the last winning profit remains the recovery budget.
- If a later trade wins, the new winning NET profit replaces the recovery budget.
- No winning trade yet => normal local/technical SL is used.

The state is persisted so a dashboard refresh/restart does not reset the plan.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

STATE_FILE = Path(__file__).resolve().parent / "profit_recovery_state.json"
DEFAULT_TICK = 0.05


def _default_state() -> dict:
    return {
        "recovery_profit": 0.0,
        "source_trade_id": None,
        "source_trade_profit": 0.0,
        "updated_at": None,
    }


def load_state() -> dict:
    if not STATE_FILE.exists():
        return _default_state()
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        out = _default_state()
        out.update(data if isinstance(data, dict) else {})
        out["recovery_profit"] = max(0.0, float(out.get("recovery_profit") or 0.0))
        # Migrate legacy states that stored the full winning profit as the
        # recovery budget. New states store exactly 80% of that profit.
        source_profit = max(0.0, float(out.get("source_trade_profit") or 0.0))
        if source_profit > 0 and abs(out["recovery_profit"] - source_profit) < 0.01:
            out["recovery_profit"] = round(source_profit * 0.80, 2)
            try:
                _save_state(out)
            except Exception:
                pass
        return out
    except Exception:
        return _default_state()


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="profit_recovery_", suffix=".tmp", dir=str(STATE_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_FILE)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def current_recovery_profit() -> float:
    return round(load_state()["recovery_profit"], 2)


def record_closed_trade(net_pnl: float, trade_id: str | None = None) -> float:
    """Update the recovery anchor only after a winning trade.

    Losing trades deliberately do NOT replace the anchor: the next trade keeps
    trying to recover the last successful trade's profit amount.
    """
    pnl = round(float(net_pnl or 0.0), 2)
    state = load_state()
    if pnl > 0:
        # Only 80% of the latest winning NET profit is available as the next
        # trade's maximum loss budget. Keep the full win separately for audit.
        state["recovery_profit"] = round(pnl * 0.80, 2)
        state["source_trade_profit"] = pnl
        state["source_trade_id"] = trade_id
        state["updated_at"] = datetime.now().isoformat()
        _save_state(state)
    return round(float(state.get("recovery_profit") or 0.0), 2)


def clear_anchor() -> None:
    _save_state(_default_state())


def recovery_stop_for_lots(entry_price: float, direction: str, lots: int, lot_size: int,
                           tick_size: float = DEFAULT_TICK) -> float | None:
    """Return an option-premium SL that caps gross loss at the recovery profit.

    The caller chooses the lot count first. The stop distance is then derived
    from the fixed rupee recovery budget. Returns None when no recovery anchor
    exists or when a valid tick-sized stop cannot be created.
    """
    budget = current_recovery_profit()
    if budget <= 0 or entry_price <= 0 or lots <= 0 or lot_size <= 0:
        return None

    quantity = lots * lot_size
    distance = budget / quantity
    tick = max(float(tick_size or DEFAULT_TICK), DEFAULT_TICK)
    # Floor to the nearest tick so the theoretical gross loss never exceeds
    # the stored recovery budget due to tick rounding.
    ticks = int(distance / tick)
    if ticks < 1:
        return None
    distance = round(ticks * tick, 2)

    if direction == "BUY":
        stop = round(entry_price - distance, 2)
        return stop if stop > 0 else None
    if direction == "SELL":
        return round(entry_price + distance, 2)
    return None
