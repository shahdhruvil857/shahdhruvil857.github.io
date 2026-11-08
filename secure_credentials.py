"""
LOCAL SERVER-SIDE CREDENTIALS
-----------------------------
Put your private credentials in this file only.

This file is intentionally NOT exposed by the Streamlit frontend and is
excluded from Git by .gitignore. It is still readable by anyone who has
filesystem access to this project, so do not publish or share this file.
"""

# Upstox credentials used by the official TOTP + PIN login endpoint.
# IMPORTANT: UPSTOX_TOTP_SECRET is the Base32 TOTP seed/provisioning secret,
# NOT the Upstox API Secret and NOT the current 6-digit TOTP code.
# The API Secret is intentionally not needed by the TOTP+PIN endpoint.
UPSTOX_API_KEY = "6fb27def-19ca-443f-b5cd-5eaef696ce02"
UPSTOX_PIN = "903325"
UPSTOX_TOTP_SECRET = "FEVSF5RXJHLSQ2D2O54ZCCCQN7AFP35N"

# Gemini keys are used sequentially: key 1 for 18 API calls, then key 2 for
# the next 18 API calls. The counter resets at the start of each IST day.
GEMINI_API_KEY_1 = "AIzaSyCj_oLUhr0TfsrTbOwkdi1PiLIhAFl9PNU"
GEMINI_API_KEY_2 = "AIzaSyB-n0x2JJU8go_LDlmcC2KeiUJ3U2iHQWE"
GEMINI_CALLS_PER_KEY = 18


# Telegram user-account connection (Telethon). Fill these locally; never publish this file.
TELEGRAM_API_ID = 33314003
TELEGRAM_API_HASH = "ca4e59b58aeaf0e00d37b84eb5c3a126"
TELEGRAM_PHONE = "+918511222219"