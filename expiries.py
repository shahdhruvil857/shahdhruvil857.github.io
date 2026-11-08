"""
Prints available expiry dates for ALL indices in config.py's INSTRUMENTS
dict (NIFTY, BANKNIFTY, SENSEX), AND shows the active expiry the running
bot would actually use for each -- so you can confirm at a glance that
the auto-resolver will pick a valid future expiry without editing
config.py.

Usage:
    python expiries.py
"""

import os
import sys
import upstox_client
from upstox_client.rest import ApiException

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from config import INSTRUMENTS, IST
from expiry_resolver import ExpiryResolver
from datetime import datetime

configuration = upstox_client.Configuration()
configuration.access_token = os.environ["UPSTOX_ACCESS_TOKEN"]

api_instance = upstox_client.OptionsApi(upstox_client.ApiClient(configuration))

any_mismatch = False
today_str = datetime.now(IST).strftime("%Y-%m-%d")

print(f"Today (IST): {today_str}")
print("=" * 60)

for symbol, cfg in INSTRUMENTS.items():
    instrument_key = cfg["instrument_key"]
    configured_expiry = cfg["expiry"]

    print(f"\n=== {symbol} ({instrument_key}) ===")
    print(f"  Configured expiry (hint): {configured_expiry}")

    try:
        response = api_instance.get_option_contracts(instrument_key)
        expiries = sorted(set(str(c.expiry)[:10] for c in response.data))
    except ApiException as e:
        print(f"  Error fetching expiries: {e}")
        continue

    if not expiries:
        print("  Broker returned no expiries.")
        continue

    nearest_dates = expiries[:6]
    for e in nearest_dates:
        marker = " <- configured" if e.startswith(configured_expiry) else ""
        expired = " (EXPIRED)" if e < today_str else ""
        print(f"  - {e}{marker}{expired}")

    # Run the same resolver the bot uses so the operator can see exactly
    # what expiry the bot would pick right now.
    resolver = ExpiryResolver(symbol, instrument_key, configured_expiry=configured_expiry)
    active = resolver.get_active_expiry(force_refresh=True)
    if active:
        if active == configured_expiry:
            print(f"  -> Active expiry: {active} (configured value is still valid -- used as-is)")
        else:
            print(f"  -> Active expiry: {active} (auto-resolved: configured '{configured_expiry}' "
                  f"is stale/expired -- bot will use this instead)")
            any_mismatch = True
    else:
        print(f"  -> Active expiry: NONE (no valid future expiry could be resolved)")
        any_mismatch = True

print("\n" + "=" * 60)
if any_mismatch:
    print("NOTE: at least one index had a stale/invalid configured expiry.")
    print("      The bot will auto-resolve a valid future expiry at startup,")
    print("      so no config edit is required. The values above show what")
    print("      it will actually use.")
else:
    print("All configured expiries are valid. The auto-resolver will use them as-is.")
