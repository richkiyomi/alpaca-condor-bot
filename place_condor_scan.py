# main.py — Iron Condor Scanner | Alpaca v2 + OPRA snapshots | Variable DTE + Trading + DB + MLEG

import os
import time
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv

from models import (
    IronCondor,
    IronCondorLeg,
    Order,
    get_db_session,
)

# --- Alpaca-Py (Trading API for multi-leg options) ---
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import LimitOrderRequest, OptionLegRequest
from alpaca.trading.enums import OrderClass, OrderType, TimeInForce

load_dotenv()

# ================= CONFIG =================
MIN_CREDIT_RATIO = 0.25        # min net credit / wing width
WING_WIDTH_PCT = 0.25          # long-leg distance ≈ 25% of short put–call distance
MIN_WING = 5                   # $5 minimum wing
OTM_PCTS = [0.03, 0.04, 0.05]  # 3–5% OTM for short strikes
STRIKE_RANGE_PCT = 0.25        # only consider strikes within ±25% of spot
BATCH_SIZE = 100               # symbols per OPRA snapshot batch
# ==========================================

API_KEY = os.getenv("APCA_API_KEY_ID")
API_SECRET = os.getenv("APCA_API_SECRET_KEY")

if not API_KEY or not API_SECRET:
    raise RuntimeError("APCA_API_KEY_ID and APCA_API_SECRET_KEY required in .env")

TRADING_BASE = "https://api.alpaca.markets"   # LIVE
DATA_BASE = "https://data.alpaca.markets"

