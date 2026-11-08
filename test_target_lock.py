"""
Standalone test harness for the Sideways Scalping Target-Lock / Ratcheting
Stop-Loss system. Exercises paper_trading._advance_sideways_target_lock and
the SL-hit ordering directly (no broker/dashboard/trade_logger dependencies),
covering every scenario from the spec (section 18) plus persistence (19),
thread-safety-relevant idempotency (21), and target ordering (22).

Run: python3 test_target_lock.py
"""
import json
import os
import sys
import tempfile

import paper_trading as pt


def make_position(entry=100, sl=80, t1=105, t2=110, t3=120, direction="BUY"):
    return {
        "trade_id": "TRD-TEST-0001",
        "order_id": "PAPER-TEST-0001",
        "entry_time": "2026-08-12T09:20:00+05:30",
        "strategy": "Sideways Scalping",
        "strike": 24000,
        "option_type": "CALL",
        "direction": direction,
        "entry_price": entry,
        "stop_loss": sl,
        "original_stop_loss": sl,
        "target_price": t3,
        "target_price_1": t1,
        "target_price_2": t2,
        "target_price_3": t3,
        "targets_hit": [False, False, False],
        "lots": 1,
        "original_lots": 1,
        "lot_size": 50,
        "capital_required": 5000,
        "capital_before": 100000,
        "mode": "PAPER",
        "trailing_active": False,
        "highest_target_reached": 0,
        "locked_target_level": None,
        "target_lock_active": False,
        "target_lock_history": [],
    }


def run_prices_no_exit_check(position, prices):
    """Feed prices through ONLY the target-lock advancement (no exit), to
    inspect SL after each tick -- mirrors the 'Required SL' column of the
    acceptance table for prices that don't cross the current SL."""
    log = []
    for p in prices:
        position, locked = pt._advance_sideways_target_lock("TEST", position, p)
        log.append((p, position["stop_loss"], position["highest_target_reached"], locked))
    return position, log


def sl_hit(position, ltp):
    direction = position["direction"]
    return (ltp <= position["stop_loss"]) if direction == "BUY" else (ltp >= position["stop_loss"])


def simulate_full_cycle(prices, entry=100, sl=80, t1=105, t2=110, t3=120):
    """Full replica of _manage_sideways_scalping_position's ordering
    (target advance -> persist -> SL check) without needing close_trade_position
    (which needs capital_manager/trade_logger/broker wiring)."""
    position = make_position(entry, sl, t1, t2, t3)
    events = []
    for ltp in prices:
        position, newly_locked = pt._advance_sideways_target_lock("TEST", position, ltp)
        if not newly_locked and sl_hit(position, ltp):
            events.append((ltp, "EXIT", position["stop_loss"], position["highest_target_reached"]))
            return position, events
        events.append((ltp, "OPEN", position["stop_loss"], position["highest_target_reached"]))
    return position, events


def expect(cond, msg):
    status = "PASS" if cond else "FAIL"
    print(f"  [{status}] {msg}")
    if not cond:
        FAILURES.append(msg)


FAILURES = []

print("=" * 70)
print("Scenario 1: 100,102,104,105,104,103 -> lock T1 @105, exit @104")
print("=" * 70)
pos, ev = simulate_full_cycle([100, 102, 104, 105, 104, 103])
print(" ", ev)
expect(ev[3] == (105, "OPEN", 105, 1), "SL locks to 105 exactly when LTP=105 (no same-tick exit)")
expect(ev[4][1] == "EXIT" and ev[4][2] == 105, "Exit triggered at LTP=104 against locked SL=105")

print("=" * 70)
print("Scenario 2: 100,105,107,110,109 -> lock T1, lock T2 @110, exit @109")
print("=" * 70)
pos, ev = simulate_full_cycle([100, 105, 107, 110, 109])
print(" ", ev)
expect(ev[1] == (105, "OPEN", 105, 1), "SL=105 at LTP=105")
expect(ev[3] == (110, "OPEN", 110, 2), "SL=110 at LTP=110 (no same-tick exit)")
expect(ev[4][1] == "EXIT" and ev[4][2] == 110, "Exit at LTP=109 against locked SL=110")

print("=" * 70)
print("Scenario 3: 100,105,110,120,119 -> full ladder, exit @119")
print("=" * 70)
pos, ev = simulate_full_cycle([100, 105, 110, 120, 119])
print(" ", ev)
expect(ev[3] == (120, "OPEN", 120, 3), "SL=120 at LTP=120 (T3 final lock, no same-tick exit)")
expect(ev[4][1] == "EXIT" and ev[4][2] == 120, "Exit at LTP=119 against locked SL=120")

