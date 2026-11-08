"""Regression tests for the universal strategy-owned T1/T2/T3 profit lock."""
import sys
import types

# paper_trading imports runtime modules; provide lightweight stubs so this
# state-machine test does not need broker/network credentials.
for name in ("risk_management", "capital_manager", "trade_logger", "ntfy_notifier"):
    if name not in sys.modules:
        m = types.ModuleType(name)
        if name == "risk_management":
            m.risk_state = object()
        elif name == "capital_manager":
            m.get_current_capital = lambda: 100000
            m.update_capital = lambda x: 100000 + x
        else:
            def _noop(*args, **kwargs):
                return None
            m.__getattr__ = lambda attr: _noop
        sys.modules[name] = m

import paper_trading as pt


def pos():
    return {
        "trade_id": "T",
        "order_id": "O",
        "entry_time": "2026-08-19T10:00:00+05:30",
        "strategy": "TEST",
        "direction": "BUY",
        "entry_price": 100.0,
        "stop_loss": 80.0,
        "original_stop_loss": 80.0,
        "target_price": 140.0,
        "target_price_1": 110.0,
        "target_price_2": 120.0,
        "target_price_3": 140.0,
        "highest_target_reached": 0,
        "locked_target_level": None,
        "target_lock_active": False,
        "target_lock_history": [],
        "manual_exit_only": False,
        "sl_updates": 0,
    }


def sl_hit(p, ltp):
    return ltp <= p["stop_loss"] if p["direction"] == "BUY" else ltp >= p["stop_loss"]


p = pos()
p, changed = pt._advance_target_lock("T", p, 111)
assert changed and p["stop_loss"] == 110 and p["highest_target_reached"] == 1
assert not sl_hit(p, 111)
assert sl_hit(p, 108)

p = pos()
for ltp in (110, 115, 120, 130):
    p, _ = pt._advance_target_lock("T", p, ltp)
assert p["stop_loss"] == 120 and p["highest_target_reached"] == 2
assert sl_hit(p, 119)

p = pos()
p, changed = pt._advance_target_lock("T", p, 150)
assert changed and p["stop_loss"] == 140 and p["highest_target_reached"] == 3
assert not sl_hit(p, 150)
assert sl_hit(p, 139)

# Exact target touch must not immediately close in the same management tick;
# it locks first. A later tick at/below the locked level is the protected exit.
p = pos()
p, changed = pt._advance_target_lock("T", p, 110)
assert changed and p["stop_loss"] == 110

# Lock levels can only move in the profitable direction.
p = pos()
p, _ = pt._advance_target_lock("T", p, 120)
locked = p["stop_loss"]
p, changed = pt._advance_target_lock("T", p, 115)
assert not changed and p["stop_loss"] == locked

print("ALL UNIVERSAL PROFIT-LOCK TESTS PASSED")
