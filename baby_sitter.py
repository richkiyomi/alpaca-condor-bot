# baby_sitter.py
#
# Universal Iron Condor BabySitter (Alpaca + Modal)
#
# - Watches open multi-leg option orders (MLEG) on Alpaca
# - Detects filled short iron condors (from order legs)
# - Uses OPRA mid-quotes to compute current debit / P&L
# - Auto-closes condor via *multi-leg* BUY order when:
#       * Profit target hit (70% if R/R ≥ 1, else 50%)
#       * Stop-loss level breached
# - Sends Telegram alerts for:
#       * New condor detected
#       * Profit / stop events
#       * Close order submissions / failures
#
# Assumptions:
# - You submit OPENING condors as MLEG orders via alpaca-py.
# - Legs have filled_avg_price / filled_qty once partially or fully filled.
# - Alpaca + OPRA access is enabled and working.
# - Modal secrets:
#       "alpaca-creds": APCA_API_KEY_ID, APCA_API_SECRET_KEY (or ALPACA_API_KEY, ALPACA_SECRET_KEY)
#       "telegram-creds": TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
#
# Run on Modal:
#   modal deploy baby_sitter.py
#   modal run baby_sitter.py::run_babysitter
# Or create a schedule in the Modal UI.

import os
import time
from datetime import datetime
from typing import Dict, List, Optional

import requests
import modal

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetOrdersRequest, OrderRequest, OptionLegRequest
from alpaca.trading.enums import (
    OrderStatus,
    OrderSide,
    OrderType,
    TimeInForce,
    OrderClass,
)
from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import OptionLatestQuoteRequest, StockLatestQuoteRequest

# =====================================================================================
# Modal setup
# =====================================================================================

image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("alpaca-py", "requests")
)

app = modal.App("alpaca-condor-babysitter", image=image)

ALPACA_CREDS = modal.Secret.from_name("alpaca-creds")
TELEGRAM_CREDS = modal.Secret.from_name("telegram-creds")

CHECK_INTERVAL_MIN = 30  # how often to poll, in minutes

# =====================================================================================
# Telegram alert helpers
# =====================================================================================

