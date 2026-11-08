# Trade Quality + Intelligence Upgrade (this round)

Scope: improve trade **quality** (not just trade count), add real EXIT logic,
and produce full audit-trail CSVs + a professional daily report — all on top
of the existing architecture (candle_pipeline / gemini_engine / paper_trading
/ risk_management), nothing rewritten from scratch.

## New modules
- **`indicators.py`** (extended) — added MACD, Bollinger Bands, Keltner
  Channel, Stochastic RSI, relative volume, volume spike, OBV + OBV trend,
  ATR%, candle body/wick %, candle strength, gap %, swing highs/lows, market
  structure (HH/HL vs LH/LL), support/resistance levels, breakout,
  breakout-retest, breakdown.
- **`scoring_engine.py`** (new) — local, zero-API-cost weighted multi-factor
  confidence score (Trend 30% / Momentum 20% / Volume 15% / Price Action 15%
  / Volatility 10% / Market Structure 10%), bucketed into
  WAIT / WEAK_BUY / BUY / STRONG_BUY / HIGH_CONVICTION_BUY with every
  sub-check recorded as a pass/fail reason. Runs every candle for every
  instrument and is used to (a) gate the rate-limited GEMINI call so it's
  only spent on setups that already look real, and (b) log a fully-reasoned
  WAIT instead of silently skipping when a setup isn't there yet.
- **`exit_engine.py`** (new) — layers EMA-cross exit, MACD exit, RSI exit,
  ATR-based exit, reversal-candle exit, and a hard time exit on top of the
  existing TP/SL/trailing-stop/EOD-square-off logic in `paper_trading.py`.
  Also drives break-even stop-loss moves and partial profit booking.
- **`trade_logger.py`** (new) — writes `decision_log.csv`, `wait_log.csv`,
  `order_log.csv`, `closed_trades.csv` (full trade detail: risk %, reward %,
  RR ratio, max profit/drawdown during the trade, trailing-stop move count,
  SL/target update count), and a live `open_trades.csv` snapshot.
  `decisions_log.jsonl` is kept as-is for backward compatibility.
- **`daily_report.py`** (rewritten) — full professional report: win rate,
  profit factor, expectancy, intraday Sharpe proxy, average RR, average
  confidence, average holding time, max drawdown, plus a per-instrument
  (NIFTY/BANKNIFTY/SENSEX) breakdown.
- **`performance_analytics.py`** (new) — generates PNG charts (equity curve,
  per-trade P&L, win rate pie, confidence distribution, trades by hour/
  instrument, RR distribution, holding-time distribution, monthly/weekly
  returns, instrument x hour profit heatmap, drawdown curve) into
  `reports/`. Run `python performance_analytics.py` any time.

## Config additions (`config.py`)
`SCORING_WEIGHTS`, `SCORE_THRESHOLDS`, `LOCAL_SCORE_MIN_TO_CALL_GEMINI`,
`MIN_ADX_FOR_TREND`, `ATR_PCT_ACCEPTABLE_RANGE`, plus a block of
exit-engine tuning knobs (`EXIT_*`, `MAX_HOLDING_MINUTES`,
`PARTIAL_PROFIT_*`, `BREAK_EVEN_*`). All have sane defaults — nothing needs
to change to start using this.

## Behavior change to be aware of
GEMINI is now gated by BOTH the existing rate-limit/quota gate (`gemini_gate.py`,
unchanged) AND the new local score (must reach `LOCAL_SCORE_MIN_TO_CALL_GEMINI`,
default `WEAK_BUY`). This is intentional — it's the mechanism that raises
trade quality and cuts wasted GEMINI calls — but it means a candle that used
to trigger a GEMINI call (e.g. a bare EMA9/EMA20 crossover) may now be
skipped locally if the broader multi-factor picture doesn't support it. Every
skip is still logged with full reasoning in `wait_log.csv`, so nothing is
silent. Lower `LOCAL_SCORE_MIN_TO_CALL_GEMINI` to `"WAIT"` in `config.py` to
disable this pre-filter entirely and go back to letting `gemini_gate.py`
decide alone.

