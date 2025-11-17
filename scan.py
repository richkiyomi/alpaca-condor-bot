# main.py — Iron Condor Scanner | Pure Alpaca v2 (Realistic + Working)
import os
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv()

# ================= REALISTIC SETTINGS =================
MIN_CREDIT_RATIO = 0.25        # 25%+ of wing → realistic fill
WING_WIDTH_PCT = 0.25          # 25% of short spread → 3–10 pt wings
MIN_WING_POINTS = 3            # Never less than $3 wing
OTM_PCTS = [0.015, 0.02, 0.025]  # 1.5–2.5% OTM (weekly sweet spot)
USE_MID_PRICE = False          # Set True for conservative mid-price
# =========================================

API_KEY = os.getenv('APCA_API_KEY_ID')
API_SECRET = os.getenv('APCA_API_SECRET_KEY')

if not API_KEY or not API_SECRET:
    raise RuntimeError("Missing APCA_API_KEY_ID or APCA_API_SECRET_KEY in .env")

TRADING_BASE = 'https://api.alpaca.markets'
DATA_BASE = 'https://data.alpaca.markets'
HEADERS = {
    'APCA-API-KEY-ID': API_KEY,
    'APCA-API-SECRET-KEY': API_SECRET
}

def next_friday_dte_7_13():
    today = datetime.utcnow().date()
    days_to_fri = (4 - today.weekday()) % 7 or 7
    candidate = today + timedelta(days=days_to_fri)
    dte = (candidate - today).days
    if dte < 7:
        candidate += timedelta(days=7)
        dte += 7
    return candidate.strftime('%Y-%m-%d'), dte

def get_price(symbol):
    if symbol.upper() == 'SPX':
        print("  SPX → using SPY proxy")
        symbol = 'SPY'
    try:
        r = requests.get(f"{DATA_BASE}/v2/stocks/{symbol}/quotes/latest", headers=HEADERS, timeout=10)
        r.raise_for_status()
        price = r.json()['quote']['ap']
        print(f"  • {symbol} spot: ${price:.2f}")
        return price, symbol
    except Exception as e:
        print(f"  Price error: {e}")
        return None, symbol

def get_alpaca_chain(symbol, exp):
    calls, puts = [], []

    # === 1. Get contracts via v2/options/contracts ===
    try:
        params = {
            'underlying_symbols': symbol,
            'expiration_date': exp,
            'limit': 1000
        }
        r = requests.get(f"{TRADING_BASE}/v2/options/contracts", headers=HEADERS, params=params, timeout=20)
        print(f"  v2 Contracts API: Status {r.status_code}")
        if r.status_code != 200:
            print(f"  Response: {r.text[:200]}...")
            return [], []
        data = r.json()
        contracts = data.get('option_contracts', [])
        print(f"  • {len(contracts)} contracts for {exp}")
    except Exception as e:
        print(f"  Contracts error: {e}")
        return [], []

    if not contracts:
        return [], []

    # === 2. Get quotes via v1beta1 chain ===
    try:
        r = requests.get(f"{DATA_BASE}/v1beta1/options/{symbol}/chain", headers=HEADERS, params={'expiration_date': exp}, timeout=20)
        print(f"  v1beta1 Chain API: Status {r.status_code}")
        if r.status_code != 200:
            print(f"  Quotes response: {r.text[:200]}...")
            return [], []
        chain = r.json()
        quote_map = {
            q['symbol']: q for q in chain.get('calls', []) + chain.get('puts', [])
            if q.get('bid_price', 0) > 0 and q.get('ask_price', 0) > 0
        }
        print(f"  • {len(quote_map)} liquid quotes")
    except Exception as e:
        print(f"  Quotes error: {e}")
        return [], []

    # === 3. Merge contracts + quotes ===
    for c in contracts:
        q = quote_map.get(c['symbol'])
        if q:
            c.update({
                'bid_price': q.get('bid_price', 0),
                'ask_price': q.get('ask_price', 0)
            })
        else:
            c['bid_price'] = c['ask_price'] = 0

    calls = sorted([c for c in contracts if c['type'] == 'call' and c['bid_price'] > 0], key=lambda x: x['strike_price'])
    puts  = sorted([c for c in contracts if c['type'] == 'put'  and c['bid_price'] > 0], key=lambda x: x['strike_price'], reverse=True)

    print(f"  • Liquid: {len(calls)} calls, {len(puts)} puts")
    return calls, puts

def mid_price(opt):
    return (opt['bid_price'] + opt['ask_price']) / 2

