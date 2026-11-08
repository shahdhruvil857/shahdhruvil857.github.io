"""
Daily review report for the trading pipeline.

Reads decisions_log.jsonl, closed_trades.csv (falls back to the older
trade_history.csv if the richer file doesn't exist yet), and prints a full
professional summary -- then writes daily_report.csv with the day's
headline numbers.

Run it in the same folder as your logs:
    python daily_report.py
Optional: filter to a single day, format DD-MM (matches the CSV logs):
    python daily_report.py 04-08
"""

import json
import csv
import math
import os
import sys
from collections import Counter
from datetime import datetime, timezone, timedelta

from capital_manager import get_current_capital
from config import (
    DECISIONS_LOG, TRADE_HISTORY_CSV, DAILY_REPORT_CSV, CLOSED_TRADES_CSV,
    DEFAULT_STARTING_CAPITAL, INSTRUMENTS, IST,
)

DAILY_REPORT_HEADERS = [
    "Date", "Opening Capital", "Closing Capital", "Total Decisions", "BUY", "WAIT", "EXIT",
    "Closed Trades", "Winning Trades", "Losing Trades", "Win Rate %", "Profit Factor",
    "Average Confidence", "Average Holding Time (min)", "Net PnL", "Gross Profit", "Gross Loss",
    "Largest Winner", "Largest Loser", "Maximum Drawdown", "Sharpe Ratio", "Expectancy",
    "Average RR", "Capital Used", "Ending Capital", "ROI %",
]


def target_date():
    if len(sys.argv) > 1:
        return sys.argv[1]
    return datetime.now(IST).strftime("%d-%m")


# ---------------- loading ----------------

