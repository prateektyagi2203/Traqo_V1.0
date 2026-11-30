"""
Race-safe trade closing shared by the slot engine, the 60s exit watcher and the API.

Light on purpose (no pandas / RAG imports) so the always-on exit watcher stays small.
A trade can only be closed once: every writer goes through close_trade(), which
re-reads the row, claims the LIVE broker exit atomically and updates with
`WHERE status='OPEN'`, so two processes closing the same trade cannot both win
(and cannot both place a SELL).
"""

import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import traqo_notify
from trading_config import get_trade_cost_pct

log = logging.getLogger("trade_closer")

IST = timezone(timedelta(hours=5, minutes=30))
CLAIM_PREFIX = "PENDING:"
CLAIM_TTL_SEC = 120


def now_ist() -> datetime:
    return datetime.now(IST)


def ensure_exit_columns(conn: sqlite3.Connection) -> None:
    """Add trades.exit_time (HH:MM:SS IST of the observed exit price) to older DBs."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(trades)").fetchall()}
    if "exit_time" not in cols:
        try:
            conn.execute("ALTER TABLE trades ADD COLUMN exit_time TEXT")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # another process added it first


def calc_return(trade: dict, exit_price: float, exit_date_str: Optional[str] = None) -> float:
    """Net return % after the applicable cost (intraday if exited on the entry date, else delivery)."""
    entry = trade["entry_price"]
    cost_pct = get_trade_cost_pct(trade.get("entry_date", ""), exit_date_str or "",
                                  trade.get("position_value"))
    if (trade.get("direction") or "").upper() == "BULLISH":
        gross = (exit_price - entry) / entry * 100
    else:
        gross = (entry - exit_price) / entry * 100
    return round(gross - cost_pct, 2)


def ltp_breach(trade: dict, ltp: float) -> Optional[Tuple[str, str]]:
    """(exit_reason, status) if the price breaches SL or target, else None. SL is checked first."""
    bull = (trade.get("direction") or "").upper() == "BULLISH"
    if (ltp <= trade["sl_price"]) if bull else (ltp >= trade["sl_price"]):
        return "sl_hit_intraday", "LOST"
    if (ltp >= trade["target_price"]) if bull else (ltp <= trade["target_price"]):
        return "target_hit_intraday", "WON"
    return None


def _fetch(conn: sqlite3.Connection, trade_id: int) -> Optional[dict]:
    cur = conn.execute("SELECT * FROM trades WHERE id=?", (trade_id,))
    row = cur.fetchone()
    if row is None:
        return None
    return dict(zip([d[0] for d in cur.description], tuple(row)))


def claim_live_exit(conn: sqlite3.Connection, trade_id: int) -> bool:
    """Atomically reserve the broker exit for this trade; False if someone else holds it."""
    now = int(time.time())
    cur = conn.execute(
        "UPDATE trades SET broker_exit_order_id=? WHERE id=? AND status='OPEN' AND "
        "(broker_exit_order_id IS NULL OR broker_exit_order_id='' OR "
        " (broker_exit_order_id LIKE 'PENDING:%' AND CAST(substr(broker_exit_order_id, 9) AS INTEGER) < ?))",
        (f"{CLAIM_PREFIX}{now}", trade_id, now - CLAIM_TTL_SEC))
    conn.commit()
    return cur.rowcount == 1


def close_trade(conn: sqlite3.Connection, trade_id: int, exit_price: float, exit_date: str,
                exit_reason: str, actual_return_pct: float, status: str,
                exit_time: Optional[str] = None) -> bool:
    """Close an OPEN trade exactly once. Returns False if it was already closed or is being closed."""
    ensure_exit_columns(conn)
    row = _fetch(conn, trade_id)
    if row is None or row["status"] != "OPEN":
        return False

    existing = row.get("broker_exit_order_id") or ""
    if row.get("exec_mode") == "LIVE" and (not existing or existing.startswith(CLAIM_PREFIX)):
        if not claim_live_exit(conn, trade_id):
            return False
        from broker_bridge import place_exit_order
        order = place_exit_order(row, exit_reason)
        if order.get("ok"):
            conn.execute("UPDATE trades SET broker_exit_order_id=? WHERE id=?",
                         (order.get("order_id"), trade_id))
        else:
            conn.execute("UPDATE trades SET broker_exit_order_id=NULL WHERE id=?", (trade_id,))
            log.critical(f"[LIVE] EXIT ORDER FAILED for trade {trade_id} "
                         f"{row['ticker']}: {order.get('error')} — SELL MANUALLY IN KITE")
            traqo_notify.notify("run_failure", f"❗ SELL {row['ticker']} MANUALLY in Kite",
                                f"Exit order failed: {str(order.get('error'))[:250]}", "/positions")

    cur = conn.execute(
        "UPDATE trades SET status=?, exit_price=?, exit_date=?, exit_time=?, exit_reason=?, "
        "actual_return_pct=?, updated_at=datetime('now') WHERE id=? AND status='OPEN'",
        (status, exit_price, exit_date, exit_time, exit_reason, actual_return_pct, trade_id))
    conn.commit()
    if cur.rowcount != 1:
        return False

    reason = (exit_reason or "").lower()
    kind = "sl_exit" if ("sl" in reason.split("_") or "gap" in reason) else "trade_exited"
    pnl = (actual_return_pct or 0) / 100 * (row.get("position_value") or 0)
    when = f" · {exit_time}" if exit_time else ""
    traqo_notify.notify(
        kind, f"{'✅' if (actual_return_pct or 0) > 0 else '🔻'} Exit {row['ticker']} "
              f"{actual_return_pct:+.2f}%",
        f"{exit_reason} @ {exit_price:.2f}{when}" + (f" · ₹{pnl:+,.0f}" if pnl else ""),
        "/trades")
    return True
