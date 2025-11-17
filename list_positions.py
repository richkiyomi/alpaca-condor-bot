# list_positions.py — dump current Alpaca positions (LIVE)

import os
import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("APCA_API_KEY_ID")
API_SECRET = os.getenv("APCA_API_SECRET_KEY")

if not API_KEY or not API_SECRET:
    raise RuntimeError("APCA_API_KEY_ID and APCA_API_SECRET_KEY are required in .env")

BASE_URL = "https://api.alpaca.markets"  # LIVE trading API

HEADERS = {
    "APCA-API-KEY-ID": API_KEY,
    "APCA-API-SECRET-KEY": API_SECRET,
}

def get_positions():
    url = f"{BASE_URL}/v2/positions"
    resp = requests.get(url, headers=HEADERS, timeout=15)

    print(f"Status: {resp.status_code}")
    try:
        data = resp.json()
    except Exception:
        print("Non-JSON response:")
        print(resp.text)
        return

    if resp.status_code != 200:
        print("Error body:")
        print(data)
        return

    if not data:
        print("No open positions.")
        return

    print("\nOpen positions:")
    for p in data:
        symbol = p.get("symbol")
        qty = p.get("qty")
        side = p.get("side")
        market_value = p.get("market_value")
        unrealized_pl = p.get("unrealized_pl")
        avg_entry = p.get("avg_entry_price")

        print(
            f"  {symbol:<8} {side:<4} qty={qty:<5} "
            f"avg_entry={avg_entry}  "
            f"mkt_val={market_value}  "
            f"unrealized_pl={unrealized_pl}"
        )

if __name__ == "__main__":
    get_positions()