def load_decisions(day_ddmm):
    """decisions_log.jsonl timestamps are full ISO -- match on DD-MM within today's/any year."""
    if not os.path.exists(DECISIONS_LOG):
        return []
    rows = []
    with open(DECISIONS_LOG, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            ts = datetime.fromisoformat(rec["timestamp"])
            if ts.strftime("%d-%m") == day_ddmm:
                rows.append(rec)
    return rows


def load_closed_trades(day_ddmm):
    """Prefers the rich closed_trades.csv; falls back to the legacy
    trade_history.csv (Date, Symbol, Entry, Exit, Lots, P&L, Capital) if the
    richer file isn't present yet (e.g. right after upgrading)."""
    if os.path.exists(CLOSED_TRADES_CSV):
        rows = []
        with open(CLOSED_TRADES_CSV, "r", newline="", encoding="utf-8") as f:
            for rec in csv.DictReader(f):
                try:
                    entry_time = datetime.fromisoformat(rec["EntryTime"])
                except (KeyError, ValueError, TypeError):
                    continue
                if entry_time.strftime("%d-%m") == day_ddmm:
                    rows.append(rec)
        if rows:
            return rows, "rich"

    if os.path.exists(TRADE_HISTORY_CSV):
        rows = []
        with open(TRADE_HISTORY_CSV, "r", newline="", encoding="utf-8") as f:
            for rec in csv.DictReader(f):
                if rec["Date"] == day_ddmm:
                    rows.append(rec)
        return rows, "legacy"

    return [], "rich"


# ---------------- metrics ----------------

def _sharpe_ratio(pnls):
    """Simple per-trade Sharpe proxy: mean(pnl) / stdev(pnl), unannualized --
    useful as a same-day relative risk-adjusted-return signal, not a
    textbook annualized Sharpe (too few trades/day for that to be meaningful)."""
    if len(pnls) < 2:
        return 0.0
    mean = sum(pnls) / len(pnls)
    variance = sum((p - mean) ** 2 for p in pnls) / (len(pnls) - 1)
    stdev = math.sqrt(variance)
    return round(mean / stdev, 3) if stdev else 0.0


def _max_drawdown_from_equity(pnls, opening_capital):
    """Walks the equity curve trade-by-trade and returns the largest peak-to-trough drop."""
    equity = opening_capital
    peak = opening_capital
    max_dd = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    return round(max_dd, 2)


def _holding_minutes(duration_str):
    """Parses 'Hh Mm Ss' back into total minutes (float)."""
    try:
        parts = duration_str.replace("h", "").replace("m", "").replace("s", "").split()
        h, m, s = (int(x) for x in parts)
        return h * 60 + m + s / 60
    except Exception:
        return None


def compute_trade_metrics(trades, fmt):
    if not trades:
        return None

    if fmt == "rich":
        net_pnls = [float(t["NetPnL"]) for t in trades if t.get("NetPnL") not in (None, "")]
        confidences = [float(t["Confidence"]) for t in trades if t.get("Confidence") not in (None, "")]
        rrs = [float(t["RiskRewardRatio"]) for t in trades if t.get("RiskRewardRatio") not in (None, "")]
        holding_minutes = [m for t in trades if (m := _holding_minutes(t.get("Duration", ""))) is not None]
        by_instrument = Counter(t["Instrument"] for t in trades)
    else:  # legacy trade_history.csv
        net_pnls = [float(t["P&L"]) for t in trades]
        confidences, rrs, holding_minutes = [], [], []
        by_instrument = Counter(t["Symbol"] for t in trades)

    wins = [p for p in net_pnls if p > 0]
    losses = [p for p in net_pnls if p <= 0]

    gross_profit = round(sum(wins), 2)
    gross_loss = round(sum(losses), 2)
    net_profit = round(sum(net_pnls), 2)
    win_rate = round((len(wins) / len(net_pnls)) * 100, 2) if net_pnls else 0
    profit_factor = round(gross_profit / abs(gross_loss), 2) if gross_loss else (float("inf") if gross_profit else 0)

    avg_win = (gross_profit / len(wins)) if wins else 0
    avg_loss = (abs(gross_loss) / len(losses)) if losses else 0
    win_prob = len(wins) / len(net_pnls) if net_pnls else 0
    expectancy = round(win_prob * avg_win - (1 - win_prob) * avg_loss, 2)

    return {
        "count": len(net_pnls),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "net_profit": net_profit,
        "profit_factor": profit_factor,
        "largest_winner": round(max(net_pnls), 2),
        "largest_loser": round(min(net_pnls), 2),
        "avg_confidence": round(sum(confidences) / len(confidences), 1) if confidences else None,
        "avg_holding_minutes": round(sum(holding_minutes) / len(holding_minutes), 1) if holding_minutes else None,
        "avg_rr": round(sum(rrs) / len(rrs), 2) if rrs else None,
        "sharpe": _sharpe_ratio(net_pnls),
        "expectancy": expectancy,
        "by_instrument": by_instrument,
        "net_pnls": net_pnls,
    }


# ---------------- printing ----------------

def print_decisions_summary(decisions):
    print(f"\n--- DECISIONS ({len(decisions)} total) ---")
    if not decisions:
        print("  No decisions logged for this day.")
        return {}

    counts = Counter(d["decision"] for d in decisions)
    for label in ("BUY", "SELL", "WAIT", "EXIT"):
        if counts.get(label):
            print(f"  {label:5s}: {counts[label]}")

    by_instrument = Counter(d.get("instrument") for d in decisions if d.get("instrument"))
    if by_instrument:
        print("  By instrument: " + ", ".join(f"{i} x{c}" for i, c in by_instrument.most_common()))

    confidences = [d["confidence_score"] for d in decisions if d.get("confidence_score") is not None]
    if confidences:
        print(f"  Avg confidence: {sum(confidences)/len(confidences):.1f}  "
              f"(min {min(confidences):.1f} / max {max(confidences):.1f})")

    sources = Counter(d.get("source", "GEMINI") for d in decisions)
    print("  Source: " + ", ".join(f"{s} x{c}" for s, c in sources.most_common()))

    return dict(counts)


def print_instrument_breakdown(trades, fmt, decisions):
    print("\n--- INSTRUMENT-WISE SUMMARY ---")
    for symbol in INSTRUMENTS.keys():
        if fmt == "rich":
            sym_trades = [t for t in trades if t.get("Instrument") == symbol]
            pnls = [float(t["NetPnL"]) for t in sym_trades if t.get("NetPnL") not in (None, "")]
            confs = [float(t["Confidence"]) for t in sym_trades if t.get("Confidence") not in (None, "")]
        else:
            sym_trades = [t for t in trades if t.get("Symbol") == symbol]
            pnls = [float(t["P&L"]) for t in sym_trades]
            confs = []

        sym_decisions = [d for d in decisions if d.get("instrument") == symbol]
        buys = sum(1 for d in sym_decisions if d["decision"] == "BUY")
        waits = sum(1 for d in sym_decisions if d["decision"] == "WAIT")
        wins = sum(1 for p in pnls if p > 0)
        win_rate = round((wins / len(pnls)) * 100, 1) if pnls else 0
        avg_conf_str = f"{(sum(confs)/len(confs)):.1f}" if confs else "n/a"

        print(f"  {symbol:10s} | BUY: {buys:3d} | WAIT: {waits:3d} | Closed: {len(sym_trades):3d} | "
              f"Win Rate: {win_rate:5.1f}% | Profit: ₹{sum(pnls):,.2f} | Avg Confidence: {avg_conf_str}")


def print_trades_summary_and_write_report(day_ddmm, trades, fmt, decision_counts):
    print(f"\n--- CLOSED TRADES ({len(trades)}) ---")

    current_capital = get_current_capital()
    metrics = compute_trade_metrics(trades, fmt)

    if metrics is None:
        print("  No trades closed for this day.")
        row = [day_ddmm, current_capital, current_capital,
               sum(decision_counts.values()), decision_counts.get("BUY", 0),
               decision_counts.get("WAIT", 0), decision_counts.get("EXIT", 0),
               0, 0, 0, 0, 0, "", "", 0, 0, 0, 0, 0, 0, 0, 0, "", current_capital, current_capital, 0]
    else:
        closing_capital = current_capital
        opening_capital = round(closing_capital - metrics["net_profit"], 2)
        roi_pct = round((metrics["net_profit"] / opening_capital) * 100, 2) if opening_capital else 0
        max_dd = _max_drawdown_from_equity(metrics["net_pnls"], opening_capital)
        capital_used = round(opening_capital - DEFAULT_STARTING_CAPITAL, 2) if opening_capital else 0

        print(f"  By symbol: " + ", ".join(f"{s} x{c}" for s, c in metrics["by_instrument"].most_common()))
        print(f"  Winning: {metrics['wins']}  |  Losing: {metrics['losses']}  |  Win rate: {metrics['win_rate']}%")
        print(f"  Gross Profit: ₹{metrics['gross_profit']:.2f}  |  Gross Loss: ₹{metrics['gross_loss']:.2f}  "
              f"|  Net P&L: ₹{metrics['net_profit']:.2f}")
        print(f"  Profit Factor: {metrics['profit_factor']}  |  Expectancy: ₹{metrics['expectancy']}/trade  "
              f"|  Sharpe (intraday proxy): {metrics['sharpe']}")
        if metrics["avg_confidence"] is not None:
            print(f"  Avg Confidence: {metrics['avg_confidence']}  |  Avg RR: {metrics['avg_rr']}  "
                  f"|  Avg Holding Time: {metrics['avg_holding_minutes']} min")
        print(f"  Largest Winner: ₹{metrics['largest_winner']:.2f}  |  Largest Loser: ₹{metrics['largest_loser']:.2f}  "
              f"|  Max Drawdown: ₹{max_dd:.2f}")
        print(f"  Capital: ₹{opening_capital:.2f} -> ₹{closing_capital:.2f}  ({roi_pct}%)")

        row = [
            day_ddmm, opening_capital, closing_capital, sum(decision_counts.values()),
            decision_counts.get("BUY", 0), decision_counts.get("WAIT", 0), decision_counts.get("EXIT", 0),
            metrics["count"], metrics["wins"], metrics["losses"], metrics["win_rate"], metrics["profit_factor"],
            metrics["avg_confidence"] or "", metrics["avg_holding_minutes"] or "", metrics["net_profit"],
            metrics["gross_profit"], metrics["gross_loss"], metrics["largest_winner"], metrics["largest_loser"],
            max_dd, metrics["sharpe"], metrics["expectancy"], metrics["avg_rr"] or "",
            capital_used, closing_capital, roi_pct,
        ]

    file_exists = os.path.exists(DAILY_REPORT_CSV)
    with open(DAILY_REPORT_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(DAILY_REPORT_HEADERS)
        writer.writerow(row)
    print(f"\n  {DAILY_REPORT_CSV} updated for {day_ddmm}.")


def main():
    day_ddmm = target_date()
    print(f"===== DAILY TRADING REPORT: {day_ddmm} =====")

    decisions = load_decisions(day_ddmm)
    trades, fmt = load_closed_trades(day_ddmm)

    decision_counts = print_decisions_summary(decisions)
    print_instrument_breakdown(trades, fmt, decisions)
    print_trades_summary_and_write_report(day_ddmm, trades, fmt, decision_counts)

    print("\n" + "=" * 60)
    print("Tip: run `python performance_analytics.py` for equity-curve / win-rate / "
          "confidence-distribution charts across all logged days.")
    print("=" * 60)


if __name__ == "__main__":
    main()