class IronCondorScanner:
    def __init__(self):
        self.results = []

    def find_best_condor(self, symbol, spot, exp):
        calls, puts = get_alpaca_chain(symbol, exp)
        if len(calls) < 5 or len(puts) < 5:
            print("  Insufficient liquid options")
            return

        best_score = -999
        best = None

        for otm in OTM_PCTS:
            put_short_target = spot * (1 - otm)
            call_short_target = spot * (1 + otm)
            put_short = min(puts, key=lambda x: abs(x['strike_price'] - put_short_target))
            call_short = min(calls, key=lambda x: abs(x['strike_price'] - call_short_target))
            if call_short['strike_price'] <= put_short['strike_price']:
                continue

            profit_range = call_short['strike_price'] - put_short['strike_price']
            wing = max(MIN_WING_POINTS, int(profit_range * WING_WIDTH_PCT))
            put_long_strike = put_short['strike_price'] - wing
            call_long_strike = call_short['strike_price'] + wing

            put_long = next((p for p in puts if abs(p['strike_price'] - put_long_strike) < 0.01), None)
            if not put_long:
                put_long = min((p for p in puts if p['strike_price'] <= put_long_strike),
                               key=lambda p: abs(p['strike_price'] - put_long_strike), default=None)
            call_long = next((c for c in calls if abs(c['strike_price'] - call_long_strike) < 0.01), None)
            if not call_long:
                call_long = min((c for c in calls if c['strike_price'] >= call_long_strike),
                                key=lambda c: abs(c['strike_price'] - call_long_strike), default=None)

            if not put_long or not call_long:
                continue

            if USE_MID_PRICE:
                put_credit = mid_price(put_short) - mid_price(put_long)
                call_credit = mid_price(call_short) - mid_price(call_long)
            else:
                put_credit = put_short['bid_price'] - put_long['ask_price']
                call_credit = call_short['bid_price'] - call_long['ask_price']

            total_credit = put_credit + call_credit
            if total_credit <= 0:
                continue

            if total_credit >= wing:
                print(f"  Credit ${total_credit:.2f} ≥ wing ${wing:.2f} — skipping")
                continue

            max_loss = (wing - total_credit) * 100
            max_profit = total_credit * 100
            credit_ratio = total_credit / wing
            rr_ratio = max_loss / max_profit if max_profit > 0 else 999

            if credit_ratio < MIN_CREDIT_RATIO or max_loss > 3000:
                continue

            score = (credit_ratio * 100) + (total_credit * 10) - (rr_ratio * 5)

            if score > best_score:
                best_score = score
                best = {
                    'symbol': symbol, 'spot': spot, 'expiration': exp,
                    'put_long': put_long, 'put_short': put_short,
                    'call_short': call_short, 'call_long': call_long,
                    'wing': wing, 'credit': total_credit, 'max_loss': max_loss, 'max_profit': max_profit,
                    'credit_ratio': credit_ratio, 'rr_ratio': rr_ratio,
                    'profit_range': profit_range, 'score': score
                }

        if best:
            self.results.append(best)
            self._print_legs(best)

    def _print_legs(self, c):
        pl, ps, cs, cl = c['put_long'], c['put_short'], c['call_short'], c['call_long']
        print(f"  BEST Iron Condor: Credit ${c['credit']:.2f}")
        print(f"    PUT:  BUY {pl['symbol']} @ ${pl['strike_price']:.0f} (ask ${pl['ask_price']:.2f})")
        print(f"          SELL {ps['symbol']} @ ${ps['strike_price']:.0f} (bid ${ps['bid_price']:.2f})")
        print(f"    CALL: SELL {cs['symbol']} @ ${cs['strike_price']:.0f} (bid ${cs['bid_price']:.2f})")
        print(f"          BUY  {cl['symbol']} @ ${cl['strike_price']:.0f} (ask ${cl['ask_price']:.2f})")
        print(f"    Max P/L: +${c['max_profit']:.0f} / –${c['max_loss']:.0f} | R/R: 1:{1/c['rr_ratio']:.2f}")

    def display_table(self, dte):
        if not self.results:
            print(f"\nNo valid condors found (DTE={dte})")
            return
        self.results.sort(key=lambda x: x['score'], reverse=True)
        print(f"\n{'='*140}")
        print(f"{'Rank':<4} {'Sym':<6} {'DTE':<4} {'Exp':<10} {'Credit':<7} {'MaxP':<6} {'MaxL':<6} {'Cred%':<6} {'R/R':<5} {'Range':<6} {'Score':<6}")
        print("-"*140)
        for i, r in enumerate(self.results, 1):
            print(f"{i:<4} {r['symbol']:<6} {dte:<4} {r['expiration']:<10} "
                  f"${r['credit']:<6.2f} ${r['max_profit']:<5.0f} ${r['max_loss']:<5.0f} "
                  f"{r['credit_ratio']:<5.1%} {r['rr_ratio']:<4.1f} {r['profit_range']:<5.0f} {r['score']:<6.1f}")
        print("="*140)
        best = self.results[0]
        print(f"\nTOP PICK: {best['symbol']} | Credit ${best['credit']:.2f} | Wing ${best['wing']:.0f} | Range ${best['profit_range']:.0f} pts")

def main():
    symbols = []
    print("Enter symbols (one per line). Empty → scan.")
    while True:
        s = input("Symbol: ").strip().upper()
        if not s: break
        symbols.append(s)

    if not symbols:
        return

    exp, dte = next_friday_dte_7_13()
    print(f"\nTarget: {exp} (DTE {dte})")

    scanner = IronCondorScanner()
    for sym in symbols:
        print(f"\n--- Analyzing {sym} ---")
        spot, actual_sym = get_price(sym)
        if spot:
            scanner.find_best_condor(actual_sym, spot, exp)
    scanner.display_table(dte)

if __name__ == "__main__":
    main()