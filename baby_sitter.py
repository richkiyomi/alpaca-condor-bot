# baby_sitter.py — Alpaca Iron Condor Baby-sitter on Modal (DB + Telegram)

import os
import sys
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import modal
import requests

# ------------------------------------------------------------
# Modal image / app
# ------------------------------------------------------------

# NOTE: We add the *whole project directory* into the image at /root/app
# and then put /root/app on PYTHONPATH so `import models` works inside Modal.
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("libpq-dev")
    .pip_install(
        "alpaca-py",
        "sqlalchemy",
        "psycopg2-binary",
        "python-dotenv",
        "requests",
    )
    .add_local_dir(".", remote_path="/root/app")  # include main.py, models.py, etc.
)

app = modal.App("alpaca-condor-babysitter", image=image)

# Secrets:
#   - "alpaca-creds": APCA_API_KEY_ID, APCA_API_SECRET_KEY
#   - "db-creds": DATABASE_HOST, DATABASE_NAME, DATABASE_PORT, DATABASE_USER, DATABASE_PASSWORD
#   - "telegram-creds": TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
ALPACA_SECRET = modal.Secret.from_name("alpaca-creds")
DB_SECRET = modal.Secret.from_name("postgres-secret")
TELEGRAM_SECRET = modal.Secret.from_name("telegram-creds")

# Inside Modal, we need /root/app on sys.path to import your local modules.
if "/root/app" not in sys.path:
    sys.path.insert(0, "/root/app")

from models import (  # type: ignore  # noqa: E402
    IronCondor,
    IronCondorLeg,
    Order,
    get_db_session,
)

from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderStatus
from alpaca.data.historical import OptionHistoricalDataClient
from alpaca.data.requests import OptionLatestQuoteRequest


# ------------------------------------------------------------
# Config
# ------------------------------------------------------------

CHECK_INTERVAL_MIN = int(os.getenv("CONDOR_CHECK_MINUTES", "30"))

# Profit / stop logic (per condor, i.e., per 1-lot)
# If R/R >= 1  → 70% of max profit target
# If R/R <  1  → 50% of max profit target
PROFIT_TARGET_HIGH_RR = 0.70
PROFIT_TARGET_LOW_RR = 0.50

# Stop loss as a % of max_loss (per condor)
STOP_LOSS_PCT = 0.70  # e.g. 70% of max_loss


# ------------------------------------------------------------
# Telegram helpers
# ------------------------------------------------------------

