# Telegram 1-hour entry window + ntfy alerts (2026-09-30)

Files changed: telegram_bridge.py, .env.example

- Entry wait after a Telegram message: 10 min -> 60 min (TELEGRAM_PENDING_ENTRY_MINUTES)
- Max message age when picked up: 10 -> 60 min (TELEGRAM_MAX_SIGNAL_AGE_MINUTES)
- Duplicate window: 30 -> 60 min so a repeated signal can't create a 2nd order inside the hour
- telegram_bridge.py now loads .env itself, so TELEGRAM_* values in .env actually apply
- Fixed broken ntfy call on LIVE GTT placement (was passing 1 arg, send_ntfy needs 3 -> silently failed)
- ntfy push for Telegram: armed, paper entry, GTT placed, GTT entered, expired, stale,
  rejected, cancelled, risk-blocked, failed. Mute with NTFY_TELEGRAM_ENABLED=false.
  Sent on a background thread -- never slows the order path.

.env keys to add/update:
  NTFY_ENABLED=true
  NTFY_TOPIC=<your topic>
  NTFY_TELEGRAM_ENABLED=true
  TELEGRAM_PENDING_ENTRY_MINUTES=60
  TELEGRAM_MAX_SIGNAL_AGE_MINUTES=60
  TELEGRAM_DUPLICATE_WINDOW_MINUTES=60
