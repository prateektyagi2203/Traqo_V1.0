"""
Exit watch — 60-second price poller for OPEN trades (SL / target / gap-down exits).

Runs as an always-on systemd service (traqo-exitwatch). Every EXIT_WATCH_INTERVAL_SEC during
market hours it fetches a fresh FYERS quote for the tickers of OPEN trades only (one batched
call) and closes any trade whose price breaches its stop-loss or target. The exit fills at the
price observed in that poll. It never loads the RAG engine or pandas-heavy code paths, so it
stays small next to the slot jobs.

While the watcher is healthy (fresh heartbeat), the slot engine skips today's candle / LTP
SL-target checks for the tickers it priced (see PaperTrader.monitor_open_positions). If the
watcher is down the slots fall back to their old behaviour.

    python exit_watch.py                 # run forever (systemd)
    python exit_watch.py --once --dry-run   # one cycle, log decisions, change nothing
"""

import argparse
import json
import logging
import os
import signal
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import session_control
import trade_closer
from production_profile import gap_exit_price
from trading_config import (
    EXIT_WATCH_ENABLED,
    EXIT_WATCH_END_IST,
    EXIT_WATCH_GAP_WINDOW_END_IST,
    EXIT_WATCH_HEARTBEAT_FILE,
    EXIT_WATCH_INTERVAL_SEC,
    EXIT_WATCH_MAX_DEVIATION_PCT,
    EXIT_WATCH_OFFSET_SEC,
    EXIT_WATCH_STALE_SEC,
    EXIT_WATCH_START_IST,
    PROD_GAP_EXIT_PCT,
    is_trading_day,
)

log = logging.getLogger("exit_watch")

IST = timezone(timedelta(hours=5, minutes=30))
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _abs(p: str) -> str:
    return p if os.path.isabs(p) else os.path.join(_BASE_DIR, p)


def db_path() -> str:
    return os.environ.get("TRAQO_DB") or _abs("paper_trades/paper_trades.db")


def heartbeat_path() -> str:
    return os.environ.get("TRAQO_EXITWATCH_HEARTBEAT") or _abs(EXIT_WATCH_HEARTBEAT_FILE)


def _hm(s: str) -> Tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def window_open(now: datetime) -> bool:
    """Trading day and EXIT_WATCH_START_IST <= HH:MM <= EXIT_WATCH_END_IST."""
    return is_trading_day(now.date()) and _hm(EXIT_WATCH_START_IST) <= (now.hour, now.minute) <= _hm(EXIT_WATCH_END_IST)


# ─── Heartbeat / health (read by the slot engine and the API) ───────────────

