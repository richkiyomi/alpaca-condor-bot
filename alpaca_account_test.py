# alpaca_opra_test.py
import os
import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("APCA_API_KEY_ID")

API_SECRET = os.getenv("APCA_API_SECRET_KEY")


if not API_KEY or not API_SECRET:
    raise RuntimeError("Missing APCA_API_KEY_ID or APCA_API_SECRET_KEY in .env")

TRADING_BASE = "https://api.alpaca.markets"       # LIVE trading
DATA_BASE    = "https://data.alpaca.markets"      # Live data

headers = {
    "APCA-API-KEY-ID": API_KEY,
    "APCA-API-SECRET-KEY": API_SECRET,
}

session = requests.Session()
session.headers.update(headers)

# -------------------------------
# 1. Check account identity
# -------------------------------
def check_account():
    print("\n=== CHECKING ACCOUNT ===")
    try:
        r = session.get(f"{TRADING_BASE}/v2/account", timeout=15)
        print("Status:", r.status_code)
        print("Body :", r.text[:500])
    except Exception as e:
        print("Error:", e)

# -------------------------------
# 2. Fetch ONE contract symbol
# -------------------------------
def get_one_option_symbol(underlying="QQQ"):
    print("\n=== FETCHING ONE OPTION CONTRACT SYMBOL ===")
    try:
        params = {
            "underlying_symbols": underlying,
            "expiration_date": "2025-12-19",  # any valid date
            "limit": 1
        }
        r = session.get(
            f"{TRADING_BASE}/v2/options/contracts",
            params=params,
            timeout=15
        )
        print("Status:", r.status_code)
        print("Body :", r.text[:500])

        if r.status_code != 200:
            return None

        data = r.json()
        contracts = data.get("option_contracts", [])
        if not contracts:
            print("No contracts returned.")
            return None

        sym = contracts[0].get("symbol")
        print("Test option contract symbol:", sym)
        return sym

    except Exception as e:
        print("Error:", e)
        return None

# -------------------------------
# 3. Test OPRA snapshot permission
# -------------------------------
def test_opra_snapshot(option_symbol):
    print("\n=== TESTING OPRA SNAPSHOT ENDPOINT ===")
    try:
        params = {
            "symbols": option_symbol,
            "feed": "opra"
        }

        url = f"{DATA_BASE}/v1beta1/options/snapshots"
        r = session.get(url, params=params, timeout=15)

        print("Status:", r.status_code)
        print("URL:", r.url)
        print("Response body:", r.text[:500])

    except Exception as e:
        print("Error:", e)

# -------------------------------
# Run tests
# -------------------------------
if __name__ == "__main__":
    check_account()
    sym = get_one_option_symbol("QQQ")  # or SPY, AAPL, MSFT

    if sym:
        test_opra_snapshot(sym)
    else:
        print("Could not retrieve symbol → skipping OPRA test.")