def send_telegram(message: str) -> None:
    """Send a message to Telegram using credentials from `telegram-creds`."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        print("Telegram credentials missing! Check 'telegram-creds' secret.")
        return

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        if not resp.json().get("ok"):
            print(f"[Telegram] Error: {resp.json()}")
    except Exception as e:
        print(f"[Telegram] Send failed: {e}")


def alert(title: str, body: str) -> None:
    """Unified alert: print + Telegram."""
    ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n=== ALERT @ {ts} UTC ===")
    print(title)
    print(body)
    print("=" * 40)

    full = f"<b>{title}</b>\n\n{body}"
    send_telegram(full)

# =====================================================================================
# Helpers for parsing OCC symbols & condor structure
# =====================================================================================

def parse_underlying_and_expiry(symbol: str) -> tuple[str, str]:
    """
    Parse OCC option symbol into (underlying, 'YYYY-MM-DD').

    Example: 'MSFT251219C00525000' -> ('MSFT', '2025-12-19')
    """
    i = 0
    while i < len(symbol) and not symbol[i].isdigit():
        i += 1
    underlying = symbol[:i]
    y = int("20" + symbol[i : i + 2])
    m = int(symbol[i + 2 : i + 4])
    d = int(symbol[i + 4 : i + 6])
    expiry = f"{y:04d}-{m:02d}-{d:02d}"
    return underlying, expiry


def strike_from_occ(symbol: str) -> float:
    """
    Extract strike from OCC symbol as a float.
    OCC stores strike as 8 digits with 3 decimal places.
    Example: '00525000' -> 525.000
    """
    return int(symbol[-8:]) / 1000.0


def parse_condor(legs: List[dict]) -> Optional[Dict]:
    """
    Given 4 leg dictionaries from a multi-leg order, detect a SHORT iron condor.

    Returns a dict with condensed info, or None if not a valid structure / not filled.
    """
    if len(legs) != 4:
        return None

    sells = [l for l in legs if l.get("side") == "sell"]
    buys = [l for l in legs if l.get("side") == "buy"]
    if len(sells) != 2 or len(buys) != 2:
        return None

    puts = [l for l in legs if "P" in l.get("symbol", "")]
    calls = [l for l in legs if "C" in l.get("symbol", "")]
    if len(puts) != 2 or len(calls) != 2:
        return None

    # Identify which put/call is short vs long
    sell_put = next((l for l in sells if "P" in l["symbol"]), None)
    buy_put = next((l for l in buys if "P" in l["symbol"]), None)
    sell_call = next((l for l in sells if "C" in l["symbol"]), None)
    buy_call = next((l for l in buys if "C" in l["symbol"]), None)
    if not all([sell_put, buy_put, sell_call, buy_call]):
        return None

    # Strikes
    sp_strike = strike_from_occ(sell_put["symbol"])
    lp_strike = strike_from_occ(buy_put["symbol"])
    sc_strike = strike_from_occ(sell_call["symbol"])
    lc_strike = strike_from_occ(buy_call["symbol"])

    # Condor geometry: short put above long put, short call below long call
    if sp_strike <= lp_strike:
        return None
    if sc_strike >= lc_strike:
        return None

    # All legs should share same underlying/expiry
    underlying, expiry = parse_underlying_and_expiry(sell_put["symbol"])
    for leg in legs:
        u2, e2 = parse_underlying_and_expiry(leg["symbol"])
        if u2 != underlying or e2 != expiry:
            return None

    # Use filled_qty (contracts) from the *short put* leg as canonical size
    qty = float(sell_put.get("filled_qty") or 0)
    if qty <= 0:
        # Not actually filled yet -> nothing to babysit
        return None

    # Per-contract prices (credit positive, debit positive)
    sp_price = float(sell_put.get("filled_avg_price") or 0.0)
    sc_price = float(sell_call.get("filled_avg_price") or 0.0)
    lp_price = float(buy_put.get("filled_avg_price") or 0.0)
    lc_price = float(buy_call.get("filled_avg_price") or 0.0)

    # Net credit per condor (per 1x) in dollars-per-contract
    credit_per = round((sp_price + sc_price) - (lp_price + lc_price), 2)

    # Width per side in dollars (use *narrower* side, conservative)
    put_width = sp_strike - lp_strike
    call_width = lc_strike - sc_strike
    width = min(put_width, call_width)

    max_profit = round(credit_per * 100 * qty, 2)
    max_loss = round((width - credit_per) * 100 * qty, 2) if width > credit_per else None

    return {
        "underlying": underlying,
        "expiry": expiry,
        "short_put_sym": sell_put["symbol"],
        "long_put_sym": buy_put["symbol"],
        "short_call_sym": sell_call["symbol"],
        "long_call_sym": buy_call["symbol"],
        "short_put_strike": sp_strike,
        "long_put_strike": lp_strike,
        "short_call_strike": sc_strike,
        "long_call_strike": lc_strike,
        "qty": qty,
        "credit_per": credit_per,   # per condor, per contract
        "max_profit": max_profit,   # total $ at size qty
        "max_loss": max_loss,       # total $ at size qty (approx)
        "order_id": legs[0].get("order_id"),
    }

# =====================================================================================
# Market data helpers (OPRA + stock)
# =====================================================================================

def get_option_mid(opt_client: OptionHistoricalDataClient, symbol: str) -> Optional[float]:
    """Get mid-price ( (bid+ask)/2 ) for an option symbol via OPRA."""
    try:
        req = OptionLatestQuoteRequest(symbol_or_symbols=[symbol])
        data = opt_client.get_option_latest_quote(req)
        quote = data.get(symbol)
        if not quote:
            return None
        bp = getattr(quote, "bid_price", None)
        ap = getattr(quote, "ask_price", None)
        if bp is None or ap is None or bp <= 0 or ap <= 0:
            return None
        return round((bp + ap) / 2.0, 2)
    except Exception as e:
        print(f"[OPRA] Error for {symbol}: {e}")
        return None


def get_stock_mid(stock_client: StockHistoricalDataClient, symbol: str) -> Optional[float]:
    """Get mid ( (bid+ask)/2 ) for the underlying stock."""
    try:
        req = StockLatestQuoteRequest(symbol_or_symbols=[symbol])
        data = stock_client.get_stock_latest_quote(req)
        quote = data.get(symbol)
        if not quote:
            return None
        bp = getattr(quote, "bid_price", None)
        ap = getattr(quote, "ask_price", None)
        if bp is None or ap is None or bp <= 0 or ap <= 0:
            return None
        return round((bp + ap) / 2.0, 2)
    except Exception as e:
        print(f"[STOCK] Error for {symbol}: {e}")
        return None

# =====================================================================================
# Close-order helper (multi-leg BUY to close condor)
# =====================================================================================

def submit_condor_close_order(
    trading: TradingClient,
    condor: Dict,
    limit_debit: float,
) -> Dict:
    """
    Submit a closing multi-leg order for an existing short iron condor.

    We originally:
      - SOLD short_put & short_call
      - BOUGHT long_put & long_call

    To close, we:
      - BUY short_put & short_call
      - SELL long_put & long_call

    `limit_debit` is the max overall debit per condor (per 1x), in *per-contract* dollars.
    """
    underlying = condor["underlying"]
    qty = int(condor["qty"])

    sp = condor["short_put_sym"]
    lp = condor["long_put_sym"]
    sc = condor["short_call_sym"]
    lc = condor["long_call_sym"]

    legs = [
        OptionLegRequest(symbol=sp, side=OrderSide.BUY, qty=qty),
        OptionLegRequest(symbol=lp, side=OrderSide.SELL, qty=qty),
        OptionLegRequest(symbol=sc, side=OrderSide.BUY, qty=qty),
        OptionLegRequest(symbol=lc, side=OrderSide.SELL, qty=qty),
    ]

    limit_price = round(float(limit_debit), 2)

    req = OrderRequest(
        symbol=underlying,   # required but ignored for multi-leg routing
        type=OrderType.LIMIT,
        time_in_force=TimeInForce.DAY,
        side=OrderSide.BUY,  # we are paying a net debit to close
        limit_price=limit_price,
        order_class=OrderClass.MULTI_LEG,
        legs=legs,
    )

    print(
        f"  → Submitting CLOSE MLEG for {underlying} {condor['expiry']} "
        f"@ max debit ${limit_price:.2f}"
    )
    order = trading.submit_order(req)
    print(f"    Close order id: {order.id} | status: {order.status}")
    return order.model_dump() if hasattr(order, "model_dump") else dict(order)

# =====================================================================================
# Babysitter main loop
# =====================================================================================

@app.function(secrets=[ALPACA_CREDS, TELEGRAM_CREDS], timeout=86400)
def run_babysitter():
    """
    Main babysitter loop.

    - Polls open orders every CHECK_INTERVAL_MIN minutes.
    - Detects multi-leg SHORT iron condors via order.legs.
    - Calculates P&L using OPRA mid-quotes.
    - Auto-closes positions when profit/stop thresholds are hit.
    """

    # Support both ALPACA_* and APCA_* env names
    api_key = os.getenv("ALPACA_API_KEY") or os.getenv("APCA_API_KEY_ID")
    api_secret = os.getenv("ALPACA_SECRET_KEY") or os.getenv("APCA_API_SECRET_KEY")

    if not api_key or not api_secret:
        raise RuntimeError(
            "Alpaca API keys missing: expected ALPACA_API_KEY/ALPACA_SECRET_KEY "
            "or APCA_API_KEY_ID/APCA_API_SECRET_KEY in 'alpaca-creds'."
        )

    # LIVE account; set paper=True if you want to test in paper.
    trading = TradingClient(api_key, api_secret, paper=False)
    opt_client = OptionHistoricalDataClient(api_key, api_secret)
    stock_client = StockHistoricalDataClient(api_key, api_secret)

    # state[order_id] = {...}
    state: Dict[str, Dict] = {}
    prev_open_orders: set[str] = set()

    print(f"BabySitter ACTIVE | Interval = {CHECK_INTERVAL_MIN} min")

    while True:
        try:
            now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            print(f"\n=== POLL @ {now} UTC ===")

            # ------------------------------------------------------------------
            # 1) Fetch open orders and group by parent id (MLEG)
            # ------------------------------------------------------------------
            req = GetOrdersRequest(status=OrderStatus.OPEN, limit=100)
            orders = trading.get_orders(req)

            order_map: Dict[str, List[dict]] = {}
            for o in orders:
                # We only care about orders with legs (multi-leg options)
                legs = getattr(o, "legs", None)
                if not legs:
                    continue

                # Convert legs to dict form for parse_condor()
                leg_dicts = []
                for leg in legs:
                    if hasattr(leg, "model_dump"):
                        leg_dicts.append(leg.model_dump())
                    else:
                        leg_dicts.append(
                            {
                                "symbol": getattr(leg, "symbol", None),
                                "side": getattr(leg, "side", None),
                                "filled_qty": getattr(leg, "filled_qty", None),
                                "filled_avg_price": getattr(leg, "filled_avg_price", None),
                                "order_id": getattr(leg, "order_id", o.id),
                            }
                        )

                order_map[o.id] = leg_dicts

            current_ids = set(order_map.keys())

            # ------------------------------------------------------------------
            # 2) Detect orders that disappeared from "open" => treat as "closed"
            # ------------------------------------------------------------------
            closed_ids = prev_open_orders - current_ids
            for oid in closed_ids:
                if oid in state:
                    c = state[oid]["condor"]
                    title = "CONDOR ORDER CLOSED"
                    body = (
                        f"{c['underlying']} {c['expiry']}\n"
                        f"Order id: {oid}\n"
                        f"Qty: {int(c['qty'])}\n"
                        f"Credit per condor: ${c['credit_per']:.2f}"
                    )
                    alert(title, body)
                    del state[oid]

            # ------------------------------------------------------------------
            # 3) For each current MLEG order, parse / track condor
            # ------------------------------------------------------------------
            for oid, legs in order_map.items():
                condor = parse_condor(legs)
                if not condor:
                    continue

                if oid not in state:
                    # New condor detected
                    credit_per = condor["credit_per"]
                    max_profit = condor["max_profit"]
                    max_loss = condor["max_loss"]

                    # Compute simple R/R and choose target
                    if max_loss and max_loss > 0:
                        rr = max_loss / max_profit if max_profit else 0.0
                    else:
                        rr = 0.0

                    # 70% profit target if R/R >= 1, else 50%
                    target_pct = 0.70 if rr >= 1.0 else 0.50
                    target_debit = round(credit_per * (1.0 - target_pct), 2)

                    # Stop-loss: e.g. lose up to 100% of collected premium
                    stop_pct = 1.0
                    stop_debit = round(credit_per * (1.0 + stop_pct), 2)

                    state[oid] = {
                        "condor": condor,
                        "rr": round(rr, 3),
                        "target_pct": target_pct,
                        "target_debit": target_debit,
                        "stop_debit": stop_debit,
                        "close_submitted": False,
                    }

                    title = "NEW IRON CONDOR DETECTED"
                    body = (
                        f"{condor['underlying']} {condor['expiry']}\n"
                        f"Qty: {int(condor['qty'])}\n"
                        f"Short: P {condor['short_put_strike']} / C {condor['short_call_strike']}\n"
                        f"Long : P {condor['long_put_strike']} / C {condor['long_call_strike']}\n"
                        f"Credit per condor: ${credit_per:.2f}\n"
                        f"MaxProfit≈ ${max_profit:.2f}, MaxLoss≈ ${max_loss if max_loss else 0:.2f}\n"
                        f"R/R≈ {rr:.2f} → Target {int(target_pct * 100)}% "
                        f"(target debit ${target_debit:.2f}, stop debit ${stop_debit:.2f})"
                    )
                    alert(title, body)

                # ------------------------------------------------------------------
                # 4) For tracked condor: compute current debit & P&L
                # ------------------------------------------------------------------
                s = state[oid]
                c = s["condor"]

                # Get OPRA mids
                p_short_mid = get_option_mid(opt_client, c["short_put_sym"])
                p_long_mid = get_option_mid(opt_client, c["long_put_sym"])
                c_short_mid = get_option_mid(opt_client, c["short_call_sym"])
                c_long_mid = get_option_mid(opt_client, c["long_call_sym"])

                if None in (p_short_mid, p_long_mid, c_short_mid, c_long_mid):
                    print(f"[CONDOR {oid}] Missing OPRA mid quote(s). Skipping.")
                    continue

                # Net debit per condor (per-contract) to close now
                debit_per = round(
                    (p_short_mid + c_short_mid) - (p_long_mid + c_long_mid), 2
                )

                credit_per = c["credit_per"]
                qty = c["qty"]

                # Profit per condor (per-contract), total P&L
                profit_per = round(credit_per - debit_per, 2)
                total_profit = round(profit_per * 100 * qty, 2)
                pct = profit_per / credit_per if credit_per != 0 else 0.0

                # Underlying mid (for breach context only)
                spot = get_stock_mid(stock_client, c["underlying"]) or 0.0

                print(
                    f"[{c['underlying']} {c['expiry']}] spot=${spot:.2f} | "
                    f"debit=${debit_per:.2f} | "
                    f"profit=${profit_per:.2f} ({pct:.1%}) "
                    f"total P&L=${total_profit:.2f}"
                )

                # ------------------------------------------------------------------
                # 5) Auto-close logic: profit target and stop-loss
                # ------------------------------------------------------------------
                target_debit = s["target_debit"]
                stop_debit = s["stop_debit"]

                if "close_submitted" not in s:
                    s["close_submitted"] = False

                # Profit target hit → close at current debit
                if debit_per <= target_debit and not s["close_submitted"]:
                    reason = "PROFIT TARGET HIT"
                    body = (
                        f"{c['underlying']} {c['expiry']}\n"
                        f"Debit now: ${debit_per:.2f} ≤ target ${target_debit:.2f}\n"
                        f"Per-condor profit: ${profit_per:.2f} ({pct:.1%})\n"
                        f"Total P&L: ${total_profit:.2f}"
                    )
                    alert(reason, body)

                    try:
                        close_order = submit_condor_close_order(
                            trading, c, limit_debit=debit_per
                        )
                        s["close_submitted"] = True
                        s["close_order_id"] = close_order.get("id")
                        alert(
                            "CLOSE ORDER SUBMITTED",
                            f"{c['underlying']} {c['expiry']}\n"
                            f"Reason: {reason}\n"
                            f"Close order id: {s['close_order_id']}",
                        )
                    except Exception as e:
                        alert(
                            "CLOSE ORDER FAILED",
                            f"{c['underlying']} {c['expiry']}\n"
                            f"Reason: {reason}\nError: {e}",
                        )

                # Stop-loss hit → pay up to a bit worse than current debit
                if debit_per >= stop_debit and not s["close_submitted"]:
                    reason = "STOP LOSS TRIGGERED"
                    body = (
                        f"{c['underlying']} {c['expiry']}\n"
                        f"Debit now: ${debit_per:.2f} ≥ stop ${stop_debit:.2f}\n"
                        f"Per-condor profit: ${profit_per:.2f} ({pct:.1%})\n"
                        f"Total P&L: ${total_profit:.2f}"
                    )
                    alert(reason, body)

                    try:
                        limit_for_stop = round(debit_per * 1.05, 2)
                        close_order = submit_condor_close_order(
                            trading, c, limit_debit=limit_for_stop
                        )
                        s["close_submitted"] = True
                        s["close_order_id"] = close_order.get("id")
                        alert(
                            "CLOSE ORDER SUBMITTED",
                            f"{c['underlying']} {c['expiry']}\n"
                            f"Reason: {reason}\n"
                            f"Close order id: {s['close_order_id']}",
                        )
                    except Exception as e:
                        alert(
                            "CLOSE ORDER FAILED",
                            f"{c['underlying']} {c['expiry']}\n"
                            f"Reason: {reason}\nError: {e}",
                        )

            prev_open_orders = current_ids

        except Exception as e:
            print(f"[ERROR] Babysitter loop error: {e}")

        print(f"Sleeping {CHECK_INTERVAL_MIN} minutes...\n")
        time.sleep(CHECK_INTERVAL_MIN * 60)


if __name__ == "__main__":
    # For local testing (NOT on Modal)
    run_babysitter.local()
