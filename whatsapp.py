"""
WhatsApp notification module using Twilio's WhatsApp Business API.
Sends trade open/close/skipped alerts to your own WhatsApp number.
"""

import csv
import logging
import os
import time

from twilio.rest import Client
from twilio.base.exceptions import TwilioRestException

from config import TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM, TWILIO_WHATSAPP_TO, FAILED_NOTIFICATIONS_CSV

logger = logging.getLogger(__name__)

RETRY_DELAY_SECONDS = 3


def send_whatsapp(message: str) -> bool:
    """
    Send a WhatsApp message via Twilio.

    Tries once, and if that fails, retries exactly one more time after a
    short delay. If both attempts fail, the message is appended to
    failed_notifications.csv and the failure is logged — it does NOT raise,
    so a Twilio/WhatsApp outage never stops the trading bot.

    Returns:
        True if the message was sent successfully, False otherwise.
    """
    client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)

    for attempt in (1, 2):
        try:
            sent = client.messages.create(
                body=message,
                from_=TWILIO_WHATSAPP_FROM,
                to=TWILIO_WHATSAPP_TO,
            )
            logger.info("WhatsApp message sent (attempt %d, sid=%s).", attempt, sent.sid)
            return True
        except TwilioRestException as exc:
            logger.warning("WhatsApp send failed (attempt %d): %s", attempt, exc)
            if attempt == 1:
                time.sleep(RETRY_DELAY_SECONDS)

    logger.error("WhatsApp message failed after 2 attempts. Saving to failed queue.")
    _save_failed_notification(message)
    return False


def _save_failed_notification(message: str) -> None:
    """Append an undeliverable message to failed_notifications.csv for later retry."""
    file_exists = os.path.exists(FAILED_NOTIFICATIONS_CSV)
    with open(FAILED_NOTIFICATIONS_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(["timestamp", "message"])
        writer.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), message])


def retry_failed_notifications() -> int:
    """
    Attempts to resend every message queued in failed_notifications.csv.
    Call this at bot startup (and optionally periodically during the day).
    Successfully resent messages are removed from the queue; still-failing
    ones stay queued for the next attempt. Returns count of messages resent.
    """
    if not os.path.exists(FAILED_NOTIFICATIONS_CSV):
        return 0

    with open(FAILED_NOTIFICATIONS_CSV, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))

    if len(rows) <= 1:
        return 0

    header, queued = rows[0], rows[1:]
    still_failing = []
    resent_count = 0

    for row in queued:
        _, message = row[0], row[1]
        if send_whatsapp(message):
            resent_count += 1
        else:
            still_failing.append(row)

    with open(FAILED_NOTIFICATIONS_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(still_failing)

    if resent_count:
        logger.info("Retried failed notifications: %d resent, %d still failing.", resent_count, len(still_failing))
    return resent_count
