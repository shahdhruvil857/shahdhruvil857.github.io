# Telegram Gemini flow update (2026-09-30)

## Telegram is now a separate AI flow

Telegram messages no longer use the main Trade Master Gemini decision prompt.
They do not run the main AI Trader market-direction/confidence gate.

For one qualifying Telegram message:

1. The message is parsed deterministically first.
2. Gemini is called **once only** through a dedicated Telegram prompt.
3. The Telegram message entry is fixed and cannot be repriced by Gemini.
4. Gemini receives the Telegram message, parsed signal, current capital, lot size,
   quantity and recovery budget when those values are available and calculates the
   Telegram exit plan.
5. Execution performs a deterministic hard check of the same calculation rules
   before placing/opening the trade.

## Exit calculation

- Final T2 objective starts at **4% of current capital**.
- The 4% rupee objective is converted to option-premium movement using the exact
  whole-lot quantity selected by the shared capital/risk rules.
- If that calculated T2 would be **above the highest explicit target in the Telegram
  message**, the Telegram message target becomes the final T2. The system never
  extends beyond that message target in this case.
- T1 = **70% of the entry-to-T2 price path**.
- When price reaches **80% of the entry-to-T2 path**, the active SL is moved to T1.
- Initial SL budget = **80% of the latest winning NET profit** when a winning trade
  exists. Before any winning trade, the configured first-trade loss budget is used.
- Telegram message SL is informational only; it is not used as the execution SL.

## One-call protection

`telegram_ai_calls.sqlite3` stores Telegram message IDs that have already claimed
an AI call. This protects against duplicate live-event/poll delivery, dashboard
refreshes and bridge restarts. The dedicated Telegram Gemini request also uses
`retries=0`, so one message gets one Gemini API attempt.

## Important separation

The normal AI Trader continues to use its own Gemini flow independently. A Telegram
message does not enter that prompt/decision pipeline.

Paper trades continue through the shared paper exit engine, including the 80% T2
progress lock. Live Telegram GTTs use the calculated initial SL and final T2 as
broker-side GTT legs.

## Reward:Risk gate removed (2026-09-30)

Telegram trades no longer run `check_reward_risk_ratio`. A message is never
blocked with "Telegram target/SL risk check: Reward:Risk ratio X below minimum
required". The flow is now direct: parse -> calculate SL / T1 / T2 / qty -> trade.
The R:R value is written to the activity log as info only. The main AI Trader
keeps its own R:R setting unchanged.

## Direct trade + edited messages (2026-09-30)

- A fully parsed message (symbol, strike, CE/PE, entry) makes NO Gemini call.
  It goes straight to the local SL / T1 / T2 / qty calculation and trades.
  Gemini is only used to extract fields from messages the parser can't read.
- Edited Telegram messages are now processed. Telegram keeps the same message id
  on edit, so the old listener skipped them. An edit is processed once if it is a
  complete BUY signal and that message has not already opened/armed a trade.
  Age for an edit is measured from the edit time.

## 10-minute entry window (2026-09-30)

- Entry must happen within 10 minutes of the MESSAGE being received
  (TELEGRAM_PENDING_ENTRY_MINUTES, default 10; was 30 from processing time).
- PAPER: pending entry not filled by then -> removed, status PAPER_EXPIRED,
  logged in telegram_orders.csv. Nothing more happens for that message.
- LIVE: every Telegram GTT is tracked in telegram_live_gtt.json. At the deadline
  the bridge checks the GTT once: entry triggered -> left alone (trade runs on its
  SL/target). Not triggered -> GTT cancelled, status GTT_EXPIRED.
- A message already older than 10 min when processed -> EXPIRED, no order placed.
- Once entered, the 10-minute rule no longer applies.
