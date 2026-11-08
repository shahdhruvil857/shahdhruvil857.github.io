# Trade Master — Quality-First Upgrade

This build aligns the system with the requested small-movement, capital-efficient plan without making a return guarantee.

## Phase 1 — Risk
- Daily loss and trade-count ceiling remain hard gates.
- Consecutive-loss protection remains active.
- Per-trade percentage and hard-rupee risk caps remain active.
- Position sizing is based on live capital and live lot size.
- Quality can reduce deployment, never increase hard risk.
- Recovery sizing is still constrained by the previous realized profit budget.

## Phase 2 — Entry / regime
- 15-minute and 1-hour directional context are evaluated from the candle stream.
- Opposing 15m + 1h direction is a hard rejection.
- Candidate setup is classified (breakout, breakdown, pullback continuation, momentum continuation, general trend).
- GEMINI/local confidence remains downstream of the market-context checks.

## Phase 3 — Small-movement scalping
- The quality engine checks whether the option target is feasible from expected underlying movement, option delta and ATR.
- The configured 15–30 point underlying movement band is used as a feasibility reference.
- Existing dynamic target/exit engine remains responsible for actual exits.
- The system does not lower quality thresholds to manufacture daily trades.

## Phase 4 — Learning
- Closed trades are stored as outcome memory in SQLite.
- Similar historical cases and setup statistics are used as supporting evidence.
- Mature setup samples can reject a setup when historical win rate is below the configured floor.
- Learning never changes hard risk limits or bypasses execution gates.

## Phase 5 — Execution
- The existing fast exit/WebSocket monitoring remains intact.
- Quality grade produces a deployment multiplier: A=100%, B=75%, C+=50% of otherwise permitted size.
- Broker/capital/lot-size checks remain authoritative.

## Important
The compounding PDF is a mathematical scenario. It assumes repeated returns and does not establish that the live strategy can produce those returns. Validate this build with paper trading and historical/out-of-sample backtests before live capital.
