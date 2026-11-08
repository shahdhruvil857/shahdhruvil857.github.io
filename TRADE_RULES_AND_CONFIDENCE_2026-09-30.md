# Telegram trade rules + local confidence calibration (2026-09-30)

## Telegram: waiting vs open trades (PAPER and LIVE)
- A WAITING order (not yet entered) never blocks a new trade.
- An OPEN trade blocks a new one only through capital: if free capital cannot buy
  one lot of the new signal, the message is RISK_BLOCKED ("Capital in use").
- Free capital:
  - PAPER: capital.csv minus capital locked in all open paper positions.
  - LIVE: Upstox available funds (broker.get_available_funds, falls back to capital.csv).
- New trades are sized from FREE capital, not total capital.
- PAPER only: the paper engine stores one position per index, so a second paper
  trade on the SAME index is skipped while one is open. LIVE has no such limit.

## Local confidence (scoring_engine.py)
Checks that failed on almost every 5-minute index candle now give partial credit:
- Bollinger width: full at >= 0.45%, half at >= 0.25% (was all-or-nothing at 1.5%).
- No full breakout but close in outer 25% of the 20-candle range: half credit.
- Weak but aligned candle: half credit.
- RSI / StochRSI stretched in the trade direction: half credit (was a fail).
- Retest bug fixed: "not retesting" no longer lowers the score.
- ATR% acceptable low edge 0.08 -> 0.04 (config.py).
Replay of 3,270 saved candles: median 55 -> 71; >= 75 from 23.5% -> 42.5%.
Weakest 10% still below 52. Trade gates (75 local + Gemini) unchanged.
