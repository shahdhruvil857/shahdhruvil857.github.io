# Target and timeframe update

## Timeframes
- 1m + 3m: entry confirmation.
- 5m: primary trade direction.
- 15m: context only; never a hard rejection by itself.
- No 30m/1h/60m/daily/weekly timeframes.

## Capital target lifecycle
- Latest balance is supplied to Gemini every call.
- T2 = 4% of latest balance.
- T1 = 70% of T2 = 2.8% of latest balance.
- At 80% of the entry-to-T2 price path, move the active SL to T1.
- T2 is the final full-position exit.
- No T3 target is used.
