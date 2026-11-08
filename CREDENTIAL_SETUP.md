# Credential setup

Edit `secure_credentials.py` and fill in:

- `UPSTOX_API_KEY`
- `UPSTOX_PIN`
- `UPSTOX_TOTP_SECRET`
- `GEMINI_API_KEY_1`
- `GEMINI_API_KEY_2`

Do not put these values in `.env` and do not enter them in the Streamlit frontend.

## Upstox

Trade Master generates the current TOTP from the saved TOTP secret and calls the
official Upstox TOTP+PIN token endpoint. The resulting short-lived
`UPSTOX_ACCESS_TOKEN` is kept only in the running Python process and is not written
to `.env`, settings, logs, or the dashboard.

## Gemini

The bot uses Gemini 3.6 Flash. Key 1 is used for API calls 1-18, then key 2 for
calls 19-36. The counter resets each IST calendar day. After 36 calls, the Gemini
stage fails closed to `WAIT` until the next IST day.

The Streamlit settings page does not render any of these secrets.


## Important Upstox credential distinction

The automatic login uses Upstox's documented TOTP + PIN endpoint:
`POST https://api.upstox.com/v2/totp-login/authorization/token`. It needs:

- **API Key** → `UPSTOX_API_KEY`
- **6-digit Upstox PIN** → `UPSTOX_PIN`
- **TOTP seed/secret** → `UPSTOX_TOTP_SECRET`

It does **not** use the Upstox API Secret for this endpoint. Do not paste the API Secret into `UPSTOX_TOTP_SECRET`. Also do not paste the changing 6-digit authenticator code; paste the original TOTP Base32 secret/seed (the app also accepts an `otpauth://` provisioning URI).

### If the dashboard still says Not Connected

Click **Check Upstox Connection**. This build now displays the actual safe Upstox error code/message instead of hiding it behind the generic authentication error. Common cases include:

- `UDAPI100096` → API key is invalid.
- `UDAPI100097` → PIN/TOTP does not match the account.
- `UDAPI100098` → TOTP is not enabled on the Upstox account.
- `UDAPI1241` → PIN is not exactly 6 digits.
- `UDAPI1242` → TOTP is not exactly 6 digits.
- No active segments → reactivate the required segment in the Upstox app/web.

The bot never logs the API key, PIN, TOTP seed, generated TOTP, or access token.
