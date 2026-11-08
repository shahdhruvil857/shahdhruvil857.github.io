# Strict 75/75/75 Entry Gate

The entry pipeline is now strictly sequential:

1. **Local gate:** local confidence must be >= 75 and the local scorer must mark the setup tradeable. If it fails, GEMINI is not called.
2. **GEMINI gate:** GEMINI confidence must be >= 75 and direction + option type must agree with the local direction.
3. **Overall situation gate:** the mandatory Quality Engine computes an overall confidence from local confidence, GEMINI confidence, 15m/1h context, historical setup evidence, and target feasibility. Overall confidence must be >= 75.
4. Existing option-chain, risk, daily-loss, capital, reward/risk, and execution gates remain mandatory.

There is no scalp-quota confidence relaxation. Confidence cannot be lowered to manufacture trades.

## Target handling

GEMINI never controls executable SL/targets. The local dynamic exit engine remains authoritative and derives levels from live option LTP, ATR, option delta/IV, recent structure and option-chain OI.

**Important:** the PDF referenced by the user was not present in the supplied ZIP or available indexed file context, so no PDF-specific numeric target rules were invented. Once the PDF is supplied, its exact target/SL rules can be encoded as the authoritative target policy.