def read_heartbeat() -> Optional[dict]:
    try:
        with open(heartbeat_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_heartbeat(data: dict) -> None:
    path = heartbeat_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as e:
        log.warning(f"heartbeat write failed: {e}")


def health(now: Optional[datetime] = None) -> dict:
    """{state: off|ok|stale|error, detail, healthy, unpriced, n_open, last_check, last_exit}.

    healthy = a fresh heartbeat from today whose last quote fetch succeeded, inside market hours.
    """
    now = now or datetime.now(IST)
    base = {"healthy": False, "unpriced": [], "n_open": None, "last_check": None, "last_exit": None}
    if not EXIT_WATCH_ENABLED:
        return {**base, "state": "off", "detail": "disabled in trading_config"}
    hb = read_heartbeat()
    if hb:
        base.update(n_open=hb.get("n_open"), last_check=hb.get("time"), last_exit=hb.get("last_exit"))
    if not window_open(now):
        return {**base, "state": "off", "detail": "outside market hours"}
    age = (time.time() - hb["epoch"]) if hb and hb.get("epoch") else None
    if hb is None or hb.get("date") != now.date().isoformat() or age is None or age > EXIT_WATCH_STALE_SEC:
        sh, sm = _hm(EXIT_WATCH_START_IST)
        if (now - now.replace(hour=sh, minute=sm, second=0, microsecond=0)).total_seconds() < EXIT_WATCH_STALE_SEC \
                and not (hb and hb.get("date") == now.date().isoformat()):
            return {**base, "state": "off", "detail": "starting up for the session"}
        since = f"last check {hb.get('time')}" if hb and hb.get("time") else "no heartbeat"
        return {**base, "state": "stale", "detail": f"watcher not running ({since})"}
    if not hb.get("fetch_ok", False):
        return {**base, "state": "error", "detail": f"price feed failing: {hb.get('reason') or 'unknown'}",
                "unpriced": hb.get("unpriced") or []}
    n = hb.get("n_open") or 0
    detail = f"watching {n} open position{'s' if n != 1 else ''}, checked {hb.get('time')}" if n \
        else f"no open positions, checked {hb.get('time')}"
    return {**base, "state": "ok", "detail": detail, "healthy": True, "unpriced": hb.get("unpriced") or []}


def covers(ticker: str, now: Optional[datetime] = None) -> bool:
    """True if the watcher is healthy and priced this ticker in its last cycle."""
    h = health(now)
    return h["healthy"] and ticker not in h["unpriced"]


# ─── One polling cycle ──────────────────────────────────────────────────────

def _open_trades(conn: sqlite3.Connection) -> List[dict]:
    cur = conn.execute("SELECT * FROM trades WHERE status='OPEN'")
    names = [d[0] for d in cur.description]
    return [dict(zip(names, tuple(r))) for r in cur.fetchall()]


def _valid_quote(q: dict, today: date) -> Optional[str]:
    """None if the quote is usable, else the reason it is rejected."""
    lp = q.get("lp")
    if not lp or lp <= 0:
        return "no price"
    tt = q.get("tt")
    try:
        if tt and datetime.fromtimestamp(int(float(tt)), IST).date() != today:
            return "quote is from a previous session"
    except (TypeError, ValueError, OSError):
        pass
    try:
        prev = float(q.get("prev_close") or 0)
    except (TypeError, ValueError):
        prev = 0
    if prev > 0 and abs(lp / prev - 1) * 100 > EXIT_WATCH_MAX_DEVIATION_PCT:
        return f"{lp} is >{EXIT_WATCH_MAX_DEVIATION_PCT:g}% from previous close {prev}"
    return None


def decide(trade: dict, lp: float, now: datetime) -> Optional[Tuple[str, str]]:
    """(exit_reason, status) for this price, or None. Gap-down first (opening polls only), then SL, then target."""
    if (trade["entry_date"] < now.date().isoformat()
            and (now.hour, now.minute) < _hm(EXIT_WATCH_GAP_WINDOW_END_IST)
            and gap_exit_price(trade, lp, PROD_GAP_EXIT_PCT) is not None):
        return "gap_down_exit_at_open", "LOST" if lp < trade["entry_price"] else "WON"
    return trade_closer.ltp_breach(trade, lp)


def _alert(kind_key: str, kind: str, title: str, body: str, url: str) -> None:
    try:
        import traqo_notify
        traqo_notify.notify_once(kind_key, kind, title, body, url)
    except Exception as e:
        log.warning(f"alert failed: {e}")


def cycle(now: Optional[datetime] = None, dry_run: bool = False, quote_fn=None) -> dict:
    """Poll once. quote_fn(tickers) -> {ticker: {lp, open, prev_close, tt}} (injectable for tests)."""
    now = now or datetime.now(IST)
    today = now.date()
    prev = read_heartbeat() or {}
    hb = {"epoch": time.time(), "date": today.isoformat(), "time": now.strftime("%H:%M:%S"),
          "pid": os.getpid(), "n_open": 0, "fetch_ok": True, "reason": "", "unpriced": [],
          "closed": [], "last_exit": prev.get("last_exit") if prev.get("date") == today.isoformat() else None,
          "fails": 0}
    conn = sqlite3.connect(db_path(), timeout=30)
    try:
        trade_closer.ensure_exit_columns(conn)
        trades = _open_trades(conn)
        hb["n_open"] = len(trades)
        if not trades:
            return _finish(hb, dry_run)

        if quote_fn is None:
            import market_data as md
            quote_fn = md.fresh_quotes
        try:
            quotes = quote_fn({t["ticker"] for t in trades})
        except Exception as e:
            reason = str(e)[:200]
            fails = (prev.get("fails") or 0) + 1 if prev.get("date") == today.isoformat() else 1
            hb.update(fetch_ok=False, reason=reason, fails=fails)
            log.warning(f"price fetch failed ({fails} in a row): {reason}")
            if "token" in reason.lower() or "login" in reason.lower():
                _alert("exitwatch_login", "login_needed", "FYERS login needed — exits not watched",
                       f"{len(trades)} open position(s) have no live SL/target watch: {reason[:150]}", "/settings")
            elif fails >= 3:
                _alert("exitwatch_feed", "run_failure", "Exit watch: price feed failing",
                       f"{len(trades)} open position(s) unwatched for {fails} min: {reason[:150]}", "/dashboard")
            return _finish(hb, dry_run)

        for t in trades:
            q = quotes.get(t["ticker"])
            if not q:
                hb["unpriced"].append(t["ticker"])
                continue
            bad = _valid_quote(q, today)
            if bad:
                hb["unpriced"].append(t["ticker"])
                log.warning(f"{t['ticker']}: quote ignored ({bad})")
                continue
            lp = float(q["lp"])
            hit = decide(t, lp, now)
            if not hit:
                continue
            reason, status = hit
            ret = trade_closer.calc_return(t, lp, today.isoformat())
            msg = f"{t['ticker']} #{t['id']} {reason} @ {lp:.2f} (SL {t['sl_price']} / TGT {t['target_price']}) {ret:+.2f}%"
            if dry_run:
                log.info(f"[DRY-RUN] would exit {msg}")
                continue
            if trade_closer.close_trade(conn, t["id"], lp, today.isoformat(), reason, ret, status,
                                        exit_time=now.strftime("%H:%M:%S")):
                log.info(f"EXIT {msg}")
                hb["closed"].append(t["id"])
                hb["last_exit"] = {"id": t["id"], "ticker": t["ticker"], "reason": reason,
                                   "price": lp, "time": now.strftime("%H:%M:%S")}
            else:
                log.info(f"{t['ticker']} #{t['id']} already closed by another process — skipped")
        return _finish(hb, dry_run)
    finally:
        conn.close()


def _finish(hb: dict, dry_run: bool) -> dict:
    if not dry_run:
        write_heartbeat(hb)
    return hb


# ─── Service loop ───────────────────────────────────────────────────────────

_stop = False


def _handle_stop(signum, _frame):
    global _stop
    _stop = True


def _next_tick(t: float) -> float:
    base = int(t // EXIT_WATCH_INTERVAL_SEC) * EXIT_WATCH_INTERVAL_SEC + EXIT_WATCH_OFFSET_SEC
    return base if t < base else base + EXIT_WATCH_INTERVAL_SEC


def run_forever() -> None:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    log.info(f"exit watch started pid={os.getpid()} window {EXIT_WATCH_START_IST}-{EXIT_WATCH_END_IST} IST "
             f"every {EXIT_WATCH_INTERVAL_SEC}s db={db_path()}")
    while not _stop:
        now = datetime.now(IST)
        if EXIT_WATCH_ENABLED and window_open(now) and not session_control.is_stopped(now):
            try:
                hb = cycle(now)
                if hb["closed"] or not hb["fetch_ok"]:
                    log.info(f"cycle {hb['time']}: open={hb['n_open']} closed={hb['closed']} "
                             f"fetch_ok={hb['fetch_ok']} unpriced={hb['unpriced']}")
            except Exception:
                log.exception("cycle crashed")
        target = _next_tick(time.time())
        while not _stop and time.time() < target:
            time.sleep(min(1.0, max(0.0, target - time.time())))
    log.info("exit watch stopped")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--dry-run", action="store_true", help="log decisions, change nothing (use with --once)")
    ap.add_argument("--force", action="store_true", help="with --once: ignore the market-hours window")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if not EXIT_WATCH_ENABLED:
        log.warning("EXIT_WATCH_ENABLED is False — idling")
    if args.once:
        now = datetime.now(IST)
        if not args.force and not window_open(now):
            print("outside the watch window (use --force)")
            return 0
        print(json.dumps(cycle(now, dry_run=args.dry_run), indent=2))
        return 0
    run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