def send_telegram(msg: str):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("[TELEGRAM] Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        ok = resp.json().get("ok")
        if not ok:
            print(f"[TELEGRAM] Error: {resp.text}")
    except Exception as e:
        print(f"[TELEGRAM] Exception: {e}")


def format_money(v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    return f"${v:.2f}"


# ------------------------------------------------------------
# Alpaca helpers
# ------------------------------------------------------------

def make_alpaca_clients() -> Tuple[TradingClient, OptionHistoricalDataClient]:
    api_key = os.getenv("APCA_API_KEY_ID")
    api_secret = os.getenv("APCA_API_SECRET_KEY")
    if not api_key or not api_secret:
        raise RuntimeError("APCA_API_KEY_ID / APCA_API_SECRET_KEY missing in environment (alpaca-creds secret).")

    trading = TradingClient(api_key, api_secret, paper=False)
    opt_client = OptionHistoricalDataClient(api_key, api_secret)
    return trading, opt_client


def get_option_mid(opt_client: OptionHistoricalDataClient, symbol: str) -> Optional[float]:
    """
    Get OPRA mid price for an option symbol. Returns None if no valid quote.
    """
    try:
        req = OptionLatestQuoteRequest(symbol_or_symbols=[symbol], feed="opra")
        resp = opt_client.get_option_latest_quotes(req)
        q = resp.get(symbol)
        if not q:
            return None
        bp = float(q.bid_price or 0)
        ap = float(q.ask_price or 0)
        if bp <= 0 or ap <= 0:
            return None
        return (bp + ap) / 2.0
    except Exception as e:
        print(f"[OPRA] Error for {symbol}: {e}")
        return None


# ------------------------------------------------------------
# Core babysitter logic
# ------------------------------------------------------------

def _compute_rr(condor: IronCondor) -> float:
    try:
        max_p = float(condor.max_profit or 0)
        max_l = float(condor.max_loss or 0)
        if max_l <= 0:
            return 0.0
        return max_p / max_l
    except Exception:
        return 0.0


def _profit_and_stop_targets(condor: IronCondor) -> Tuple[float, float, float]:
    """
    Returns (rr, profit_target, stop_loss) per condor (1-lot).
    - profit_target, stop_loss are in *dollar P&L* units per condor.
    """
    max_p = float(condor.max_profit or 0)
    max_l = float(condor.max_loss or 0)
    rr = _compute_rr(condor)

    if rr >= 1.0:
        profit_target = max_p * PROFIT_TARGET_HIGH_RR
    else:
        profit_target = max_p * PROFIT_TARGET_LOW_RR

    stop_loss = max_l * STOP_LOSS_PCT
    return rr, profit_target, stop_loss


def _update_pending_open_to_open(session, trading: TradingClient):
    """
    Look at all IronCondor rows with status PENDING_OPEN.
    If their opening order is now filled in Alpaca, set status=OPEN,
    set entry_time/fill info, and send Telegram.
    """
    pending = (
        session.query(IronCondor)
        .filter(IronCondor.status == "PENDING_OPEN")
        .all()
    )
    if not pending:
        return

    now = datetime.now(timezone.utc)

    for condor in pending:
        orders = (
            session.query(Order)
            .filter(
                Order.condor_id == condor.id,
                Order.is_opening.is_(True),
                Order.alpaca_order_id.isnot(None),
            )
            .all()
        )
        if not orders:
            continue

        # For mleg, you probably have only 1 opening order row per condor.
        opened = False
        for db_o in orders:
            try:
                alpaca_o = trading.get_order_by_id(db_o.alpaca_order_id)
            except Exception as e:
                print(f"[PENDING_OPEN] get_order_by_id error for {db_o.alpaca_order_id}: {e}")
                continue

            status = alpaca_o.status.value if hasattr(alpaca_o, "status") else str(alpaca_o.status)
            db_o.status = status

            filled_qty = getattr(alpaca_o, "filled_qty", 0) or 0
            db_o.filled_qty = int(filled_qty)

            avg_price = getattr(alpaca_o, "filled_avg_price", None)
            db_o.avg_fill_price = float(avg_price) if avg_price is not None else None

            filled_at = getattr(alpaca_o, "filled_at", None)
            if filled_at:
                # alpaca-py returns a datetime
                db_o.filled_at = filled_at

            if status in ("filled", "partially_filled"):
                opened = True

        if opened:
            condor.status = "OPEN"
            # If we got a fill time from Alpaca, use that; otherwise now.
            fill_times = [o.filled_at for o in orders if o.filled_at is not None]
            condor.entry_time = fill_times[0] if fill_times else now

            rr, profit_target, stop_loss = _profit_and_stop_targets(condor)

            msg = (
                f"🟢 <b>CONDOR OPENED</b>\n"
                f"ID {condor.id}  {condor.underlying_symbol}  "
                f"Exp {condor.expiration_date}\n"
                f"Credit: {format_money(float(condor.entry_net_credit or 0))}\n"
                f"MaxP: {format_money(float(condor.max_profit or 0))}  "
                f"MaxL: {format_money(float(condor.max_loss or 0))}\n"
                f"R/R: {rr:.2f}\n"
                f"Targets: +{format_money(profit_target)}  /  -{format_money(stop_loss)}"
            )
            print(msg)
            send_telegram(msg)

    session.commit()


def _compute_unrealized_for_open_condors(session, opt_client: OptionHistoricalDataClient):
    """
    For all OPEN condors in DB, compute current debit and unrealized P&L
    based on OPRA mid prices, and alert when profit target or stop-loss
    is reached. This does NOT auto-close positions; it just alerts.
    """
    open_condors: List[IronCondor] = (
        session.query(IronCondor)
        .filter(IronCondor.status == "OPEN")
        .all()
    )
    if not open_condors:
        print("[OPEN] No OPEN condors in DB.")
        return

    now = datetime.now(timezone.utc)
    print(f"\n=== Babysitter cycle @ {now.isoformat()} ===")

    for condor in open_condors:
        legs: List[IronCondorLeg] = (
            session.query(IronCondorLeg)
            .filter(IronCondorLeg.condor_id == condor.id)
            .all()
        )
        if len(legs) < 4:
            print(f"[CONDOR {condor.id}] Warning: only {len(legs)} legs found.")
            continue

        # Identify legs by role
        role_map = {leg.leg_role: leg for leg in legs}
        try:
            pl = role_map["PUT_LONG"]
            ps = role_map["PUT_SHORT"]
            cs = role_map["CALL_SHORT"]
            cl = role_map["CALL_LONG"]
        except KeyError:
            print(f"[CONDOR {condor.id}] Missing expected leg roles.")
            continue

        # Get mid prices
        pl_mid = get_option_mid(opt_client, pl.option_symbol)
        ps_mid = get_option_mid(opt_client, ps.option_symbol)
        cs_mid = get_option_mid(opt_client, cs.option_symbol)
        cl_mid = get_option_mid(opt_client, cl.option_symbol)

        if None in (pl_mid, ps_mid, cs_mid, cl_mid):
            print(f"[CONDOR {condor.id}] Missing OPRA mid quote(s). Skipping.")
            continue

        # One 4-leg condor (1-lot each) has debit:
        # (short put - long put) + (short call - long call), then x100 dollars.
        debit_per_condor = ((ps_mid - pl_mid) + (cs_mid - cl_mid)) * 100.0

        entry_credit = float(condor.entry_net_credit or 0)
        unrealized = entry_credit - debit_per_condor  # per condor in $
        rr, profit_target, stop_loss = _profit_and_stop_targets(condor)

        print(
            f"[CONDOR {condor.id}] {condor.underlying_symbol} "
            f"Exp {condor.expiration_date} | "
            f"EntryCred={format_money(entry_credit)} "
            f"DebitNow={format_money(debit_per_condor)} "
            f"Unrlz={format_money(unrealized)} "
            f"R/R={rr:.2f}"
        )

        # Profit target hit?
        if unrealized >= profit_target:
            msg = (
                f"✅ <b>PROFIT TARGET HIT</b>\n"
                f"ID {condor.id}  {condor.underlying_symbol}  Exp {condor.expiration_date}\n"
                f"Current debit: {format_money(debit_per_condor)}\n"
                f"Unrealized P&L: {format_money(unrealized)} (>= {format_money(profit_target)})"
            )
            print(msg)
            send_telegram(msg)

        # Stop loss hit?
        if unrealized <= -stop_loss:
            msg = (
                f"⚠️ <b>STOP LOSS HIT</b>\n"
                f"ID {condor.id}  {condor.underlying_symbol}  Exp {condor.expiration_date}\n"
                f"Current debit: {format_money(debit_per_condor)}\n"
                f"Unrealized P&L: {format_money(unrealized)} (<= -{format_money(stop_loss)})"
            )
            print(msg)
            send_telegram(msg)

    # We don't change `condor.status` here, because positions are still open.
    # Realized P&L gets written when you (or later automation) close the condor
    # and update IronCondor.exit_net_debit / realized_pnl.


# ------------------------------------------------------------
# Modal function: babysitter loop
# ------------------------------------------------------------

@app.function(
    image=image,
    secrets=[ALPACA_SECRET, DB_SECRET, TELEGRAM_SECRET],
    timeout=60 * 60 * 23,  # up to ~1 day per run
)
def run_babysitter():
    """
    Long-running babysitter loop:
      - every CHECK_INTERVAL_MIN minutes:
        1) flips PENDING_OPEN condors to OPEN when orders fill (and alerts)
        2) scans OPEN condors, computes unrealized P&L from OPRA mid prices,
           and alerts on profit target / stop loss.

    This version does NOT place closing orders yet; it only watches and alerts.
    """

    print(
        f"[BABYSITTER] Starting babysitter loop @ {datetime.now(timezone.utc).isoformat()} "
        f"(interval {CHECK_INTERVAL_MIN} min)"
    )

    trading, opt_client = make_alpaca_clients()

    while True:
        try:
            session = get_db_session()
            try:
                _update_pending_open_to_open(session, trading)
                _compute_unrealized_for_open_condors(session, opt_client)
            finally:
                session.close()
        except Exception as e:
            print(f"[BABYSITTER] Error in loop: {e}")

        time.sleep(CHECK_INTERVAL_MIN * 60)


# ------------------------------------------------------------
# Local entrypoint (for testing outside Modal)
# ------------------------------------------------------------

if __name__ == "__main__":
    # When run locally: load .env, run a single babysitter cycle once.
    from dotenv import load_dotenv

    load_dotenv()

    trading, opt_client = make_alpaca_clients()
    session = get_db_session()
    try:
        _update_pending_open_to_open(session, trading)
        _compute_unrealized_for_open_condors(session, opt_client)
    finally:
        session.close()