HEADERS = {
    "APCA-API-KEY-ID": API_KEY,
    "APCA-API-SECRET-KEY": API_SECRET,
    "Content-Type": "application/json",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

# Alpaca-Py trading client (LIVE)
TRADING_CLIENT = TradingClient(API_KEY, API_SECRET, paper=False)


# --------------- Helpers ---------------

def _get_with_retries(method, url, max_attempts=3, backoff=1, **kwargs):
    """Simple retry helper for GET/POST requests."""
    for attempt in range(1, max_attempts + 1):
        try:
            resp = SESSION.request(method, url, timeout=20, **kwargs)
            return resp
        except Exception:
            if attempt == max_attempts:
                raise
            time.sleep(backoff * attempt)
    raise RuntimeError("unreachable")


def _safe_float(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


# --------------- Expiration logic ---------------

def next_monthly_expiration(reference_date=None):
    """3rd Friday of next month (your original MONTHLY logic)."""
    today = (reference_date or datetime.utcnow()).date()
    year = today.year
    month = today.month + 1
    if month > 12:
        month = 1
        year += 1

    first = datetime(year, month, 1).date()
    first_friday_offset = (4 - first.weekday()) % 7  # Friday = 4
    third_friday = first + timedelta(days=first_friday_offset + 14)
    dte = (third_friday - today).days
    return third_friday.strftime("%Y-%m-%d"), dte


def target_expiration_by_dte(target_days):
    """
    Approximate a target DTE (e.g. 7, 14) by:
    - today + target_days
    - snap to the NEXT Friday on/after that target (weeklies are on Fridays)
    """
    today = datetime.utcnow().date()
    approx = today + timedelta(days=target_days)
    # next Friday on or after approx
    offset = (4 - approx.weekday()) % 7  # Friday = 4
    exp = approx + timedelta(days=offset)
    dte = (exp - today).days
    return exp.strftime("%Y-%m-%d"), dte


# --------------- Spot Price ---------------

def get_price(symbol):
    """
    Get underlying spot using trades → quotes → bars.
    Returns (price, actual_symbol).
    """
    sym = symbol.upper()
    if sym == "SPX":
        print("  SPX → using SPY proxy")
        sym = "SPY"

    # 1) latest trade
    try:
        url = f"{DATA_BASE}/v2/stocks/{sym}/trades/latest"
        r = _get_with_retries("GET", url)
        if r.status_code == 200:
            trade = r.json().get("trade", {})
            price = trade.get("p")
            if price and _safe_float(price) > 0:
                price = _safe_float(price)
                print(f"  • {sym} spot (trade): ${price:.2f}")
                return price, sym
    except Exception as e:
        print(f"  trade lookup failed: {e}")

    # 2) latest quote (ask or bid)
    try:
        url = f"{DATA_BASE}/v2/stocks/{sym}/quotes/latest"
        r = _get_with_retries("GET", url)
        if r.status_code == 200:
            quote = r.json().get("quote", {})
            ap = quote.get("ap")
            bp = quote.get("bp")
            if ap and _safe_float(ap) > 0:
                ap = _safe_float(ap)
                print(f"  • {sym} spot (ask): ${ap:.2f}")
                return ap, sym
            if bp and _safe_float(bp) > 0:
                bp = _safe_float(bp)
                print(f"  • {sym} spot (bid): ${bp:.2f}")
                return bp, sym
            if ap is not None and bp is not None:
                mid = (_safe_float(ap) + _safe_float(bp)) / 2.0
                if mid > 0:
                    print(f"  • {sym} spot (midpoint): ${mid:.2f}")
                    return mid, sym
    except Exception as e:
        print(f"  quote lookup failed: {e}")

    # 3) latest bar close
    try:
        url = f"{DATA_BASE}/v2/stocks/{sym}/bars"
        params = {"limit": 1}
        r = _get_with_retries("GET", url, params=params)
        if r.status_code == 200:
            bars = r.json().get("bars", [])
            if bars:
                close = bars[0].get("c")
                if close and _safe_float(close) > 0:
                    close = _safe_float(close)
                    print(f"  • {sym} spot (bar close): ${close:.2f}")
                    return close, sym
    except Exception as e:
        print(f"  bars lookup failed: {e}")

    print(f"  • {sym} spot: N/A (no valid price found)")
    return None, sym


# --------------- Options Chain + Quotes ---------------

def get_alpaca_chain(symbol, exp, spot):
    """
    1) Get contracts via /v2/options/contracts.
    2) Filter to ± STRIKE_RANGE_PCT of spot.
    3) Get bid/ask via /v1beta1/options/snapshots?feed=opra.
    4) Split into liquid calls/puts (bid > 0).
    """
    # --- contracts ---
    params = {"underlying_symbols": symbol, "expiration_date": exp, "limit": 1000}
    contracts_url = f"{TRADING_BASE}/v2/options/contracts"

    try:
        r = _get_with_retries("GET", contracts_url, params=params)
        print(f"  v2 Contracts: Status {r.status_code}")
        if r.status_code != 200:
            print(f"  Contracts body: {r.text[:300]}")
            return [], []
        data = r.json()
        contracts = data.get("option_contracts") or data.get("contracts") or []
        print(f"  • {len(contracts)} total contracts")
    except Exception as e:
        print(f"  Contracts error: {e}")
        return [], []

    if not contracts:
        return [], []

    # --- filter by strike range ---
    lower = spot * (1 - STRIKE_RANGE_PCT)
    upper = spot * (1 + STRIKE_RANGE_PCT)
    filtered = [
        c for c in contracts
        if lower <= _safe_float(c.get("strike_price")) <= upper
    ]
    print(f"  • {len(filtered)} in ±{int(STRIKE_RANGE_PCT * 100)}% range")

    if len(filtered) < 30:
        return [], []

    # --- snapshots for quotes (OPRA) ---
    symbols = [c.get("symbol") for c in filtered if c.get("symbol")]
    quotes = {}
    snapshots_url = f"{DATA_BASE}/v1beta1/options/snapshots"

    for i in range(0, len(symbols), BATCH_SIZE):
        batch = symbols[i:i + BATCH_SIZE]
        try:
            params = {
                "symbols": ",".join(batch),
                "feed": "opra",
            }
            r = _get_with_retries("GET", snapshots_url, params=params)
            if r.status_code == 200:
                payload = r.json()
                snaps = payload.get("snapshots", {}) or {}
                for sym, snap in snaps.items():
                    q = snap.get("latestQuote") or snap.get("latest_quote") or {}
                    bp = _safe_float(
                        q.get("bp")
                        or q.get("bid_price")
                        or q.get("bidPrice")
                        or 0
                    )
                    ap = _safe_float(
                        q.get("ap")
                        or q.get("ask_price")
                        or q.get("askPrice")
                        or 0
                    )
                    if bp > 0:
                        quotes[sym] = {"bid_price": bp, "ask_price": ap}
            else:
                print(
                    f"  Snapshots batch status {r.status_code}: "
                    f"{(r.text or '')[:200]}"
                )
        except Exception as e:
            print(f"  Snapshots batch error: {e}")
            continue

    print(f"  • {len(quotes)} quotes")

    # --- merge quotes ---
    for c in filtered:
        sym = c.get("symbol")
        q = quotes.get(sym, {})
        c["bid_price"] = _safe_float(q.get("bid_price", 0))
        c["ask_price"] = _safe_float(q.get("ask_price", 0))

    calls = sorted(
        [
            c for c in filtered
            if c.get("type") == "call" and c.get("bid_price", 0) > 0
        ],
        key=lambda x: _safe_float(x.get("strike_price")),
    )
    puts = sorted(
        [
            c for c in filtered
            if c.get("type") == "put" and c.get("bid_price", 0) > 0
        ],
        key=lambda x: _safe_float(x.get("strike_price")),
        reverse=True,
    )

    print(f"  • Liquid: {len(calls)} calls, {len(puts)} puts")
    return calls, puts


# --------------- Trading: multi-leg order via Alpaca-Py ---------------

def place_iron_condor_order(condor_data: dict, qty: int, dte: int):
    """
    Persist the selected iron condor to the DB and place ONE multi-leg limit order:

      - Create IronCondor row
      - Create 4 IronCondorLeg rows
      - Submit a single MLEG LimitOrderRequest via Alpaca-Py
      - Create 4 Order rows (one per leg, tied to the same Alpaca parent order id)

    IMPORTANT:
      * limit_price for MLEG credit order is NEGATIVE (credit to receive),
        so we use: limit_price = -condor_data["credit"]  (per condor).
    """
    session = get_db_session()
    try:
        now = datetime.utcnow()
        exp_str = condor_data["expiration"]
        exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()

        # 1) Create IronCondor row
        external_tag = f"CONDOR-{condor_data['symbol']}-{exp_str}-{int(now.timestamp())}"
        entry_net_credit_per_condor = float(condor_data["credit"]) * 100.0  # dollars per condor

        ic = IronCondor(
            external_tag=external_tag,
            underlying_symbol=condor_data["symbol"],
            expiration_date=exp_date,
            dte_at_entry=dte,
            status="PENDING_OPEN",
            entry_time=None,
            entry_net_credit=entry_net_credit_per_condor,
            exit_net_debit=None,
            realized_pnl=None,
            max_profit=float(condor_data["max_profit"]),
            max_loss=float(condor_data["max_loss"]),
            score=float(condor_data["score"]),
            wing_width=float(condor_data["wing"]),
            otm_pct=float(condor_data.get("otm_pct")) if condor_data.get("otm_pct") is not None else None,
            credit_ratio=float(condor_data["credit_ratio"]),
        )
        session.add(ic)
        session.flush()  # assign ic.id

        # 2) Create legs in DB
        def make_leg(role: str, contract: dict, side_open: str) -> IronCondorLeg:
            leg = IronCondorLeg(
                condor=ic,
                leg_role=role,
                option_symbol=contract["symbol"],
                option_type=contract["type"],
                strike_price=_safe_float(contract["strike_price"]),
                expiration_date=exp_date,
                side_open=side_open,
                side_close=None,
                quantity=int(qty),
                open_avg_price=None,
                close_avg_price=None,
                realized_pnl=None,
            )
            session.add(leg)
            return leg

        pl_leg = make_leg("PUT_LONG",  condor_data["put_long"],  "buy")
        ps_leg = make_leg("PUT_SHORT", condor_data["put_short"], "sell")
        cs_leg = make_leg("CALL_SHORT", condor_data["call_short"], "sell")
        cl_leg = make_leg("CALL_LONG",  condor_data["call_long"],  "buy")

        session.flush()  # assign leg ids

        print("\n=== PLACING IRON CONDOR MLEG ORDER (Alpaca-Py) ===")
        print(f"Condor DB id: {ic.id}")
        print(f"Underlying: {condor_data['symbol']}  Exp: {exp_str}")
        print(f"Spot: ${condor_data['spot']:.2f}  Credit (per condor): ${condor_data['credit']:.2f}  Wing: {condor_data['wing']}")

        # 3) Build OptionLegRequest list for MLEG order
        order_legs = [
            OptionLegRequest(
                symbol=ps_leg.option_symbol,
                side="sell",
                ratio_qty=1
            ),
            OptionLegRequest(
                symbol=pl_leg.option_symbol,
                side="buy",
                ratio_qty=1
            ),
            OptionLegRequest(
                symbol=cs_leg.option_symbol,
                side="sell",
                ratio_qty=1
            ),
            OptionLegRequest(
                symbol=cl_leg.option_symbol,
                side="buy",
                ratio_qty=1
            ),
        ]

        # 4) Compute net credit target for the whole condor
        # condor_data["credit"] is already per condor (e.g. 5.33 = $533)
        net_credit = float(condor_data["credit"])
        # For mleg, negative limit_price means CREDIT (receive), positive = debit
        mleg_limit_price = round(-net_credit, 2)

        print(f"Target net credit per condor: ${net_credit:.2f} → MLEG limit_price = {mleg_limit_price}")

        # 5) Create a LimitOrderRequest with order_class = MLEG
        order_req = LimitOrderRequest(
            qty=float(qty),                 # # of condors
            type=OrderType.LIMIT,
            time_in_force=TimeInForce.DAY,
            order_class=OrderClass.MLEG,
            legs=order_legs,
            limit_price=mleg_limit_price,
        )

        # 6) Submit the multi-leg order
        parent_order = TRADING_CLIENT.submit_order(order_data=order_req)
        # parent_order is alpaca.trading.models.Order
        parent_id = str(parent_order.id)
        parent_client_id = parent_order.client_order_id
        parent_status = str(parent_order.status.value if hasattr(parent_order.status, "value") else parent_order.status)
        parent_submitted_at = parent_order.submitted_at or datetime.utcnow()
        parent_filled_at = parent_order.filled_at
        parent_canceled_at = parent_order.canceled_at
        parent_filled_qty = float(parent_order.filled_qty or 0)
        parent_filled_avg_price = float(parent_order.filled_avg_price) if parent_order.filled_avg_price is not None else None

        print(f"  → Alpaca MLEG order id: {parent_id}")
        print(f"  → status: {parent_status}, qty: {parent_order.qty}, filled_qty: {parent_filled_qty}, filled_avg_price: {parent_filled_avg_price}")

        # 7) Create 4 Order rows in our DB (one per leg, sharing the parent order id)
        def log_leg_order(leg_obj: IronCondorLeg, side: str, ref_price: float):
            order = Order(
                alpaca_order_id=parent_id,
                client_order_id=parent_client_id,
                condor=ic,
                leg=leg_obj,
                is_opening=True,
                side=side,
                order_type="limit",
                time_in_force="day",
                limit_price=float(ref_price),
                status=parent_status,
                qty=int(qty),
                filled_qty=int(parent_filled_qty) if parent_filled_qty is not None else 0,
                avg_fill_price=parent_filled_avg_price,
                last_fill_price=None,
                submitted_at=parent_submitted_at,
                filled_at=parent_filled_at,
                canceled_at=parent_canceled_at,
            )
            session.add(order)

        # We store each leg with the quote price we used when constructing the condor
        ps_limit = condor_data["put_short"].get("bid_price", 0.0)
        pl_limit = condor_data["put_long"].get("ask_price", 0.0)
        cs_limit = condor_data["call_short"].get("bid_price", 0.0)
        cl_limit = condor_data["call_long"].get("ask_price", 0.0)

        log_leg_order(ps_leg, "sell", ps_limit)
        log_leg_order(pl_leg, "buy",  pl_limit)
        log_leg_order(cs_leg, "sell", cs_limit)
        log_leg_order(cl_leg, "buy",  cl_limit)

        session.commit()
        print("=== DONE SENDING MLEG ORDER & LOGGING TO DB ===\n")
        print(f"Saved condor {ic.id} with external_tag={ic.external_tag}")
    except Exception as e:
        session.rollback()
        print(f"!!! ERROR during condor placement (MLEG): {e}")
        raise
    finally:
        session.close()


# --------------- Scanner ---------------

class IronCondorScanner:
    def __init__(self):
        self.results = []

    def find_best_condor(self, symbol, spot, exp):
        calls, puts = get_alpaca_chain(symbol, exp, spot)
        if len(calls) < 10 or len(puts) < 10:
            print("  Insufficient liquid options")
            return

        best_score = -999
        best = None

        for otm in OTM_PCTS:
            put_short_target = spot * (1 - otm)
            call_short_target = spot * (1 + otm)

            put_short = min(
                puts,
                key=lambda x: abs(
                    _safe_float(x.get("strike_price")) - put_short_target
                ),
            )
            call_short = min(
                calls,
                key=lambda x: abs(
                    _safe_float(x.get("strike_price")) - call_short_target
                ),
            )

            if _safe_float(call_short.get("strike_price")) <= _safe_float(
                put_short.get("strike_price")
            ):
                # strikes cross – invalid condor
                continue

            profit_range = (
                _safe_float(call_short.get("strike_price"))
                - _safe_float(put_short.get("strike_price"))
            )
            wing = max(MIN_WING, int(profit_range * WING_WIDTH_PCT))
            put_long_strike = _safe_float(put_short.get("strike_price")) - wing
            call_long_strike = _safe_float(call_short.get("strike_price")) + wing

            # find long legs near the target strikes
            put_long = next(
                (
                    p
                    for p in puts
                    if abs(_safe_float(p.get("strike_price")) - put_long_strike)
                    < 0.01
                ),
                None,
            )
            if not put_long:
                put_long = min(
                    (
                        p
                        for p in puts
                        if _safe_float(p.get("strike_price")) <= put_long_strike
                    ),
                    key=lambda p: abs(
                        _safe_float(p.get("strike_price")) - put_long_strike
                    ),
                    default=None,
                )

            call_long = next(
                (
                    c
                    for c in calls
                    if abs(_safe_float(c.get("strike_price")) - call_long_strike)
                    < 0.01
                ),
                None,
            )
            if not call_long:
                call_long = min(
                    (
                        c
                        for c in calls
                        if _safe_float(c.get("strike_price")) >= call_long_strike
                    ),
                    key=lambda c: abs(
                        _safe_float(c.get("strike_price")) - call_long_strike
                    ),
                    default=None,
                )

            if not put_long or not call_long:
                continue

            put_credit = _safe_float(put_short.get("bid_price")) - _safe_float(
                put_long.get("ask_price")
            )
            call_credit = _safe_float(call_short.get("bid_price")) - _safe_float(
                call_long.get("ask_price")
            )
            total_credit = put_credit + call_credit

            # sanity: credit must be > 0 and < wing width
            if total_credit <= 0 or total_credit >= wing:
                continue

            max_loss = (wing - total_credit) * 100
            max_profit = total_credit * 100
            credit_ratio = (total_credit / wing) if wing != 0 else 0
            rr_ratio = (max_loss / max_profit) if max_profit != 0 else float("inf")

            # basic risk filters
            if credit_ratio < MIN_CREDIT_RATIO or max_loss > 5000:
                continue

            score = (credit_ratio * 100) + (total_credit * 10) - (rr_ratio * 5)

            if score > best_score:
                best_score = score
                best = {
                    "symbol": symbol,
                    "spot": spot,
                    "expiration": exp,
                    "put_long": put_long,
                    "put_short": put_short,
                    "call_short": call_short,
                    "call_long": call_long,
                    "wing": wing,
                    "credit": total_credit,
                    "max_loss": max_loss,
                    "max_profit": max_profit,
                    "credit_ratio": credit_ratio,
                    "rr_ratio": rr_ratio,
                    "profit_range": profit_range,
                    "score": score,
                    "otm_pct": otm,
                }

        if best:
            self.results.append(best)
            self._print_legs(best)

    def _print_legs(self, c):
        pl, ps, cs, cl = (
            c["put_long"],
            c["put_short"],
            c["call_short"],
            c["call_long"],
        )
        print(f"  BEST Iron Condor: Credit ${c['credit']:.2f}")
        print(
            f"    PUT:  BUY {pl.get('symbol')} @ ${_safe_float(pl.get('strike_price')):.0f} | "
            f"SELL {ps.get('symbol')} @ ${_safe_float(ps.get('strike_price')):.0f}"
        )
        print(
            f"    CALL: SELL {cs.get('symbol')} @ ${_safe_float(cs.get('strike_price')):.0f} | "
            f"BUY  {cl.get('symbol')} @ ${_safe_float(cl.get('strike_price')):.0f}"
        )
        rr_text = "n/a"
        try:
            if c["rr_ratio"] not in (0, float("inf")):
                rr_text = f"1:{1 / c['rr_ratio']:.1f}"
        except Exception:
            rr_text = "n/a"
        print(
            f"    Max P/L: +${c['max_profit']:.0f} / –${c['max_loss']:.0f} | R/R: {rr_text}"
        )

    def display_table(self, dte):
        if not self.results:
            print(f"\nNo valid condors found (DTE={dte})")
            return
        self.results.sort(key=lambda x: x["score"], reverse=True)
        print("\n" + "=" * 140)
        print(
            f"{'Rank':<4} {'Sym':<6} {'DTE':<4} {'Exp':<10} {'Credit':<7} "
            f"{'MaxP':<6} {'MaxL':<6} {'Cred%':<6} {'R/R':<5} {'Range':<6} {'Score':<6}"
        )
        print("-" * 140)
        for i, r in enumerate(self.results, 1):
            rr_display = (
                f"{r['rr_ratio']:<4.1f}"
                if r["rr_ratio"] not in (0, float("inf"))
                else "n/a"
            )
            print(
                f"{i:<4} {r['symbol']:<6} {dte:<4} {r['expiration']:<10} "
                f"${r['credit']:<6.2f} ${r['max_profit']:<5.0f} ${r['max_loss']:<5.0f} "
                f"{r['credit_ratio']:<5.1%} {rr_display:<5} {r['profit_range']:<5.0f} {r['score']:<6.1f}"
            )
        print("=" * 140)


# --------------- main ---------------

def main():
    # --- DTE selection ---
    print("Choose DTE (days until expiration).")
    print("  e.g. 7 = about 1 week, 14 = 2 weeks, 30 = ~1 month.")
    dte_input = input("Enter desired DTE in days (empty = next monthly): ").strip()

    if dte_input == "":
        exp, dte = next_monthly_expiration()
        print(f"\nTarget: {exp} (DTE {dte}) — NEXT MONTHLY (3rd Friday)")
    else:
        try:
            target_days = int(dte_input)
            if target_days <= 0:
                raise ValueError
            exp, dte = target_expiration_by_dte(target_days)
            print(f"\nTarget: {exp} (≈{target_days} days, actual DTE {dte}) — WEEKLY-style Friday")
        except ValueError:
            exp, dte = next_monthly_expiration()
            print(
                f"\nInvalid DTE input. "
                f"Falling back to next monthly: {exp} (DTE {dte})"
            )

    # --- symbols input ---
    symbols = []
    print("\nEnter symbols (one per line). Empty → scan.")
    while True:
        try:
            s = input("Symbol: ").strip().upper()
        except (KeyboardInterrupt, EOFError):
            print("")
            break
        if not s:
            break
        symbols.append(s)

    if not symbols:
        print("No symbols provided. Exiting.")
        return

    scanner = IronCondorScanner()
    for sym in symbols:
        print(f"\n--- Analyzing {sym} ---")
        spot, actual_sym = get_price(sym)
        if spot is None or spot <= 0:
            print("  Skipping symbol — no valid spot price.")
            continue
        try:
            scanner.find_best_condor(actual_sym, spot, exp)
        except Exception as e:
            print(f"  Scanner error for {actual_sym}: {e}")

    scanner.display_table(dte)

    # --- trading: choose a condor to trade ---
    if not scanner.results:
        return

    choice = input(
        "\nEnter rank number of condor to trade (or empty to skip placing orders): "
    ).strip()
    if not choice:
        print("Skipping order placement.")
        return

    try:
        rank = int(choice)
        if rank < 1 or rank > len(scanner.results):
            print("Invalid rank. Skipping order placement.")
            return
    except ValueError:
        print("Invalid input. Skipping order placement.")
        return

    qty_input = input("Enter number of condors (contracts per leg) (e.g. 1): ").strip()
    try:
        qty = int(qty_input)
        if qty <= 0:
            raise ValueError
    except ValueError:
        print("Invalid quantity. Skipping order placement.")
        return

    condor = scanner.results[rank - 1]
    print(
        f"\nYou selected Rank {rank}: {condor['symbol']} "
        f"Exp {condor['expiration']} Credit ${condor['credit']:.2f}"
    )
    confirm = input("Confirm placing this iron condor as a MLEG order? (yes/no): ").strip().lower()
    if confirm not in ("y", "yes"):
        print("Order not placed.")
        return

    place_iron_condor_order(condor, qty, dte)


if __name__ == "__main__":
    main()
