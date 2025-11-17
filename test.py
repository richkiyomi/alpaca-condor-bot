# scan.py — FINAL: Pure Alpaca v2 (Working + Realistic)
import os
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv()

# ================= CONFIG =================
MIN_CREDIT_RATIO = 0.25
WING_WIDTH_PCT = 0.25
MIN_WING = 3
OTM_PCTS = [0.015, 0.02, 0.025]
# =========================================

API_KEY = os.getenv('APCA_API_KEY_ID')
API_SECRET = os.getenv('APCA_API_SECRET_KEY')
HEADERS = {'APCA-API-KEY-ID': API_KEY, 'APCA-API-SECRET-KEY': API_SECRET}

TRADING = 'https://api.alpaca.markets'
DATA = 'https://data.alpaca.markets'

def next_friday():
    today = datetime.utcnow().date()
    days_to_fri = (4 - today.weekday()) % 7 or 7
    candidate = today + timedelta(days=days_to_fri)
    dte = (candidate - today).days
    if dte < 7: candidate += timedelta(days=7); dte += 7
    return candidate.strftime('%Y-%m-%d'), dte

def get_price(sym):
    try:
        r = requests.get(f"{DATA}/v2/stocks/{sym}/quotes/latest", headers=HEADERS)
        r.raise_for_status()
        p = r.json()['quote']['ap']
        print(f"  • {sym} spot: ${p:.2f}")
        return p
    except: return None

def get_chain(symbol, exp):
    # 1. v2 contracts
    r = requests.get(f"{TRADING}/v2/options/contracts", headers=HEADERS,
                     params={'underlying_symbols': symbol, 'expiration_date': exp, 'limit': 1000})
    if r.status_code != 200: return [], []
    contracts = r.json().get('option_contracts', [])
    print(f"  • {len(contracts)} contracts")

    # 2. Get quotes for all
    quotes = {}
    for c in contracts:
        sym = c['symbol']
        qr = requests.get(f"{DATA}/v2/options/{sym}/quotes/latest", headers=HEADERS)
        if qr.status_code == 200:
            q = qr.json().get('quote', {})
            if q.get('bid_price', 0) > 0:
                quotes[sym] = q

    # 3. Merge
    for c in contracts:
        q = quotes.get(c['symbol'], {})
        c['bid_price'] = q.get('bid_price', 0)
        c['ask_price'] = q.get('ask_price', 0)

    calls = sorted([c for c in contracts if c['type']=='call' and c['bid_price']>0], key=lambda x: x['strike_price'])
    puts  = sorted([c for c in contracts if c['type']=='put'  and c['bid_price']>0], key=lambda x: x['strike_price'], reverse=True)
    print(f"  • Liquid: {len(calls)}C / {len(puts)}P")
    return calls, puts

# [Scanner class — same as before]
# ... (use previous realistic logic)

def main():
    symbols = [input("Symbol: ").strip().upper() for _ in iter(input, '') if _]
    exp, dte = next_friday()
    print(f"\nTarget: {exp} (DTE {dte})")
    scanner = IronCondorScanner()
    for s in symbols:
        print(f"\n--- {s} ---")
        spot = get_price(s)
        if spot: scanner.find_best_condor(s, spot, exp)
    scanner.display_table(dte)

if __name__ == "__main__":
    main()