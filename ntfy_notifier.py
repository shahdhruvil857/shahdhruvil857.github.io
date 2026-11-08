"""
ntfy.sh push notifications.

Sends a push notification (to your phone/desktop via the ntfy app or web
client) for the trading events the user enables on the dashboard's ntfy
settings panel: trade entries, trade exits, risk-management rejections, and
daily-halt events.

Config (topic/server/auth token/per-event toggles) lives in .env, same
mechanism as every other Settings-tab value -- see settings_store.py
load_ntfy_settings/save_ntfy_settings. Read LIVE on every call, no caching,
so a change on the dashboard applies to the very next notification with no
restart needed.

This module is intentionally fail-soft: a network hiccup or bad topic must
NEVER crash or block the trading pipeline. Any send failure is logged and
appended to FAILED_NOTIFICATIONS_CSV, then swallowed.
"""

import csv
import logging
import os
from datetime import datetime

import requests

from config import IST, FAILED_NOTIFICATIONS_CSV
from settings_store import load_ntfy_settings

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT_SECONDS = 5

_FAILED_NOTIFICATIONS_HEADERS = ["timestamp", "event", "title", "message", "error"]


def _ensure_failed_notifications_csv():
    if not os.path.exists(FAILED_NOTIFICATIONS_CSV):
        with open(FAILED_NOTIFICATIONS_CSV, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(_FAILED_NOTIFICATIONS_HEADERS)


def _log_failed_notification(event: str, title: str, message: str, error: str):
    try:
        _ensure_failed_notifications_csv()
        with open(FAILED_NOTIFICATIONS_CSV, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([
                datetime.now(IST).isoformat(), event, title, message, error,
            ])
    except Exception:
        # Even the failure-logging must never take down the caller.
        logger.exception("Could not write to %s", FAILED_NOTIFICATIONS_CSV)


def send_ntfy(event: str, title: str, message: str, priority: str = "default", tags: list[str] | None = None) -> bool:
    """
    Send a push notification via ntfy.sh (or a self-hosted ntfy server).

    event: one of "entry", "exit", "reject", "halt" -- checked against the
           per-event toggle in the dashboard's ntfy settings. Any other
           string always sends (bypasses the toggle) for ad-hoc/system use.
    title / message: shown in the push notification.
    priority: ntfy priority -- "min", "low", "default", "high", "urgent".
    tags: ntfy emoji shortcodes, e.g. ["chart_with_upwards_trend"].

    Returns True if the notification was sent (or skipped because disabled),
    False if it was attempted and failed. Never raises.
    """
    try:
        cfg = load_ntfy_settings()

        if not cfg["enabled"]:
            return True  # notifications turned off entirely -- not an error

        event_toggle_map = {
            "entry": "notify_entry",
            "exit": "notify_exit",
            "reject": "notify_reject",
            "halt": "notify_halt",
        }
        toggle_field = event_toggle_map.get(event)
        if toggle_field is not None and not cfg[toggle_field]:
            return True  # this specific event type is disabled -- not an error

        topic = (cfg["topic"] or "").strip()
        if not topic:
            logger.warning("ntfy is enabled but no topic is set -- skipping notification.")
            return True  # nothing configured to send to; don't spam the failed log for this

        server = (cfg["server"] or "https://ntfy.sh").strip().rstrip("/")
        url = f"{server}/{topic}"

        headers = {
            "Title": title.encode("utf-8"),
            "Priority": priority,
        }
        if tags:
            headers["Tags"] = ",".join(tags).encode("utf-8")
        auth_token = (cfg.get("auth_token") or "").strip()
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        response = requests.post(url, data=message.encode("utf-8"), headers=headers,
                                  timeout=_REQUEST_TIMEOUT_SECONDS)
        if response.status_code >= 300:
            error = f"HTTP {response.status_code}: {response.text[:200]}"
            logger.warning("ntfy send failed (%s): %s", event, error)
            _log_failed_notification(event, title, message, error)
            return False
        return True

    except Exception as e:
        logger.warning("ntfy send raised an exception (%s): %s", event, e)
        _log_failed_notification(event, title, message, str(e))
        return False


# ---------------- Convenience wrappers for the trading pipeline ----------------

def notify_trade_entry(symbol: str, direction: str, strike, option_type: str, entry_price, lots, sl, target):
    title = f"{symbol} {direction} @ {entry_price}"
    message = (f"{symbol} {int(strike)}{ 'CE' if option_type == 'CALL' else 'PE' } "
               f"{direction} filled @ {entry_price}\nSL: {sl} | Target: {target} | Lots: {lots}")
    try:
        from profit_recovery import current_recovery_profit
        recovery = current_recovery_profit()
        if recovery > 0:
            message += f"\nRecovery SL budget: ₹{recovery:,.2f}"
    except Exception:
        pass
    send_ntfy("entry", title, message, priority="high", tags=["chart_with_upwards_trend"])


def notify_trade_exit(symbol: str, exit_price, net_pnl: float, exit_reason: str):
    emoji_tag = "moneybag" if net_pnl >= 0 else "chart_with_downwards_trend"
    result = "SUCCESS" if net_pnl >= 0 else "FAIL"
    title = f"{symbol} {result}: {'₹+' if net_pnl >= 0 else '₹'}{net_pnl:.2f}"
    message = f"{symbol} exit @ {exit_price}\nResult: {result}\nReason: {exit_reason}\nNet P&L: ₹{net_pnl:.2f}"
    send_ntfy("exit", title, message,
              priority="high" if net_pnl < 0 else "default", tags=[emoji_tag])


def notify_order_rejected(symbol: str, reason: str):
    title = f"{symbol} order rejected"
    send_ntfy("reject", title, reason, priority="low", tags=["no_entry_sign"])


def notify_trading_halt(reason: str):
    title = "Trading halted"
    send_ntfy("halt", title, reason, priority="urgent", tags=["octagonal_sign"])
