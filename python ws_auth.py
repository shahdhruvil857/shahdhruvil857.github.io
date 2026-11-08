import os
import upstox_client
from upstox_client.rest import ApiException

configuration = upstox_client.Configuration()
configuration.access_token = os.environ["UPSTOX_ACCESS_TOKEN"]

api_instance = upstox_client.WebsocketApi(upstox_client.ApiClient(configuration))

try:
    response = api_instance.get_market_data_feed_authorize(api_version="2.0")
    print("WebSocket URL:", response.data.authorized_redirect_uri)
except ApiException as e:
    print("Error:", e)