"""
Excel export of all Traqo trading data for offline analysis.

    python traqo_export.py [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--out file.xlsx]

One workbook: Trades, Shadow trades, Signal log, Daily P&L, summaries by
pattern / sector / horizon / entry scan time / month, and a Status sheet
(kill-switch snapshot + alerts). `build_export()` returns the bytes so the
web API can stream the same file.
"""

import argparse
import io
import os
import sqlite3
from collections import defaultdict
from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Tuple

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from trading_config import PROD_POSITION_SIZE, get_trade_cost_pct

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(_BASE_DIR, "paper_trades", "paper_trades.db")
ALERTS_LOG = os.path.join(_BASE_DIR, "paper_trades", "ALERTS.log")
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="1F2937")
_CLOSED = "status NOT IN ('OPEN','CANCELLED','SHADOW_OPEN')"


def _rows(conn, sql: str, params: Tuple = ()) -> List[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def _range_clause(col: str, date_from: Optional[str], date_to: Optional[str]) -> Tuple[str, Tuple]:
    parts, params = [], []
    if date_from:
        parts.append(f"{col} >= ?")
        params.append(date_from)
    if date_to:
        parts.append(f"{col} <= ?")
        params.append(date_to)
    return (" WHERE " + " AND ".join(parts)) if parts else "", tuple(params)


def _enrich_trade(t: dict) -> dict:
    """Add position value used, cost %, ₹ charges, gross % and ₹ P&L for closed trades."""
    pv = t.get("position_value") or PROD_POSITION_SIZE
    t["position_value_used"] = pv
    ret = t.get("actual_return_pct")
    if ret is not None and t.get("exit_date"):
        cost = get_trade_cost_pct(t.get("entry_date") or "", t.get("exit_date") or "", pv)
        t["cost_pct"] = round(cost, 4)
        t["charges_rs"] = round(cost / 100 * pv, 2)
        t["gross_return_pct"] = round(ret + cost, 2)
        t["net_pnl_rs"] = round(ret / 100 * pv, 2)
    return t


def _write_sheet(wb: Workbook, title: str, rows: List[dict], columns: List[str] = None):
    ws = wb.create_sheet(title)
    if columns is None:
        columns = list(rows[0].keys()) if rows else ["(no rows)"]
    ws.append(columns)
    for c in ws[1]:
        c.font, c.fill = _HEADER_FONT, _HEADER_FILL
    for r in rows:
        ws.append([r.get(c) for c in columns])
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    for i, col in enumerate(columns, 1):
        sample = [len(str(col))] + [len(str(r.get(col) or "")) for r in rows[:200]]
        ws.column_dimensions[get_column_letter(i)].width = min(max(sample) + 2, 50)
    return ws


def _group_stats(trades: Iterable[dict], key_fn) -> List[dict]:
    groups: Dict[str, List[dict]] = defaultdict(list)
    for t in trades:
        for k in key_fn(t):
            groups[k].append(t)
    out = []
    for k, ts in groups.items():
        rets = [t["actual_return_pct"] for t in ts]
        gains = sum(r for r in rets if r > 0)
        losses = -sum(r for r in rets if r <= 0)
        wins = sum(1 for r in rets if r > 0)
        out.append({
            "group": k, "trades": len(ts), "wins": wins,
            "win_rate_pct": round(wins / len(ts) * 100, 1),
            "profit_factor": round(gains / losses, 2) if losses > 0 else None,
            "avg_return_pct": round(sum(rets) / len(rets), 2),
            "net_pnl_rs": round(sum(t.get("net_pnl_rs") or 0 for t in ts), 0),
        })
    return sorted(out, key=lambda r: (-r["trades"], r["group"]))


def _daily_pnl(closed: List[dict]) -> List[dict]:
    by_day: Dict[str, List[dict]] = defaultdict(list)
    for t in closed:
        by_day[(t["exit_date"] or "")[:10]].append(t)
    out, cum = [], 0.0
    for d in sorted(by_day):
        ts = by_day[d]
        pnl = sum(t.get("net_pnl_rs") or 0 for t in ts)
        cum += pnl
        out.append({"exit_date": d, "trades_closed": len(ts),
                    "wins": sum(1 for t in ts if t["actual_return_pct"] > 0),
                    "net_return_pct_sum": round(sum(t["actual_return_pct"] for t in ts), 2),
                    "net_pnl_rs": round(pnl, 0), "cumulative_pnl_rs": round(cum, 0)})
    return out


def _status_rows(conn) -> List[dict]:
    rows = [{"item": "exported_at", "value": datetime.now().isoformat(timespec="seconds")}]
    try:
        import production_profile as prod
        ks = prod.kill_switch_status(conn)
        rows += [{"item": "kill_switch", "value": "TRIPPED" if ks["tripped"] else "OK"},
                 {"item": "rolling_pf", "value": ks["rolling_pf"]},
                 {"item": "rolling_n", "value": ks["rolling_n"]},
                 {"item": "drawdown_pct_of_capital", "value": ks["drawdown_pct"]}]
        rows += [{"item": "kill_reason", "value": r} for r in ks["reasons"]]
    except Exception as e:
        rows.append({"item": "kill_switch", "value": f"unavailable: {e}"})
    rows.append({"item": "note", "value": "net_pnl_rs uses position_value; legacy trades without "
                 f"one assume Rs {PROD_POSITION_SIZE:,}. Returns are net of the cost model."})
    if os.path.exists(ALERTS_LOG):
        with open(ALERTS_LOG, encoding="utf-8", errors="replace") as f:
            rows += [{"item": "alert", "value": line.strip()} for line in f.readlines()[-500:] if line.strip()]
    return rows


def build_export(db_path: str = DB_PATH, date_from: str = None, date_to: str = None) -> bytes:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        where, params = _range_clause("entry_date", date_from, date_to)
        trades = [_enrich_trade(t) for t in
                  _rows(conn, f"SELECT * FROM trades{where} ORDER BY entry_date, id", params)]
        shadows = _rows(conn, f"SELECT * FROM shadow_trades{where} ORDER BY entry_date, id", params) \
            if _table_exists(conn, "shadow_trades") else []
        swhere, sparams = _range_clause("scan_date", date_from, date_to)
        signals = _rows(conn, f"SELECT * FROM signal_log{swhere} ORDER BY id", sparams) \
            if _table_exists(conn, "signal_log") else []

        closed = [t for t in trades if t.get("status") not in ("OPEN", "CANCELLED")
                  and t.get("actual_return_pct") is not None]
        pats = lambda t: [p.strip() for p in (t.get("patterns") or "").split(",") if p.strip()] or ["(none)"]

        wb = Workbook()
        wb.remove(wb.active)
        _write_sheet(wb, "Trades", trades)
        _write_sheet(wb, "Shadow trades", shadows)
        _write_sheet(wb, "Signal log", signals)
        _write_sheet(wb, "Daily P&L", _daily_pnl(closed))
        _write_sheet(wb, "By pattern", _group_stats(closed, pats))
        _write_sheet(wb, "By sector", _group_stats(closed, lambda t: [t.get("sector") or "unknown"]))
        _write_sheet(wb, "By horizon", _group_stats(closed, lambda t: [t.get("horizon_label") or "?"]))
        _write_sheet(wb, "By scan time", _group_stats(closed, lambda t: [t.get("entry_scan_time") or "legacy"]))
        _write_sheet(wb, "By month", _group_stats(closed, lambda t: [(t.get("exit_date") or "")[:7]]))
        _write_sheet(wb, "By mode", _group_stats(closed, lambda t: [t.get("exec_mode") or "pre-production"]))
        _write_sheet(wb, "Status", _status_rows(conn), ["item", "value"])
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
    finally:
        conn.close()


def export_filename(date_from: str = None, date_to: str = None) -> str:
    return f"traqo_export_{date_from or 'start'}_{date_to or date.today().isoformat()}.xlsx"


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Export Traqo trades to Excel")
    ap.add_argument("--from", dest="date_from")
    ap.add_argument("--to", dest="date_to")
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--out")
    a = ap.parse_args()
    out = a.out or os.path.join(_BASE_DIR, "exports", export_filename(a.date_from, a.date_to))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "wb") as f:
        f.write(build_export(a.db, a.date_from, a.date_to))
    print(f"[OK] {out}")
