"""Market-session scheduler for Trade Master.

When the user has activated trading, keep the trading bot OFF outside the
configured session window. Start it once each weekday at 09:05 IST (10 minutes
before the 09:15 market open) and stop it at 15:40 IST (10 minutes after the
15:30 market close).
"""
from __future__ import annotations

import time
from datetime import datetime, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

from bot_process_manager import is_running, start, stop

BASE = Path(__file__).resolve().parent
ACTIVATION_FILE = BASE / "trade_master_activation.json"
PID_FILE = BASE / "market_scheduler.pid"
IST = ZoneInfo("Asia/Kolkata")

PREOPEN = dt_time(9, 5)
OPEN = dt_time(9, 15)
CLOSE = dt_time(15, 30)
POST_CLOSE = dt_time(15, 40)


def activated() -> bool:
    try:
        import json
        return bool(json.loads(ACTIVATION_FILE.read_text(encoding="utf-8")).get("active", False))
    except Exception:
        return False


def main() -> None:
    PID_FILE.write_text(str(__import__("os").getpid()), encoding="utf-8")
    last_start_date = None
    last_stop_date = None
    try:
        while True:
            now = datetime.now(IST)
            wd = now.weekday() < 5
            t = now.time()

            if not wd:
                if is_running():
                    stop()
            elif not activated():
                # Manual activation is the master switch. If it is off, the
                # scheduler must never start the trading bot.
                if is_running():
                    stop()
            elif PREOPEN <= t < POST_CLOSE:
                # Start exactly once per trading day, from 09:05 onward. If
                # the dashboard was opened later, it still starts immediately.
                if t >= PREOPEN and last_start_date != now.date():
                    if not is_running():
                        start()
                    last_start_date = now.date()
            elif t >= POST_CLOSE:
                # Keep the bot stopped after the 10-minute grace period.
                if is_running():
                    stop()
                last_stop_date = now.date()

            time.sleep(5)
    finally:
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    main()
