# Gemini API reliability fix

## Changes
- Gemini 3.6 Flash remains the configured model.
- Application-level retries are limited to 1 for transient 429/5xx errors.
- Daily/free-tier quota errors are not retried.
- Configuration errors (400/401/402/403/404) are not retried.
- Retry waits are bounded and use the server retry hint when available.
- Structured-output failures fail closed to WAIT; no fabricated trade decision.
- Gemini output limit reduced from 900 to 700 tokens to reduce token-per-minute pressure.
- Local default daily Gemini call budget is 8.
- `google-genai` dependency floor is 1.40.0.

## IMPORTANT API key security
The key pasted into chat has been exposed. Revoke/delete it in Google AI Studio
and create a NEW key. Never put the new key in this ZIP or commit it to GitHub.

Google's current Gemini API documentation says standard API keys are being
transitioned to authorization keys, with standard-key rejection scheduled for
September 2026. If an older key stops working, create/migrate the key in
Google AI Studio.

## Test
1. Install/update dependencies:
   `pip install -U -r requirements.txt`
2. Put the NEW key into the dashboard's Gemini API Key field.
3. Restart the dashboard.
4. Click `Test Gemini API`.
5. Only start the trading bot after the test succeeds.

A 429 from Google is a project/model quota or rate-limit condition; software
cannot make a zero-quota project unlimited. Check Google AI Studio usage,
quota and billing if the test still returns 429.


## Empty-response fix (2026-09-22)
Gemini 3.x counts thinking tokens toward max_output_tokens. A very small limit such as 16 can exhaust the allowance during reasoning and produce an empty/truncated response. The test now uses minimal thinking and a larger output allowance; the trading request also uses minimal thinking and a 1200-token ceiling. Temperature was removed because Google recommends leaving Gemini 3.x sampling defaults unchanged.
