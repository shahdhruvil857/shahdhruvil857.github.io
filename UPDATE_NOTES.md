# Trading Bot Update — Exit Protection + Low-Latency Feed

## What changed

- **AI exit values are overridden locally.** GEMINI can still select the direction, strike, strategy and confidence, but its SL/target numbers are never used for execution.
- **Local SL/T1/T2/T3 are calculated from live market data** using the existing dynamic target engine.
- **Target-lock lifecycle is now deterministic:**
  - Initial SL → exit immediately if hit.
  - T1 reached → active SL moves to T1.
  - T2 reached → active SL moves to T2.
  - T3 reached → the entire position exits immediately.
  - A single price jump crossing multiple levels is handled safely.
- **Exit monitoring is now WebSocket-first.** The exact option contract for an open position is subscribed to Upstox Market Data Feed V3 in `ltpc` mode.
- **The old REST quote request is removed from the hot exit path.** This avoids waiting on a quote API call before checking SL/targets.
- A lightweight **1-second watchdog** keeps the exact option subscription alive and re-checks the latest WebSocket LTP.
- **Dashboard visual redesign only:** premium dark trading-terminal styling, cleaner cards, tabs, buttons, spacing and a new visual header. Existing dashboard functionality and controls are unchanged.
- Existing paper/live execution and bookkeeping flows remain intact.

## Important

The bot is still configured according to the existing project's `TRADING_MODE`. The new exit engine is designed to protect both PAPER and LIVE positions, but LIVE trading always carries real market/order-execution risk.

## Files mainly changed

- `candle_pipeline.py`
- `paper_trading.py`
- `config.py`
- `dashboard.py`

## 2026-08-27 - Historical indicator warmup fix
- Fixed the startup data warmup issue where the intraday-only endpoint left the bot with only 4-5 candles at 09:30/09:35.
- Startup now merges completed historical 5-minute candles from the previous 15 calendar days with today's intraday candles.
- EMA20, EMA50, RSI14 and ADX14 are therefore available before the first live candle closes (subject to Upstox returning historical index candles and a valid access token).
- Historical candle volume is preserved when supplied by Upstox.
- Candle history is bounded to keep runtime efficient.

## 2026-09-15 — Live feed / startup warm-up / Upstox GTT hardening
- Added mandatory 300-second startup entry lock. Live WebSocket data and local analysis continue during warm-up; existing positions are still managed immediately.
- Fixed live candle startup behavior so the first WebSocket tick is not discarded during an active candle and stale persisted current-bucket state is replaced instead of duplicated.
- Added WebSocket stale-feed watchdog and automatic reconnect with token re-validation after disconnects/network stalls.
- Added Upstox v3 GTT REST implementation using `/order/gtt/place`, including correct `data.gtt_order_ids[0]` parsing, GTT status confirmation, cancellation, and token retry.
- LIVE mode can use GTT via `LIVE_USE_GTT=True`: ENTRY is IMMEDIATE and broker-side initial SL + final T3 are attached. Local WebSocket T1/T2/T3 management remains authoritative for the strategy lifecycle; local exits cancel the GTT first to avoid duplicate exits.
- Dashboard Overview live P&L refresh reduced from 4s to 2s.
