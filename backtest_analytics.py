"""
Charts for historical_backtest.py's output -- trade-by-trade real-rupee P&L
and a daily P&L + drawdown curve, in the same visual style as
performance_analytics.py (which charts LIVE closed trades; this module
charts BACKTEST trades instead).

Run after historical_backtest.py has produced its CSVs:
    python backtest_analytics.py                  # all instruments found in reports/
    python backtest_analytics.py --symbol NIFTY

Requires matplotlib (see requirements.txt). If it isn't installed, this
module explains how to install it and exits cleanly rather than crashing.
"""

import argparse
import csv
import glob
import os
from collections import defaultdict
from datetime import datetime

from config import REPORTS_FOLDER, INSTRUMENTS

try:
    import matplotlib
    matplotlib.use("Agg")  # headless -- no display needed, just save PNGs
    import matplotlib.pyplot as plt
except ImportError:
    plt = None


def _require_matplotlib():
    if plt is None:
        print("matplotlib is not installed. Run:\n    pip install matplotlib\nthen re-run this script.")
        return False
    return True


def _load_trades(symbol):
    path = os.path.join(REPORTS_FOLDER, f"historical_backtest_{symbol}_trades.csv")
    if not os.path.exists(path):
        return None
    with open(path, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    # only rows that actually resolved to a real ₹ P&L (skips SKIPPED_NO_CAPITAL / NO_OPTION_DATA rows)
    resolved = [r for r in rows if r.get("net_pnl") not in (None, "", "None")]
    for r in resolved:
        r["net_pnl"] = float(r["net_pnl"])
        r["gross_pnl"] = float(r["gross_pnl"])
        r["total_charges"] = float(r["total_charges"])
    return resolved


def _save(fig, name):
    os.makedirs(REPORTS_FOLDER, exist_ok=True)
    path = os.path.join(REPORTS_FOLDER, f"{name}.png")
    fig.savefig(path, bbox_inches="tight", dpi=110)
    plt.close(fig)
    print(f"  Saved {path}")


def chart_trade_by_trade_pnl(symbol, trades):
    """Item: 'trade-by-trade ₹ P&L chart using actual option premium.'
    One bar per trade, in chronological order, colored by side (BUY/SELL)
    and win/loss, net of all charges."""
    if not trades:
        return
    trades = sorted(trades, key=lambda t: (t["date"], t["time"]))
    pnls = [t["net_pnl"] for t in trades]
    colors = []
    for t in trades:
        if t["net_pnl"] >= 0:
            colors.append("#2ca02c" if t["side"] == "BUY" else "#98df8a")
        else:
            colors.append("#d62728" if t["side"] == "BUY" else "#ff9896")

    fig, ax = plt.subplots(figsize=(11, 4.5))
    ax.bar(range(1, len(pnls) + 1), pnls, color=colors)
    ax.axhline(0, color="black", linewidth=0.8)
    ax.set_title(f"{symbol}: Trade-by-Trade Net P&L (real premium, all charges included)")
    ax.set_xlabel("Trade #")
    ax.set_ylabel("Net P&L (₹)")
    ax.grid(alpha=0.3, axis="y")

    from matplotlib.patches import Patch
    legend_items = [
        Patch(facecolor="#2ca02c", label="BUY win"), Patch(facecolor="#d62728", label="BUY loss"),
        Patch(facecolor="#98df8a", label="SELL win"), Patch(facecolor="#ff9896", label="SELL loss"),
    ]
    ax.legend(handles=legend_items, loc="best", fontsize=8)
    _save(fig, f"backtest_{symbol}_trade_by_trade_pnl")


def chart_daily_pnl_and_drawdown(symbol, trades, starting_capital):
    """Item: 'daily P&L + drawdown chart.' Top panel: net ₹ P&L per trading
    day. Bottom panel: running drawdown % off the simulated equity curve's
    peak-to-date."""
    if not trades:
        return
    by_day = defaultdict(float)
    for t in trades:
        by_day[t["date"]] += t["net_pnl"]
    days = sorted(by_day.keys())
    daily_pnls = [round(by_day[d], 2) for d in days]

    equity, peak, drawdown_pct = [], starting_capital, []
    running = starting_capital
    for p in daily_pnls:
        running += p
        equity.append(running)
        peak = max(peak, running)
        drawdown_pct.append(round((peak - running) / peak * 100, 2) if peak > 0 else 0)

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 7), sharex=True,
                                    gridspec_kw={"height_ratios": [1.3, 1]})
    colors = ["#2ca02c" if p >= 0 else "#d62728" for p in daily_pnls]
    ax1.bar(range(len(days)), daily_pnls, color=colors)
    ax1.axhline(0, color="black", linewidth=0.8)
    ax1.set_title(f"{symbol}: Daily Net P&L")
    ax1.set_ylabel("Net P&L (₹)")
    ax1.grid(alpha=0.3, axis="y")

    ax2.fill_between(range(len(days)), drawdown_pct, color="#d62728", alpha=0.4)
    ax2.plot(range(len(days)), drawdown_pct, color="#d62728", linewidth=1)
    ax2.invert_yaxis()
    ax2.set_title(f"{symbol}: Drawdown from Peak Simulated Capital")
    ax2.set_ylabel("Drawdown (%)")
    ax2.set_xlabel("Trading day")
    tick_step = max(1, len(days) // 12)
    ax2.set_xticks(range(0, len(days), tick_step))
    ax2.set_xticklabels([days[i] for i in range(0, len(days), tick_step)], rotation=45, ha="right", fontsize=7)
    ax2.grid(alpha=0.3)

    fig.tight_layout()
    _save(fig, f"backtest_{symbol}_daily_pnl_drawdown")


def chart_data_source_breakdown(symbol, trades):
    """How many trades used real expired-instrument premium vs the current
    expiry vs the index-points estimate -- so you can see at a glance how
    much of the report is 'real money numbers' vs 'rough estimate'."""
    if not trades:
        return
    counts = defaultdict(int)
    for t in trades:
        counts[t.get("data_source", "UNKNOWN")] += 1
    labels = list(counts.keys())
    sizes = [counts[k] for k in labels]
    color_map = {
        "REAL_PREMIUM_EXPIRED": "#2ca02c", "REAL_PREMIUM_CURRENT": "#98df8a",
        "INDEX_ESTIMATE": "#d62728", "UNKNOWN": "#7f7f7f",
    }
    colors = [color_map.get(l, "#7f7f7f") for l in labels]
    fig, ax = plt.subplots(figsize=(4.5, 4.5))
    ax.pie(sizes, labels=labels, colors=colors, autopct="%1.0f%%", textprops={"fontsize": 8})
    ax.set_title(f"{symbol}: Trade Data Source")
    _save(fig, f"backtest_{symbol}_data_source_breakdown")


def run_for_symbol(symbol):
    trades = _load_trades(symbol)
    if trades is None:
        print(f"  No backtest report found for {symbol} -- run historical_backtest.py --symbol {symbol} first.")
        return
    if not trades:
        print(f"  {symbol}: report exists but has no resolved trades to chart.")
        return
    starting_capital = None
    import json
    summary_path = os.path.join(REPORTS_FOLDER, f"historical_backtest_{symbol}_summary.json")
    if os.path.exists(summary_path):
        with open(summary_path, "r", encoding="utf-8") as f:
            starting_capital = json.load(f).get("starting_capital")
    starting_capital = starting_capital or 25000.0

    chart_trade_by_trade_pnl(symbol, trades)
    chart_daily_pnl_and_drawdown(symbol, trades, starting_capital)
    chart_data_source_breakdown(symbol, trades)


def main():
    if not _require_matplotlib():
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", choices=list(INSTRUMENTS.keys()), default=None,
                         help="Chart one instrument's backtest report (default: every report found in reports/)")
    args = parser.parse_args()

    if args.symbol:
        symbols = [args.symbol]
    else:
        found = glob.glob(os.path.join(REPORTS_FOLDER, "historical_backtest_*_trades.csv"))
        symbols = sorted({os.path.basename(p).split("historical_backtest_")[1].split("_trades.csv")[0] for p in found})
        if not symbols:
            print(f"No historical_backtest_*_trades.csv files found in {REPORTS_FOLDER}/ -- "
                  f"run historical_backtest.py first.")
            return

    for symbol in symbols:
        print(f"\n{symbol}:")
        run_for_symbol(symbol)


if __name__ == "__main__":
    main()
