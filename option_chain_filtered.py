import os
import upstox_client
from upstox_client.rest import ApiException
from pprint import pprint

configuration = upstox_client.Configuration()
configuration.access_token = os.environ["UPSTOX_ACCESS_TOKEN"]

api_instance = upstox_client.OptionsApi(upstox_client.ApiClient(configuration))

try:
    response = api_instance.get_put_call_option_chain(
        "NSE_INDEX|Nifty 50",
        "2026-08-04"
    )

    spot = response.data[0].underlying_spot_price
    print(f"Spot price: {spot}\n")

    # Only show strikes within 500 points of spot (roughly 10 strikes either side)
    near_atm = [d for d in response.data if abs(d.strike_price - spot) <= 500]

    for d in near_atm:
        call = d.call_options.market_data
        put = d.put_options.market_data
        print(f"Strike {d.strike_price}: "
              f"CALL ltp={call.ltp} oi={call.oi} iv={d.call_options.option_greeks.iv} | "
              f"PUT ltp={put.ltp} oi={put.oi} iv={d.put_options.option_greeks.iv}")

except ApiException as e:
    print("Error:", e)