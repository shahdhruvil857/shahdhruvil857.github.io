"""
Performance analytics -- generates charts from closed_trades.csv and
decisions_log.jsonl across ALL logged days (not just one). Saves PNGs to
REPORTS_FOLDER so they can be opened/shared without needing a live process.

Run:
    python performance_analytics.py

Requires matplotlib (see requirements.txt). If it isn't installed, this
module explains how to install it and exits cleanly rather than crashing.
"""

import csv
import json
import os
from collections import defaultdict
from datetime import datetime

from config import DECISIONS_LOG, CLOSED_TRADES_CSV, REPORTS_FOLDER, DEFAULT_STARTING_CAPITAL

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


def _load_closed_trades():
    if not os.path.exists(CLOSED_TRADES_CSV):
        return []
    with open(CLOSED_TRADES_CSV, "r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _load_decisions():
    if not os.path.exists(DECISIONS_LOG):
        return []
    rows = []
    with open(DECISIONS_LOG, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _save(fig, name):
    os.makedirs(REPORTS_FOLDER, exist_ok=True)
    path = os.path.join(REPORTS_FOLDER, f"{name}.png")
    fig.savefig(path, bbox_inches="tight", dpi=110)
    plt.close(fig)
    print(f"  Saved {path}")


def chart_equity_curve(trades):
    if not trades:
        return
    equity = DEFAULT_STARTING_CAPITAL
    xs, ys = [], []
    for i, t in enumerate(trades):
        equity += float(t.get("NetPnL") or 0)
        xs.append(i + 1)
        ys.append(equity)
    fig, ax = plt.subplots(figsize=(9, 4))
    ax.plot(xs, ys, marker="o", markersize=2, linewidth=1)
    ax.set_title("Daily Equity Curve")
    ax.set_xlabel("Trade #")
    ax.set_ylabel("Capital (₹)")
    ax.grid(alpha=0.3)
    _save(fig, "equity_curve")


def chart_pnl_curve(trades):
    if not trades:
        return
    pnls = [float(t.get("NetPnL") or 0) for t in trades]
    fig, ax = plt.subplots(figsize=(9, 4))
    colors = ["#2ca02c" if p >= 0 else "#d62728" for p in pnls]
    ax.bar(range(1, len(pnls) + 1), pnls, color=colors)
    ax.set_title("Per-Trade P&L")
    ax.set_xlabel("Trade #")
    ax.set_ylabel("Net P&L (₹)")
    ax.grid(alpha=0.3, axis="y")
    _save(fig, "pnl_curve")


def chart_win_rate(trades):
    if not trades:
        return
    wins = sum(1 for t in trades if float(t.get("NetPnL") or 0) > 0)
    losses = len(trades) - wins
    fig, ax = plt.subplots(figsize=(4, 4))
    ax.pie([wins, losses], labels=[f"Wins ({wins})", f"Losses ({losses})"],
           autopct="%1.1f%%", colors=["#2ca02c", "#d62728"])
    ax.set_title("Win Rate")
    _save(fig, "win_rate")


def chart_confidence_distribution(decisions):
    confidences = [d["confidence_score"] for d in decisions if d.get("confidence_score") is not None]
    if not confidences:
        return
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.hist(confidences, bins=20, color="#1f77b4", edgecolor="white")
    ax.set_title("Confidence Score Distribution (all decisions)")
    ax.set_xlabel("Confidence")
    ax.set_ylabel("Count")
    _save(fig, "confidence_distribution")


def chart_trades_by_hour(trades):
    if not trades:
        return
    hours = []
    for t in trades:
        try:
            hours.append(datetime.fromisoformat(t["EntryTime"]).hour)
        except (KeyError, ValueError, TypeError):
            continue
    if not hours:
        return
    counts = defaultdict(int)
    for h in hours:
        counts[h] += 1
    xs = sorted(counts)
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.bar([str(x) for x in xs], [counts[x] for x in xs], color="#9467bd")
    ax.set_title("Trades By Hour (IST)")
    ax.set_xlabel("Hour")
    ax.set_ylabel("Trades")
    _save(fig, "trades_by_hour")


def chart_trades_by_instrument(trades):
    if not trades:
        return
    counts = defaultdict(int)
    for t in trades:
        counts[t.get("Instrument", "UNKNOWN")] += 1
    fig, ax = plt.subplots(figsize=(6, 4))
    ax.bar(list(counts.keys()), list(counts.values()), color="#ff7f0e")
    ax.set_title("Trades By Instrument")
    ax.set_ylabel("Trades")
    _save(fig, "trades_by_instrument")


def chart_rr_distribution(trades):
    rrs = [float(t["RiskRewardRatio"]) for t in trades if t.get("RiskRewardRatio") not in (None, "")]
    if not rrs:
        return
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.hist(rrs, bins=15, color="#17becf", edgecolor="white")
    ax.set_title("Risk:Reward Ratio Distribution")
    ax.set_xlabel("RR Ratio")
    ax.set_ylabel("Count")
    _save(fig, "risk_reward_distribution")


def chart_holding_time_distribution(trades):
    minutes = []
    for t in trades:
        d = t.get("Duration", "")
        try:
            parts = d.replace("h", "").replace("m", "").replace("s", "").split()
            h, m, s = (int(x) for x in parts)
            minutes.append(h * 60 + m + s / 60)
        except Exception:
            continue
    if not minutes:
        return
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.hist(minutes, bins=15, color="#8c564b", edgecolor="white")
    ax.set_title("Holding Time Distribution")
    ax.set_xlabel("Minutes")
    ax.set_ylabel("Count")
    _save(fig, "holding_time_distribution")


def chart_monthly_weekly_returns(trades):
    if not trades:
        return
    monthly = defaultdict(float)
    weekly = defaultdict(float)
    for t in trades:
        try:
            dt = datetime.fromisoformat(t["ExitTime"])
        except (KeyError, ValueError, TypeError):
            continue
        pnl = float(t.get("NetPnL") or 0)
        monthly[dt.strftime("%Y-%m")] += pnl
        weekly[dt.strftime("%Y-W%W")] += pnl

    for data, title, fname in ((monthly, "Monthly Returns", "monthly_returns"),
                                (weekly, "Weekly Returns", "weekly_returns")):
        if not data:
            continue
        keys = sorted(data.keys())
        fig, ax = plt.subplots(figsize=(8, 4))
        colors = ["#2ca02c" if data[k] >= 0 else "#d62728" for k in keys]
        ax.bar(keys, [data[k] for k in keys], color=colors)
        ax.set_title(title)
        ax.set_ylabel("Net P&L (₹)")
        plt.xticks(rotation=45, ha="right")
        _save(fig, fname)


def chart_profit_heatmap(trades):
    """Instrument (rows) x hour-of-day (cols) net P&L heatmap."""
    if not trades:
        return
    instruments = sorted({t.get("Instrument", "UNKNOWN") for t in trades})
    hours = list(range(9, 16))  # market hours 09:xx - 15:xx IST
    grid = [[0.0 for _ in hours] for _ in instruments]
    for t in trades:
        try:
            hour = datetime.fromisoformat(t["EntryTime"]).hour
        except (KeyError, ValueError, TypeError):
            continue
        if hour not in hours:
            continue
        row = instruments.index(t.get("Instrument", "UNKNOWN"))
        col = hours.index(hour)
        grid[row][col] += float(t.get("NetPnL") or 0)

    fig, ax = plt.subplots(figsize=(8, 3 + len(instruments) * 0.4))
    im = ax.imshow(grid, cmap="RdYlGn", aspect="auto")
    ax.set_xticks(range(len(hours)))
    ax.set_xticklabels([f"{h}:00" for h in hours])
    ax.set_yticks(range(len(instruments)))
    ax.set_yticklabels(instruments)
    ax.set_title("Profit Heatmap (Instrument x Hour)")
    fig.colorbar(im, ax=ax, label="Net P&L (₹)")
    _save(fig, "profit_heatmap")


def chart_max_drawdown(trades):
    if not trades:
        return
    equity = DEFAULT_STARTING_CAPITAL
    peak = equity
    xs, dd = [], []
    for i, t in enumerate(trades):
        equity += float(t.get("NetPnL") or 0)
        peak = max(peak, equity)
        xs.append(i + 1)
        dd.append(equity - peak)
    fig, ax = plt.subplots(figsize=(9, 4))
    ax.fill_between(xs, dd, 0, color="#d62728", alpha=0.4)
    ax.plot(xs, dd, color="#d62728", linewidth=1)
    ax.set_title(f"Drawdown Curve (Max Drawdown: ₹{min(dd):.2f})")
    ax.set_xlabel("Trade #")
    ax.set_ylabel("Drawdown (₹)")
    ax.grid(alpha=0.3)
    _save(fig, "max_drawdown")


def main():
    if not _require_matplotlib():
        return

    trades = _load_closed_trades()
    decisions = _load_decisions()

    print(f"Loaded {len(trades)} closed trades and {len(decisions)} logged decisions.")
    if not trades and not decisions:
        print("Nothing to chart yet -- run the bot for at least one session first.")
        return

    print("Generating charts...")
    chart_equity_curve(trades)
    chart_pnl_curve(trades)
    chart_win_rate(trades)
    chart_confidence_distribution(decisions)
    chart_trades_by_hour(trades)
    chart_trades_by_instrument(trades)
    chart_rr_distribution(trades)
    chart_holding_time_distribution(trades)
    chart_monthly_weekly_returns(trades)
    chart_profit_heatmap(trades)
    chart_max_drawdown(trades)
    print(f"\nDone. Charts saved to ./{REPORTS_FOLDER}/")


if __name__ == "__main__":
    main()
