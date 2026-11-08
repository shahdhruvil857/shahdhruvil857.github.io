"""
Backtests proposed rule changes (confidence threshold, reward:risk ratio)
against your ACTUAL decision + trade history, before changing live behavior.

IMPORTANT — honest limitation: this does NOT replay historical price paths.
It only has decisions_log.jsonl (every GEMINI decision, with entry/SL/target
at that moment) and trade_history.csv (the trades that actually got opened
and their real outcome). So it can tell you:
  - How many of your past BUY/SELL signals would have been filtered OUT by
    a new confidence/R:R rule (fewer trades = fewer chances, both good and bad)
  - For signals that DID become real trades, whether they'd have passed the
    new rule, cross-referenced against what that trade's actual P&L was
It CANNOT tell you what would have happened to a REJECTED signal if it had
been taken instead — that needs true price-path replay, which isn't stored.
Treat this as a sanity check on how much the new rules would have changed
your trade *frequency*, using real outcomes where you have them -- not a
full profit/loss simulation.

Usage:
    python backtest.py                          # use current config.py thresholds
    python backtest.py --confidence 80 --rr 2.0  # test different thresholds
"""

import argparse
import csv
import json
import os
from collections import defaultdict

from config import DECISIONS_LOG, TRADE_HISTORY_CSV, MIN_CONFIDENCE_TO_TRADE, MIN_REWARD_RISK_RATIO


def load_decisions():
    if not os.path.exists(DECISIONS_LOG):
        return []
    decisions = []
    with open(DECISIONS_LOG, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                decisions.append(json.loads(line))
    return decisions


def load_trades_by_entry():
    """Index actual trades by (Symbol, Entry price) for rough cross-referencing."""
    if not os.path.exists(TRADE_HISTORY_CSV):
        return {}
    index = defaultdict(list)
    with open(TRADE_HISTORY_CSV, "r", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = (row["Symbol"], row["Entry"])
            index[key].append(row)
    return index


def reward_risk_ratio(entry, sl, target):
    risk = abs(entry - sl)
    reward = abs(target - entry)
    if risk <= 0:
        return None
    return round(reward / risk, 2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--confidence", type=float, default=MIN_CONFIDENCE_TO_TRADE,
                         help=f"Confidence threshold to test (default: config.py value = {MIN_CONFIDENCE_TO_TRADE})")
    parser.add_argument("--rr", type=float, default=MIN_REWARD_RISK_RATIO,
                         help=f"Reward:Risk ratio threshold to test (default: config.py value = {MIN_REWARD_RISK_RATIO})")
    args = parser.parse_args()

    decisions = load_decisions()
    trades_by_entry = load_trades_by_entry()

    actionable = [d for d in decisions if d["decision"] in ("BUY", "SELL")]
    print(f"Total decisions: {len(decisions)}  |  Actionable (BUY/SELL): {len(actionable)}")
    print(f"Testing thresholds: confidence >= {args.confidence}, reward:risk >= {args.rr}\n")

    passed, failed_confidence, failed_rr, failed_both = [], [], [], []

    for d in actionable:
        conf = d.get("confidence_score")
        entry, sl, target = d.get("entry_price"), d.get("stop_loss"), d.get("target_price")
        rr = reward_risk_ratio(entry, sl, target) if None not in (entry, sl, target) else None

        conf_ok = conf is not None and conf >= args.confidence
        rr_ok = rr is not None and rr >= args.rr

        if conf_ok and rr_ok:
            passed.append((d, rr))
        elif not conf_ok and not rr_ok:
            failed_both.append((d, rr))
        elif not conf_ok:
            failed_confidence.append((d, rr))
        else:
            failed_rr.append((d, rr))

    print(f"Would PASS both filters:        {len(passed)}")
    print(f"Would FAIL confidence only:      {len(failed_confidence)}")
    print(f"Would FAIL reward:risk only:     {len(failed_rr)}")
    print(f"Would FAIL both:                 {len(failed_both)}")

    print("\n--- Signals that WOULD have passed (these are the ones the new rules keep) ---")
    for d, rr in passed:
        matched_trades = trades_by_entry.get((d.get("instrument"), str(d.get("entry_price"))), [])
        outcome = f"-> actual P&L: {matched_trades[0]['P&L']}" if matched_trades else "-> (no matching trade recorded)"
        print(f"  [{d['timestamp'][:19]}] {d['instrument']} {d['decision']} strike={d.get('selected_strike')} "
              f"conf={d.get('confidence_score')} R:R={rr} {outcome}")

    print("\n--- Signals that WOULD have been filtered OUT (fewer of these = fewer weak trades, "
          "but also fewer chances if some would have won) ---")
    for d, rr in (failed_confidence + failed_rr + failed_both):
        print(f"  [{d['timestamp'][:19]}] {d['instrument']} {d['decision']} strike={d.get('selected_strike')} "
              f"conf={d.get('confidence_score')} R:R={rr}")

    print("\nReminder: rejected signals above have NO real outcome recorded (they were never traded either "
          "way), so this shows filter impact on trade FREQUENCY, not a profit simulation.")


if __name__ == "__main__":
    main()
