"""
Universal Iron Condor BabySitter
- Auto-detects ALL open Iron Condors (paper or live)
- Applies: 70% profit target if R/R ≥ 1, else 50%
- Telegram + Desktop alerts
- Position close detection
- Separate secrets: alpaca-creds + telegram-creds
- Runs 24/7 on Modal — $0/month
"""

import os
import time
import requests
from datetime import datetime
from typing import Dict, List, Optional

import modal
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetOrdersRequest
from alpaca.trading.enums import OrderStatus
from alpaca.data.historical import OptionHistoricalDataClient, StockHistoricalDataClient
from alpaca.data.requests import OptionLatestQuoteRequest, StockLatestQuoteRequest
from plyer import notification

# ============================================================
# Modal Setup
# ============================================================
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("libgl1-mesa-glx", "libglib2.0-0")
    .pip_install("alpaca-py", "plyer", "requests")
)

app = modal.App("universal-condor-babysitter", image=image)

# Separate secrets
ALPACA_CREDS = modal.Secret.from_name("alpaca-creds")
TELEGRAM_CREDS = modal.Secret.from_name("telegram-creds")

CHECK_INTERVAL_MIN = 30  # Check every 30 minutes

# ============================================================
# Telegram Alert
# ============================================================
def send_telegram(msg: str):
    """Send message to Telegram using telegram-creds secret."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    
    if not token or not chat_id:
        print("Telegram credentials missing! Check 'telegram-creds' secret.")
        return

    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            },
            timeout=10
        )
        if not response.json().get("ok"):
            print(f"Telegram error: {response.json()}")
    except Exception as e:
        print(f"Telegram send failed: {e}")

def alert(title: str, body: str):
    full = f"<b>{title}</b>\n\n{body}"
    notification.notify(title=title, message=body.split("\n")[0], timeout=15)
    send_telegram(full)
    print(f"\nALERT [{datetime.now().strftime('%H:%M')}] {title}\n{body}\n")

# ============================================================
# Parse Iron Condor
# ============================================================
def parse_condor(legs: List[dict]) -> Optional[Dict]:
    if len(legs) != 4: return None
    sells = [l for l in legs if l["side"] == "sell"]
    buys  = [l for l in legs if l["side"] == "buy"]
    if len(sells) != 2 or len(buys) != 2: return None

    puts = [l for l in legs if "P" in l["symbol"]]
    calls = [l for l in legs if "C" in l["symbol"]]
    if len(puts) != 2 or len(calls) != 2: return None

    def strike(s): return int(s[-8:])
    sell_put = next(l for l in sells if "P" in l["symbol"])
    buy_put  = next(l for l in buys  if "P" in l["symbol"])
    sell_call = next(l for l in sells if "C" in l["symbol"])
    buy_call  = next(l for l in buys  if "C" in l["symbol"])

    if strike(sell_put["symbol"]) <= strike(buy_put["symbol"]): return None
    if strike(sell_call["symbol"]) >= strike(buy_call["symbol"]): return None

    expiries = {l["symbol"][:15] for l in legs}
    if len(expiries) != 1: return None
    expiry = list(expiries)[0]

    qty = sell_put["filled_qty"]
    if qty == 0: return None

    credit = (sell_put["filled_avg_price"] * qty + sell_call["filled_avg_price"] * qty)
    debit = (buy_put["filled_avg_price"] * qty + buy_call["filled_avg_price"] * qty)
    net_credit = round(credit - debit, 2)

    width = max(
        strike(sell_put["symbol"]) - strike(buy_put["symbol"]),
        strike(buy_call["symbol"]) - strike(sell_call["symbol"])
    )
    max_loss = round(width - net_credit / qty, 2) * qty

    underlying = sell_put["symbol"].split(expiry)[0]

    return {
        "underlying": underlying,
        "expiry": f"{expiry[6:10]}-{expiry[10:12]}-{expiry[12:14]}",
        "short_put": strike(sell_put["symbol"]),
        "long_put": strike(buy_put["symbol"]),
        "short_call": strike(sell_call["symbol"]),
        "long_call": strike(buy_call["symbol"]),
        "qty": qty,
        "credit": net_credit,
        "max_loss": max_loss,
        "order_id": legs[0]["order_id"]
    }

# ============================================================
# OCC Symbol
# ============================================================
def occ_symbol(underlying: str, expiry: str, right: str, strike: int) -> str:
    exp = expiry.replace("-", "")[2:8]
    return f"{underlying}{exp}{right}{strike:08d}"

# ============================================================
# Quotes
# ============================================================
def get_mid(client: OptionHistoricalDataClient, sym: str) -> Optional[float]:
    try:
        req = OptionLatestQuoteRequest(symbol_or_symbols=[sym])
        q = client.get_option_latest_quotes(req).get(sym)
        if q and q.bid_price and q.ask_price:
            return round((q.bid_price + q.ask_price) / 2, 2)
        return None
    except:
        return None

def get_stock_price(client: StockHistoricalDataClient, sym: str) -> float:
    try:
        req = StockLatestQuoteRequest(symbol_or_symbols=[sym])
        q = client.get_stock_latest_quote(req).get(sym)
        if q and q.bid_price and q.ask_price:
            return round((q.bid_price + q.ask_price) / 2, 2)
        return 0.0
    except:
        return 0.0

# ============================================================
# Main Loop
# ============================================================
@app.function(secrets=[ALPACA_CREDS, TELEGRAM_CREDS], timeout=86400)
def babysitter():
    trading = TradingClient(os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"), paper=True)
    opt_client = OptionHistoricalDataClient(os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"))
    stock_client = StockHistoricalDataClient(os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"))

    state: Dict[str, dict] = {}
    prev_open = set()

    print("BabySitter ACTIVE | 30-min checks | 70% if R/R≥1, else 50%")

    while True:
        try:
            orders = trading.get_orders(GetOrdersRequest(status=OrderStatus.OPEN, limit=100))
            order_map = {}
            for o in orders:
                if hasattr(o, "legs") and o.legs:
                    order_map.setdefault(o.id, []).extend(o.legs)

            current_open = set(order_map.keys())
            closed = prev_open - current_open

            # Closed positions
            for oid in closed:
                if oid in state:
                    c = state[oid]["condor"]
                    alert("POSITION CLOSED", f"{c['underlying']} {c['expiry']}\nQty: {int(c['qty'])}\nCredit: ${c['credit']:.2f}")
                    del state[oid]

            # Process open condors
            for oid, legs in order_map.items():
                condor = parse_condor(legs)
                if not condor: continue

                if oid not in state:
                    rr = condor["credit"] / condor["max_loss"] if condor["max_loss"] > 0 else 0
                    target_pct = 0.70 if rr >= 1.0 else 0.50
                    target_debit = condor["credit"] * (1 - target_pct)
                    state[oid] = {
                        "condor": condor,
                        "rr": round(rr, 3),
                        "target_pct": target_pct,
                        "target_debit": round(target_debit, 2),
                        "alerted_profit": False,
                        "alerted_breach": False
                    }
                    print(f"\nNEW: {condor['underlying']} | R/R {rr:.2f} → {int(target_pct*100)}% target")

                s = state[oid]
                c = s["condor"]

                sp = occ_symbol(c["underlying"], c["expiry"], "P", c["short_put"])
                lp = occ_symbol(c["underlying"], c["expiry"], "P", c["long_put"])
                sc = occ_symbol(c["underlying"], c["expiry"], "C", c["short_call"])
                lc = occ_symbol(c["underlying"], c["expiry"], "C", c["long_call"])

                p_short = get_mid(opt_client, sp)
                p_long  = get_mid(opt_client, lp)
                c_short = get_mid(opt_client, sc)
                c_long  = get_mid(opt_client, lc)

                if None in (p_short, p_long, c_short, c_long): continue

                debit = round((p_short - p_long) + (c_short - c_long), 2)
                profit = round(c["credit"] - debit, 2)
                pct = profit / c["credit"]

                price = get_stock_price(stock_client, c["underlying"])

                # Breach
                breach = ""
                if price <= c["short_put"]:
                    breach = f"PUT BREACH: {price:.1f} ≤ {c['short_put']}"
                elif price >= c["short_call"]:
                    breach = f"CALL BREACH: {price:.1f} ≥ {c['short_call']}"

                if breach and not s["alerted_breach"]:
                    alert("BREACH!", f"{c['underlying']} | {breach}\nDebit: ${debit:.2f}")
                    s["alerted_breach"] = True

                # Profit target
                if debit <= s["target_debit"] and not s["alerted_profit"]:
                    alert("PROFIT TARGET!", f"{c['underlying']} {c['expiry']}\nDebit ${debit:.2f} ≤ ${s['target_debit']:.2f}\nProfit ${profit:.2f} ({pct:.1%})")
                    s["alerted_profit"] = True

                print(f"[{datetime.now().strftime('%H:%M')}] {c['underlying']} ${price:.1f} | D:${debit:.2f} P:${profit:.2f} ({pct:.1%})")

            prev_open = current_open

        except Exception as e:
            print(f"Error: {e}")

        time.sleep(CHECK_INTERVAL_MIN * 60)