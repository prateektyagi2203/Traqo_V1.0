"""
Weekly report notification (Fri 18:30 IST via systemd timer).

Summarises the last 7 days of production trades (exec_mode set) from the trading DB,
read-only, and sends it as a `weekly_report` notification.

    python traqo_weekly.py            # send
    python traqo_weekly.py --dry-run  # print only
"""

import argparse
import os
import sqlite3
from datetime import date, timedelta
from typing import Optional

import traqo_notify

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "paper_trades", "paper_trades.db")


def build_report(db_path: str = DB_PATH, today: Optional[date] = None) -> dict:
    today = today or date.today()
    start = (today - timedelta(days=6)).isoformat()
    end = today.isoformat()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT ticker, actual_return_pct, COALESCE(position_value, 0), entry_scan_time "
            "FROM trades WHERE exec_mode IS NOT NULL AND status NOT IN ('OPEN','CANCELLED') "
            "AND exit_date BETWEEN ? AND ?", (start, end)).fetchall()
        entered = conn.execute(
            "SELECT COUNT(*) FROM trades WHERE exec_mode IS NOT NULL AND entry_date BETWEEN ? AND ?",
            (start, end)).fetchone()[0]
        open_n = conn.execute(
            "SELECT COUNT(*) FROM trades WHERE status='OPEN' AND exec_mode IS NOT NULL").fetchone()[0]
        try:
            bad_slots = conn.execute(
                "SELECT COUNT(*) FROM slot_runs WHERE run_date BETWEEN ? AND ? AND status!='ok'",
                (start, end)).fetchone()[0]
        except sqlite3.OperationalError:
            bad_slots = 0
    finally:
        conn.close()

    pnl_each = [((r[1] or 0) / 100 * r[2], r) for r in rows]
    gross_win = sum(p for p, _ in pnl_each if p > 0)
    gross_loss = -sum(p for p, _ in pnl_each if p < 0)
    wins = sum(1 for p, _ in pnl_each if p > 0)
    best = max(pnl_each, key=lambda x: x[0], default=None)
    worst = min(pnl_each, key=lambda x: x[0], default=None)
    return {
        "start": start, "end": end, "entered": entered, "closed": len(rows), "wins": wins,
        "pnl": gross_win - gross_loss,
        "pf": (gross_win / gross_loss) if gross_loss else None,
        "open": open_n, "bad_slots": bad_slots,
        "best": (best[1][0], best[0]) if best else None,
        "worst": (worst[1][0], worst[0]) if worst else None,
    }


def format_report(r: dict) -> tuple:
    title = f"📈 Traqo week {r['start']} → {r['end']}: ₹{r['pnl']:+,.0f}"
    win_rate = f"{r['wins'] / r['closed']:.0%}" if r["closed"] else "n/a"
    pf = f"{r['pf']:.2f}" if r["pf"] is not None else "n/a"
    parts = [f"{r['entered']} entered · {r['closed']} closed ({r['wins']} won, {win_rate}) · "
             f"PF {pf} · {r['open']} open"]
    if r["best"] and r["worst"] and r["closed"] > 1:
        parts.append(f"Best {r['best'][0]} ₹{r['best'][1]:+,.0f} · Worst {r['worst'][0]} ₹{r['worst'][1]:+,.0f}")
    if r["bad_slots"]:
        parts.append(f"⚠ {r['bad_slots']} slot run(s) skipped or failed")
    return title, "\n".join(parts)


def main() -> None:
    ap = argparse.ArgumentParser(description="Send the Traqo weekly report")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--db", default=DB_PATH)
    args = ap.parse_args()
    title, body = format_report(build_report(args.db))
    print(title)
    print(body)
    if not args.dry_run:
        print("inbox id:", traqo_notify.notify("weekly_report", title, body, "/performance"))


if __name__ == "__main__":
    main()
