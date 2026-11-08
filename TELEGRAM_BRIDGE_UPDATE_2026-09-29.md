# Telegram bridge update (2026-09-29)

## Why trades never happened before
1. Telegram signals went through the AI Trader's full decision prompt (4% capital ladder,
   option-chain strike selection, "local confidence must pass"), so Gemini answered WAIT every time.
2. PAPER mode was never implemented for Telegram -- only a live GTT path existed.
3. `ExpiryResolver.resolve()` does not exist (the method is `get_active_expiry()`), so even an
   approved signal crashed before the order step.
4. The market check required the AI bot's candle file to be fresh, and the bridge had no
   Upstox token of its own.
5. Message processing ran inside the Telegram event handler (blocking), and the dashboard only
   reloaded chat history on manual refresh.

## What it does now
- Listener = live Telegram events + a poll every 5 s (missed messages are caught), each message
  processed exactly once. On (re)start the last 100 messages are shown as HISTORY, never traded.
  Messages older than 10 minutes when picked up are shown as STALE, never traded.
- Deterministic parser for common formats (BUY NIFTY 25000 CE ABOVE 120 SL 100 TARGET 140/160,
  BANKNIFTY 52000CE @ 300-310 SL 280 T1 330 T2 360, SENSEX 81,500 CE Buy above 250 ..., BNF, etc.).
  Follow-ups (target hit / SL hit / exit / trail), SELL calls and non-index chatter are ignored.
  Messages that look like a signal but can't be fully parsed go to Gemini for strict extraction.
- Every complete signal -> Gemini with live index candles + the option's live LTP -> TAKE/SKIP +
  confidence. Needs TAKE and >= the shared minimum confidence (MIN_CONFIDENCE_TO_TRADE, 75).
- Shared with the AI Trader: capital (capital.csv), loss budget (Settings max-loss-per-trade on the
  first trade, previous winning profit after a win), SL tightening when one lot breaks the budget,
  daily target / max-loss / daily-loss % / consecutive-loss stops, one open position per index,
  entry cut-off (SQUARE_OFF_TIME), trade_history / capital updates, exit engine (SL, 80% lock, T2).
- PAPER (config.TRADING_MODE = "PAPER"): fills now if LTP is at the entry, otherwise waits up to
  30 min for LTP to cross the entry (like a GTT), then opens via paper_trading.open_trade_position.
  Exits: the AI bot manages it if running; if the bot is off, the bridge runs the same exit engine.
- LIVE: Upstox MULTIPLE GTT with ENTRY trigger ABOVE / BELOW / IMMEDIATE (from the message and
  current LTP), SL and T2 as broker-side legs.
- Logs: telegram_activity.csv + telegram_bridge.log, one line per step
  (FETCHED, FORMAT_MATCH, MARKET_DATA, SENT_TO_AI, AI_RESPONSE, SIZED, PAPER_PENDING,
  PAPER_TRADE_OPENED, GTT_PLACED, PAPER_TRADE_CLOSED, or the reason it stopped).
- Dashboard Telegram tab auto-refreshes every 3 s from telegram_feed.json (no manual refresh),
  and shows the activity log, pending paper entries and Telegram orders.
- Upstox token is shared between the bot and the bridge via .upstox_token_cache.json.

Tunables (env): TELEGRAM_POLL_SECONDS, TELEGRAM_PENDING_ENTRY_MINUTES, TELEGRAM_MAX_SIGNAL_AGE_MINUTES,
TELEGRAM_DUPLICATE_WINDOW_MINUTES, TELEGRAM_IMMEDIATE_BAND_PCT.
