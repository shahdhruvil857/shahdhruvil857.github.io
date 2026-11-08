import os
import upstox_client
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
CANDLE_MINUTES = 5

current_candle = None  # dict: open, high, low, close, start_time

def get_candle_start(ts_ms):
    """Round a timestamp down to the nearest 5-minute boundary (IST)."""
    dt = datetime.fromtimestamp(int(ts_ms) / 1000, tz=IST)
    minute_bucket = (dt.minute // CANDLE_MINUTES) * CANDLE_MINUTES
    return dt.replace(minute=minute_bucket, second=0, microsecond=0)

def on_open():
    print("Connected. Subscribing to Nifty 50...")
    streamer.subscribe(["NSE_INDEX|Nifty 50"], "full")

def on_message(message):
    global current_candle

    if message.get("type") != "live_feed":
        return

    try:
        feed = message["feeds"]["NSE_INDEX|Nifty 50"]["fullFeed"]["indexFF"]["ltpc"]
        ltp = feed["ltp"]
        ltt = feed["ltt"]
    except (KeyError, TypeError):
        return

    candle_start = get_candle_start(ltt)

    if current_candle is None:
        current_candle = {"start": candle_start, "open": ltp, "high": ltp, "low": ltp, "close": ltp}
        return

    if candle_start != current_candle["start"]:
        # 5-minute window closed -> print the finished candle
        c = current_candle
        print(f"\n[CANDLE CLOSED] {c['start'].strftime('%H:%M')} IST | "
              f"O={c['open']} H={c['high']} L={c['low']} C={c['close']}\n")
        current_candle = {"start": candle_start, "open": ltp, "high": ltp, "low": ltp, "close": ltp}
    else:
        current_candle["high"] = max(current_candle["high"], ltp)
        current_candle["low"] = min(current_candle["low"], ltp)
        current_candle["close"] = ltp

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