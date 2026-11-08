"""
Manages capital.csv — the single source of truth for the bot's trading capital.
Never hardcode capital anywhere else. Read it here, update it here.
"""

import csv
import logging
import os

from config import CAPITAL_CSV, DEFAULT_STARTING_CAPITAL

logger = logging.getLogger(__name__)


def _ensure_capital_csv() -> None:
    """Creates capital.csv with the default starting capital if it doesn't exist yet."""
    if not os.path.exists(CAPITAL_CSV):
        with open(CAPITAL_CSV, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["capital"])
            writer.writerow([DEFAULT_STARTING_CAPITAL])
        logger.info("capital.csv not found — created with default capital %.2f", DEFAULT_STARTING_CAPITAL)


def get_current_capital() -> float:
    """Reads the latest capital from capital.csv. Call this on bot startup and
    before sizing every new trade — never trust a cached/in-memory value."""
    _ensure_capital_csv()
    with open(CAPITAL_CSV, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if len(rows) < 2:
        logger.warning("capital.csv malformed — falling back to default capital.")
        return DEFAULT_STARTING_CAPITAL
    return float(rows[-1][0])


def update_capital(net_pnl: float) -> float:
    """
    New Capital = Previous Capital + Net Profit (or - Net Loss).
    Writes the new capital back to capital.csv and returns it.
    """
    previous_capital = get_current_capital()
    new_capital = round(previous_capital + net_pnl, 2)

    with open(CAPITAL_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["capital"])
        writer.writerow([new_capital])

    logger.info("Capital updated: %.2f -> %.2f (net P&L %.2f)", previous_capital, new_capital, net_pnl)
    return new_capital
