# Telegram incoming-message fix

- The bridge now stores every incoming Telegram message immediately, before Gemini validation.
- It backfills the latest 100 messages when the listener starts, so messages sent just before startup are visible.
- Messages are tracked by Telegram MessageID to avoid duplicate history entries.
- The Streamlit Telegram feed auto-refreshes every 3 seconds when `streamlit-autorefresh` is installed.
- Non-text messages are also shown as `[NON-TEXT TELEGRAM MESSAGE]`.

Install/update dependencies:
`pip install -r requirements.txt`

Then restart the dashboard and Telegram listener.