---

# Trade Management + Notification System — v3 (Twilio WhatsApp only, simplified reports)

## What changed in this round
- **Removed Telegram entirely** — `alerts.py` and `telegram_notify.py` deleted.
  `paper_trading.py` now calls `whatsapp.send_whatsapp()` directly.
- **Switched WhatsApp provider from CallMeBot to Twilio** — see setup below.
  `whatsapp.py` rewritten to use Twilio's Python SDK.
- **Message format updated** to match your requested style exactly
  (🟢 TRADE OPENED / 🔴 TRADE CLOSED with Date/Time, action line, Entry/Target/SL,
  Capital before/after, P&L with +/- sign).
- **`trade_history.csv` simplified** to: `Date, Symbol, Entry, Exit, Lots, P&L, Capital`
  (e.g. `04-08, 24600CE, 53.35, 70.20, 3, 3288.75, 13693.50`) — matches your
  screenshot. Note: this drops Strategy/Direction/Target/SL/Charges/Order
  ID/Trade Duration from the CSV (they're still in the WhatsApp message and
  in `decisions_log.jsonl`, just not persisted per-trade anymore). Tell me if
  you want any of those added back as extra columns.
- **`daily_report.py`** updated to match — reads the simplified CSV, derives
  opening capital by working backward from closing capital minus the day's
  net P&L (since per-trade "Capital Before" is no longer stored).

## Setup — Twilio WhatsApp
1. Sign up free at twilio.com/console.
2. From the console dashboard, copy your **Account SID** and **Auth Token**.
3. Go to **Messaging → Try it out → Send a WhatsApp message** to activate the
   free Sandbox. It'll show a join code (e.g. "join happy-tiger") — send that
   exact phrase via WhatsApp to the Sandbox number shown (usually
   `+1 415 523 8886`). This links your personal WhatsApp to the sandbox.
4. Install the SDK: `pip install twilio`
5. Edit `config.py`:
   ```python
   TWILIO_ACCOUNT_SID = "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
   TWILIO_AUTH_TOKEN = "your_auth_token"
   TWILIO_WHATSAPP_FROM = "whatsapp:+14155238886"   # sandbox number, keep as-is unless you have a paid Twilio WhatsApp sender
   TWILIO_WHATSAPP_TO = "whatsapp:+919876543210"    # YOUR number, with whatsapp: prefix and +country code
   ```
6. Test:
   ```bash
   python -c "from whatsapp import send_whatsapp; send_whatsapp('Test message')"
   ```

Note: Twilio's free Sandbox requires you to re-send the "join xxxx-xxxx" phrase
roughly every 72 hours to stay linked, and only works for numbers that have
joined it. For a permanent production number, you'd request a Twilio
WhatsApp sender (has its own approval process) — sandbox is fine for
personal/testing use like this bot.

## Everything else from previous rounds is unchanged
Multi-index (NIFTY/BANKNIFTY/SENSEX), PAPER/LIVE broker toggle, GEMINI
quota-safe gating, capital tracking, risk management, candle persistence,
position reconciliation, dashboard — all still in place. See earlier
conversation history for details on those, or ask if you want the full list
again.

## v4 — Accuracy / loss-reduction additions
- **`MIN_CONFIDENCE_TO_TRADE`** (config, default 75) — GEMINI signals below
  this confidence are now rejected at the risk-check stage, before sizing.
- **`MIN_REWARD_RISK_RATIO`** (config, default 1.5) — trades where the
  target isn't at least 1.5x further than the stop-loss are rejected.
- **Trailing stop-loss** (`TRAILING_SL_ENABLED`, `TRAILING_SL_ACTIVATION_PCT`,
  `TRAILING_SL_TRAIL_PCT` in config) — once a trade has moved 50% of the way
  to target, the stop-loss trails to lock in 50% of the favorable move so
  far. Never moves against the trade. Logged as "TRAILING SL" in the console.
