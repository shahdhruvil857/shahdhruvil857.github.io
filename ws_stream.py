import os
import upstox_client

def on_open():
    print("Connected. Subscribing to Nifty 50...")
    streamer.subscribe(["NSE_INDEX|Nifty 50"], "full")

def on_message(message):
    print(message)

def on_error(error):
    print("Error:", error)

def on_close():
    print("Connection closed")

configuration = upstox_client.Configuration()
configuration.access_token = os.environ["UPSTOX_ACCESS_TOKEN"]

streamer = upstox_client.MarketDataStreamerV3(
    upstox_client.ApiClient(configuration))

streamer.on("open", on_open)
streamer.on("message", on_message)
streamer.on("error", on_error)
streamer.on("close", on_close)

streamer.connect()