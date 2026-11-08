import os
import upstox_client
from upstox_client.rest import ApiException

configuration = upstox_client.Configuration()
configuration.access_token = os.environ["UPSTOX_ACCESS_TOKEN"]

api_client = upstox_client.ApiClient(configuration)
market_api = upstox_client.MarketQuoteApi(api_client)

try:
    response = market_api.get_full_market_quote(
        symbol="NSE_INDEX|Nifty 50",
        api_version="v2"
    )
    print(response)
except ApiException as e:
    print("Error:", e)