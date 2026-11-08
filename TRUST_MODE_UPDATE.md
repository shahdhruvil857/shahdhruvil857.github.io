# Trade Master Trust-Oriented Update

This build keeps Gemini as confirmation and makes the execution path more conservative and auditable:

- Sideways Scalping is evaluated only in `RANGE` regime; TRENDING/BREAKOUT/REVERSAL use the main local + Gemini path.
- Local and Gemini confidence remain independent hard gates.
- Gemini direction must match local direction and option type.
- AI exit levels are not trusted; local dynamic SL/T1/T2/T3 levels remain authoritative.
- Quality threshold is 80 (from 85) to avoid rejecting otherwise qualified setups solely because of an early-stage composite score. Mature historical samples can still hard-reject when their observed win rate is below the configured floor.
- Safer default risk fallbacks: 2% risk/trade, 1% daily loss, 3 trades/day, ₹200 hard loss/trade. Dashboard/.env values remain authoritative if the user has explicitly saved different settings.
- Gemini remains rate-limited by global spacing, per-symbol cooldown and daily budget. Invalid/empty Gemini responses fail closed to WAIT.

These changes improve consistency and risk control; they do not guarantee profitability or a fixed win rate.