- **`backtest.py`** — tests what the new confidence/R:R thresholds would have
  changed about your past decisions_log.jsonl + trade_history.csv. Honest
  limitation documented in the file itself: it shows filter impact on trade
  *frequency*, not a full profit/loss replay (no historical price-path data
  is stored to simulate rejected signals against).
  Run: `python backtest.py` or `python backtest.py --confidence 80 --rr 2.0`
  to test different values before committing them to config.py.

## v5 — Unified UI (Settings + Bot Control + Orders + Reports, one command)
- **Single entry point:** `streamlit run dashboard.py` (or double-click `start.bat` on Windows) —
  this is now the ONLY command you need. It opens a browser tab with 5 tabs:
  - **🏠 Overview** — capital, bot status, mode, open position count at a glance
  - **⚙️ Settings** — secure credential entry (masked inputs, stored in local `.env`,
    never displayed in plaintext once saved): Upstox Access Token, GEMINI API Key,
    and now Twilio Account SID / Auth Token / WhatsApp From / WhatsApp To
  - **▶️ Bot Control** — Start/Stop buttons that launch `candle_pipeline.py` as a
    background process, with a live-updating console log right in the browser
  - **📦 Orders & History** — open position cards + full trade history table/metrics
  - **📊 Daily Report** — `daily_report.csv` as a table + chart
- **Fixed a real bug**: `config.py` was missing the Twilio settings block entirely
  (would have crashed on startup) and `FAILED_NOTIFICATIONS_CSV` was undefined.
  Both now read securely from `.env` via the extended `settings_store.py`.
- **`settings_store.py`** generalized from 2 hardcoded keys to a 6-key credential
  manager (`ALL_KEYS` list) so adding future credentials doesn't need new functions.


## 2026-09-20 credential automation
- Upstox daily token refresh uses the documented TOTP+PIN token endpoint at 08:00 IST when UPSTOX_API_KEY, UPSTOX_PIN, and UPSTOX_TOTP_SECRET are configured.
- If the bot starts after 08:00 and today's refresh has not happened, it refreshes immediately.
- GEMINI uses one configured API key in this build. Calls are gated by local confidence, a per-symbol interval, and a configurable daily application budget.


# v6 — GEMINI + Outcome-Memory Self-Learning

This build uses GEMINI's hosted NIM API as its only AI provider:
- - `GEMINI_API_KEY=...`
- default model: `gemini/nemotron-3.5-lightning-30b-a3b`

The self-learning layer is deliberately separated from the model weights.
`learning_memory.py` stores each AI candidate and, when a trade closes, its
real P&L/return. Before future decisions it retrieves similar CLOSED cases and
their measured win/loss/P&L statistics and gives them to the GEMINI model as
supporting evidence.

Important:
- This is continuous outcome learning / RAG, not automatic fine-tuning of the
  GEMINI foundation model.
- Historical examples never override the hard risk engine, target/SL rules,
  daily loss limits, or broker controls.
- The first `LEARNING_MIN_CASES` closed cases are collected but not injected as
  active learning evidence. This reduces early overfitting.
- Learning is local and persists in `trade_learning.db`.
- PAPER mode should be used to validate the learning loop before enabling LIVE.

To configure, copy the GEMINI variables from `.env.example` into `.env`.
The original `.env` is intentionally not included in the distributed build.

## Telegram Trading Bridge

The dashboard now includes a **Telegram Trading** tab. It uses a Telegram user account (Telethon) to listen to one selected group/chat. A qualifying message is sent through Gemini for strict extraction, then the exact setup is checked against fresh Trade Master candle data. A live Upstox MULTIPLE GTT is created only when the required trade fields are present, the market validation returns BUY, and Gemini confidence is **strictly greater than 70%**.

Required message fields: NIFTY/BANKNIFTY/SENSEX, CALL/PUT (CE/PE), strike, BUY entry, SL and at least one target (T1/T2). Missing fields fail closed; the system does not invent them.

For a first connection, put `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and `TELEGRAM_PHONE` in `secure_credentials.py`. The first Telethon login may request the Telegram code and 2FA password in the terminal running Streamlit. After the local session is created, the Telegram tab can start/stop the listener and shows incoming messages plus Telegram-driven GTT orders.
