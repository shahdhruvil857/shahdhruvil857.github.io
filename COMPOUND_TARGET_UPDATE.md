# Compound Daily Target Update

## Target model

The active daily target is now a two-stage compound objective:

1. Stage 1 = 3% of the capital at the start of the trading day.
2. After Stage 1 is achieved, Stage 2 = 3% of the capital after Stage 1.
3. For opening capital C, the two-stage NET target is `C * 1.03 * 1.03 - C` = `6.09%` of opening capital.

Example for ₹10,000:
- Stage 1: ₹300
- Updated capital: ₹10,300
- Stage 2: ₹309
- Total NET objective: ₹609

Brokerage/fees are added separately to the gross amount required. More completed trades therefore increase the gross amount needed because each completed trade adds its actual charges.

## Entry quality

The bot does not lower its quality threshold to manufacture trades for the target.

- Local confidence: 85+ required.
- GEMINI confidence: 85+ required when GEMINI is the decision path.
- Local/GEMINI direction agreement remains mandatory.
- Quality engine minimum score: 75.
- Existing liquidity, reward/risk, capital, daily-loss, consecutive-loss and strategy gates remain active.
- Sideways Scalping now requires reversal + VWAP confirmation + RSI confirmation in the same direction. It does not use a quota to force entries.
- Maximum daily trades remains a ceiling, not a target.

The bot continues scanning each completed candle during the trading session and waits when the required setup is not present.