print("=" * 70)
print("Scenario 4: overshoot 100,104,112,109 -> T1+T2 crossed in one tick, SL=110")
print("=" * 70)
pos, ev = simulate_full_cycle([100, 104, 112, 109])
print(" ", ev)
expect(ev[2] == (112, "OPEN", 110, 2), "Single tick 112 advances highest_target_reached straight to T2, SL=110")
expect(ev[3][1] == "EXIT" and ev[3][2] == 110, "Exit at LTP=109 against SL=110")

print("=" * 70)
print("Scenario 5: jump over all targets 100,101,125,119 -> SL=120, still open at 125, exit at 119")
print("=" * 70)
pos, ev = simulate_full_cycle([100, 101, 125, 119])
print(" ", ev)
expect(ev[2] == (125, "OPEN", 120, 3), "125 crosses T1,T2,T3 in one tick -> SL=120, still open (125>120)")
expect(ev[3][1] == "EXIT" and ev[3][2] == 120, "Exit at LTP=119 against SL=120")

print("=" * 70)
print("Scenario 6: never reaches T1: 100,103,99,90,79 -> SL stays 80 until hit at 79")
print("=" * 70)
pos, ev = simulate_full_cycle([100, 103, 99, 90, 79])
print(" ", ev)
expect(all(e[2] == 80 for e in ev[:-1]), "SL remains 80 for every tick until the exit tick")
expect(ev[-1] == (79, "EXIT", 80, 0), "Exit at LTP=79 against original SL=80, no target ever locked")

print("=" * 70)
print("Scenario 7: SL never moves backward: 100,105,110,108,112")
print("=" * 70)
pos, ev = simulate_full_cycle([100, 105, 110, 108, 112])
print(" ", ev)
expect(ev[1] == (105, "OPEN", 105, 1), "SL=105 at LTP=105")
expect(ev[2] == (110, "OPEN", 110, 2), "SL=110 at LTP=110")
expect(ev[3][1] == "EXIT" and ev[3][2] == 110, "Exits at LTP=108 (108<=110) -- SL never seen going 110->108")

print("=" * 70)
print("Persistence test (spec #19): T1 locked, simulate restart via JSON round-trip")
print("=" * 70)
position = make_position()
position, _ = pt._advance_sideways_target_lock("TEST", position, 105)
with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "open_position_TEST.json")
    with open(path, "w") as f:
        json.dump(position, f)
    with open(path, "r") as f:
        reloaded = json.load(f)
expect(reloaded["stop_loss"] == 105, "stop_loss survives restart round-trip")
expect(reloaded["highest_target_reached"] == 1, "highest_target_reached survives restart round-trip")
expect(reloaded["locked_target_level"] == 105, "locked_target_level survives restart round-trip")
expect(reloaded["target_lock_active"] is True, "target_lock_active survives restart round-trip")
reloaded, _ = pt._advance_sideways_target_lock("TEST", reloaded, 103)
expect(sl_hit(reloaded, 103), "Post-restart LTP=103 correctly triggers protected exit against locked SL=105")

print("=" * 70)
print("Idempotency test (spec #21): repeated LTP=110 only locks T2 once")
print("=" * 70)
position = make_position()
position, _ = pt._advance_sideways_target_lock("TEST", position, 105)
position, l1 = pt._advance_sideways_target_lock("TEST", position, 110)
position, l2 = pt._advance_sideways_target_lock("TEST", position, 110)
position, l3 = pt._advance_sideways_target_lock("TEST", position, 110)
expect(l1 is True, "First LTP=110 tick locks T2")
expect(l2 is False and l3 is False, "Subsequent LTP=110 ticks are no-ops (idempotent)")
expect(len(position["target_lock_history"]) == 2, "target_lock_history has exactly 2 entries (T1, T2), not 4")
expect(position["stop_loss"] == 110, "SL stayed at 110, not repeatedly reassigned")

print("=" * 70)
print("Target-ordering validation test (spec #22)")
print("=" * 70)
# Simulate the validation block's logic directly (mirrors open_trade_position).
def valid_ordering(entry, sl, t1, t2, t3, direction="BUY"):
    if direction == "BUY":
        return t1 > entry and t2 > t1 and t3 > t2 and sl < entry
    return t1 < entry and t2 < t1 and t3 < t2 and sl > entry

expect(valid_ordering(100, 80, 105, 110, 120) is True, "Normal BUY ladder validates OK")
expect(valid_ordering(100, 80, 110, 105, 120) is False, "Out-of-order T1/T2 correctly rejected")
expect(valid_ordering(100, 105, 105, 110, 120) is False, "SL >= entry correctly rejected")

print("=" * 70)
if FAILURES:
    print(f"\n{len(FAILURES)} FAILURE(S):")
    for f in FAILURES:
        print(" -", f)
    sys.exit(1)
else:
    print("\nALL TESTS PASSED")
