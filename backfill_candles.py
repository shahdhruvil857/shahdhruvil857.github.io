import os
import requests
from pprint import pprint

access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
instrument_key = "NSE_INDEX|Nifty 50"

url = f"https://api.upstox.com/v3/historical-candle/intraday/{instrument_key}/minutes/5"
headers = {
    "Accept": "application/json",
    "Authorization": f"Bearer {access_token}"
}

response = requests.get(url, headers=headers)

if response.status_code == 200:
    data = response.json()
    candles = data["data"]["candles"]
    print(f"Got {len(candles)} candles\n")
    for c in candles[:5]:
        print(c)
else:
    print("Error:", response.status_code, response.text)