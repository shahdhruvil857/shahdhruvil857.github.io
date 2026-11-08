# Trade Master — Scalping + Full Cycle Logging Update

## What changed

- Added `cycle_log.csv`: one detailed audit row for every completed candle-analysis cycle.
- The cycle log records local score/direction, regime, option-chain status, GEMINI call/decision/confidence, selected strategy, final result, blocker, open-position state, elapsed time and errors.
- Added a Logs section to the Streamlit dashboard:
  - **Orders Done** table
  - **All Detailed Logs — every analysis time gap** table
  - Profit/loss cells are visually highlighted green/red/amber.
- Enabled the existing **Sideways Scalping** strategy by default for this delivered build.
- Sideways Scalping is now actually connected to the main execution pipeline. When it finds its existing multi-condition setup, it can produce a trade without waiting for GEMINI.
- Sideways Scalping trades still pass through the existing option-chain validation, quality engine, risk management, capital sizing, execution, alerts and exit engine.
- Increased the default Sideways Scalping daily ceiling to 20 trades and enabled scalp mode by default.
- The bot still does **not** force a trade quota. 10–20 trades/day is an operating ceiling/possible range, not a guaranteed number; market conditions and risk gates can legitimately produce fewer trades.

## Files changed

- `candle_pipeline.py`
- `trade_logger.py`
- `dashboard.py`
- `config.py`
- `settings_store.py`

Run the project normally with the existing `start.bat` / Streamlit launcher. The new cycle log starts filling after each completed candle-analysis cycle.
