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
    pprint(response.data[0])   # just print the first strike for now
except ApiException as e:
    print("Error:", e)