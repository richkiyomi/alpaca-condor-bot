# list_orders.py — list recent Alpaca orders (incl. multi-leg)

import os
from datetime import datetime
from dotenv import load_dotenv

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetOrdersRequest
from alpaca.trading.enums import QueryOrderStatus

load_dotenv()

API_KEY = os.getenv("APCA_API_KEY_ID")
API_SECRET = os.getenv("APCA_API_SECRET_KEY")

if not API_KEY or not API_SECRET:
    raise RuntimeError("APCA_API_KEY_ID and APCA_API_SECRET_KEY required in .env")


def main():
    # Live account (paper=False)
    client = TradingClient(API_KEY, API_SECRET, paper=False)

    # Get most recent orders (open + closed), including nested legs for MLEG
    req = GetOrdersRequest(
        status=QueryOrderStatus.ALL,  # OPEN / CLOSED / ALL
        nested=True,                  # include legs for multi-leg orders
        limit=50,                     # last 50 orders
    )

    orders = client.get_orders(filter=req)

    if not orders:
        print("No orders found.")
        return

    print(f"Found {len(orders)} orders:\n")

    for idx, o in enumerate(orders, start=1):
        oid = str(o.id)
        cid = o.client_order_id
        symbol = o.symbol  # may be None for mleg parent
        asset_class = getattr(o.asset_class, "value", str(o.asset_class)) if o.asset_class else "N/A"
        order_class = getattr(o.order_class, "value", str(o.order_class)) if o.order_class else "simple"
        side = getattr(o.side, "value", str(o.side)) if o.side else "N/A"
        status = getattr(o.status, "value", str(o.status)) if o.status else "N/A"
        tif = getattr(o.time_in_force, "value", str(o.time_in_force)) if o.time_in_force else "N/A"

        qty = float(o.qty or 0)
        filled_qty = float(o.filled_qty or 0)
        limit_price = float(o.limit_price) if o.limit_price is not None else None

        submitted_at = o.submitted_at
        filled_at = o.filled_at
        canceled_at = o.canceled_at

        print("=" * 90)
        print(f"Order #{idx}")
        print(f"  id            : {oid}")
        print(f"  client_order_id: {cid}")
        print(f"  symbol        : {symbol}")
        print(f"  asset_class   : {asset_class}")
        print(f"  order_class   : {order_class}")
        print(f"  side          : {side}")
        print(f"  type          : {getattr(o.type, 'value', str(o.type))}")
        print(f"  status        : {status}")
        print(f"  time_in_force : {tif}")
        print(f"  qty           : {qty}")
        print(f"  filled_qty    : {filled_qty}")
        print(f"  limit_price   : {limit_price}")
        print(f"  submitted_at  : {submitted_at}")
        print(f"  filled_at     : {filled_at}")
        print(f"  canceled_at   : {canceled_at}")

        # If this is a multi-leg order, print each leg
        if o.legs:
            print("  Legs:")
            for i, leg in enumerate(o.legs, start=1):
                leg_symbol = leg.symbol
                leg_side = getattr(leg.side, "value", str(leg.side))
                leg_qty = float(leg.qty or 0)
                leg_filled_qty = float(leg.filled_qty or 0)
                leg_limit_price = float(leg.limit_price) if leg.limit_price is not None else None
                leg_type = getattr(leg.type, "value", str(leg.type))
                leg_status = getattr(leg.status, "value", str(leg.status))

                print(f"    Leg {i}:")
                print(f"      symbol      : {leg_symbol}")
                print(f"      side        : {leg_side}")
                print(f"      type        : {leg_type}")
                print(f"      status      : {leg_status}")
                print(f"      qty         : {leg_qty}")
                print(f"      filled_qty  : {leg_filled_qty}")
                print(f"      limit_price : {leg_limit_price}")

        print("")  # blank line between orders

    print("=" * 90)
    print("Done.")


if __name__ == "__main__":
    main()
