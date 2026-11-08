# Telegram sample filter + logs update

## Telegram sample filter
- Paste one real trade notification in the Logs tab and click **Save sample**.
- Live Telegram messages are compared to that sample before Gemini is called.
- Numeric values such as strike, entry, SL and targets are normalized, so changing prices/strikes can still match.
- Default similarity threshold is 62% and at least one stable trade feature must overlap.
- Non-matching messages are stored as `SAMPLE_MISMATCH` and are never sent to Gemini.
- If the sample is cleared, the normal trade-field detector is used.

## Logs
- Log date selector defaults to today's IST date.
- Selecting another date filters both Orders Done and Detailed Logs.
- Orders Done contains only successful entry rows with `Status=Filled`; rejected/cancelled/exit lifecycle rows are excluded.
- Closed-trade NetPnL is attached to the filled entry row by TradeID; open-trade CurrentProfit is used as a fallback.
- Filled rows are green when PnL is positive and red when PnL is negative.
