# pnl_report.py — Realized P&L report over closed iron condors
#
# Usage:
#   python pnl_report.py
#
# Requirements:
#   - models.py with:
#       - get_db_session()
#       - IronCondor ORM model
#
# This script:
#   - Finds all condors that are considered "closed"
#   - Computes realized P&L and basic stats
#   - Prints a summary and a per-trade table

from datetime import datetime
from typing import List, Optional

from models import get_db_session, IronCondor


def safe_float(v, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except Exception:
        return default


def format_dt(dt: Optional[datetime]) -> str:
    if not dt:
        return "-"
    # Show date only; you can change to full timestamp if you like
    return dt.strftime("%Y-%m-%d")


def fetch_closed_condors():
    """
    Fetch condors considered 'closed' for P&L reporting.
    - Primary filter: status = 'CLOSED'
    - Fallback: any with realized_pnl not null
    """
    session = get_db_session()
    try:
        # First, try explicit CLOSED status
        condors = (
            session.query(IronCondor)
            .filter(IronCondor.status == "CLOSED")
            .order_by(IronCondor.id)
            .all()
        )

        # If you haven’t wired CLOSED status yet but realized_pnl is set, include those too
        extra = (
            session.query(IronCondor)
            .filter(
                IronCondor.status != "CLOSED",
                IronCondor.realized_pnl.isnot(None),
            )
            .order_by(IronCondor.id)
            .all()
        )

        # Merge and deduplicate by id
        by_id = {c.id: c for c in condors}
        for c in extra:
            by_id.setdefault(c.id, c)

        return list(by_id.values())
    finally:
        session.close()


def build_trade_rows(condors: List[IronCondor]):
    """
    Convert IronCondor rows into a list of dicts with computed P&L metrics.
    Each row dict contains:
        id, sym, exp, entry_date, exit_date,
        dte_at_entry, entry_credit, exit_debit, pnl,
        max_profit, max_loss, rr
    """
    rows = []
    for c in condors:
        entry_credit = safe_float(c.entry_net_credit, 0.0)
        exit_debit = safe_float(c.exit_net_debit, 0.0)

        # Prefer realized_pnl if explicitly set; otherwise derive
        realized = c.realized_pnl
        if realized is not None:
            pnl = safe_float(realized, 0.0)
        else:
            pnl = entry_credit - exit_debit

        max_profit = safe_float(c.max_profit, 0.0)
        max_loss = safe_float(c.max_loss, 0.0)
        rr = (max_profit / max_loss) if max_loss > 0 else 0.0

        # Entry/exit timestamps — we may not have explicit exit_time;
        # use updated_at as a proxy for now.
        entry_date = getattr(c, "entry_time", None) or getattr(c, "created_at", None)
        exit_date = getattr(c, "exit_time", None) or getattr(c, "updated_at", None)

        rows.append({
            "id": c.id,
            "sym": c.underlying_symbol,
            "exp": c.expiration_date,
            "entry_date": entry_date,
            "exit_date": exit_date,
            "dte_at_entry": c.dte_at_entry,
            "entry_credit": entry_credit,
            "exit_debit": exit_debit,
            "pnl": pnl,
            "max_profit": max_profit,
            "max_loss": max_loss,
            "rr": rr,
        })

    return rows


def summarize(rows: List[dict]):
    """
    Compute summary stats from the per-trade rows.
    """
    if not rows:
        return {}

    total_pnl = sum(r["pnl"] for r in rows)
    n = len(rows)

    winners = [r for r in rows if r["pnl"] > 0.0001]
    losers = [r for r in rows if r["pnl"] < -0.0001]
    flats = [r for r in rows if -0.0001 <= r["pnl"] <= 0.0001]

    n_w = len(winners)
    n_l = len(losers)
    n_f = len(flats)

    avg_pnl = total_pnl / n

    avg_win = sum(r["pnl"] for r in winners) / n_w if n_w > 0 else 0.0
    avg_loss = sum(r["pnl"] for r in losers) / n_l if n_l > 0 else 0.0

    win_rate = (n_w / n) * 100.0

    best = max(rows, key=lambda r: r["pnl"])
    worst = min(rows, key=lambda r: r["pnl"])

    return {
        "n": n,
        "total_pnl": total_pnl,
        "avg_pnl": avg_pnl,
        "winners": n_w,
        "losers": n_l,
        "flats": n_f,
        "win_rate": win_rate,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "best": best,
        "worst": worst,
    }


def print_report(rows: List[dict]):
    """
    Pretty-print the summary and per-trade table.
    """
    if not rows:
        print("\nNo CLOSED condors with realized P&L found.\n")
        return

    summary = summarize(rows)

    print("\n=== Iron Condor Realized P&L Report ===\n")

    # --- Summary ---
    print("Summary:")
    print(f"  Trades       : {summary['n']}")
    print(f"  Total P&L    : {summary['total_pnl']:.2f}")
    print(f"  Avg P&L      : {summary['avg_pnl']:.2f}")
    print(f"  Winners      : {summary['winners']}")
    print(f"  Losers       : {summary['losers']}")
    print(f"  Flats        : {summary['flats']}")
    print(f"  Win rate     : {summary['win_rate']:.1f}%")
    print(f"  Avg win      : {summary['avg_win']:.2f}")
    print(f"  Avg loss     : {summary['avg_loss']:.2f}")
    print(
        f"  Best trade   : ID {summary['best']['id']} "
        f"{summary['best']['sym']} P&L {summary['best']['pnl']:.2f}"
    )
    print(
        f"  Worst trade  : ID {summary['worst']['id']} "
        f"{summary['worst']['sym']} P&L {summary['worst']['pnl']:.2f}"
    )

    # --- Per-trade table ---
    print("\nTrades:")
    print(
        f"{'ID':<4} {'Sym':<6} {'DTE':<4} {'Exp':<10} "
        f"{'Entry':<10} {'Exit':<10} "
        f"{'Credit':>8} {'Debit':>8} {'P&L':>9} "
        f"{'MaxP':>8} {'MaxL':>8} {'R/R':>6}"
    )
    print("-" * 110)

    for r in rows:
        print(
            f"{r['id']:<4} "
            f"{(r['sym'] or ''):<6} "
            f"{(r['dte_at_entry'] or 0):<4} "
            f"{format_dt(r['exp']):<10} "
            f"{format_dt(r['entry_date']):<10} "
            f"{format_dt(r['exit_date']):<10} "
            f"{r['entry_credit']:>8.2f} "
            f"{r['exit_debit']:>8.2f} "
            f"{r['pnl']:>9.2f} "
            f"{r['max_profit']:>8.2f} "
            f"{r['max_loss']:>8.2f} "
            f"{r['rr']:>6.2f}"
        )

    print("\nDone.\n")


def main():
    condors = fetch_closed_condors()
    rows = build_trade_rows(condors)
    print_report(rows)


if __name__ == "__main__":
    main()
