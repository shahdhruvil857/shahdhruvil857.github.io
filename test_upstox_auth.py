"""Run this from the trade_master_work folder to diagnose Upstox TOTP login."""
from token_manager import auto_refresh_token_with_totp, get_last_auth_error, validate_token

print("Checking Upstox TOTP + PIN authentication...")
token = auto_refresh_token_with_totp()
if not token:
    print("FAILED")
    print("Reason:", get_last_auth_error() or "Unknown authentication error")
    raise SystemExit(1)

print("TOTP token generated successfully.")
print("Profile validation:", "OK" if validate_token() else "FAILED")
