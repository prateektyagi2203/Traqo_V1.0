"""
Traqo web API — pure stdlib JSON API + static host for the PWA (web/dist).

Run:   python traqo_api.py [--host 127.0.0.1] [--port 8530]
Prod:  behind Caddy (HTTPS) at traqo.ptlabs.in, APP_ENV=production, APP_PASSWORD set.

Auth: single-user password → HMAC-signed, expiring, HttpOnly cookie bound to a
revocable device id (same model as the Arbitrage bot). Disabled only when
APP_PASSWORD is unset AND APP_ENV != production (local use).
State-changing requests must send Content-Type: application/json (blocks
cross-site form posts; cookie is SameSite=Lax).

The trading DB is opened read-only except for manual exits. The engine
(paper_trader.py) stays a separate cron process; this server never imports it.
"""

import argparse
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

import fyers_auth

fyers_auth.load_dotenv()

import broker_bridge  # noqa: E402
import exit_watch  # noqa: E402
import market_data as md  # noqa: E402
import production_profile as prod  # noqa: E402
import session_control  # noqa: E402
import trade_closer  # noqa: E402
import traqo_export  # noqa: E402
import traqo_notify  # noqa: E402
from trading_config import (  # noqa: E402
    ENTRY_CUTOFF_IST, EXECUTION_MODE, GATE_MIN_DAYS, GATE_MIN_PF, GATE_MIN_TRADES,
    KILL_SWITCH_FILE, KILL_SWITCH_MAX_DD_PCT, KILL_SWITCH_MIN_PF, KILL_SWITCH_MIN_TRADES,
    KILL_SWITCH_ROLLING_N, PROD_BLOCKED_PATTERNS, PROD_BLOCKED_SECTORS, PROD_CAPITAL,
    PROD_CORE_PATTERNS, PROD_FINAL_SLOT, PROD_GAP_EXIT_PCT, PROD_HORIZONS,
    PROD_MAX_TRADES_PER_DAY, PROD_MIN_CONFIDENCE, PROD_MONITOR_TIME, PROD_POSITION_SIZE,
    PROD_RAMP_POSITION_SIZE, PROD_RAMP_TRADES, PROD_REDUCED_POSITION_SIZE, PROD_SCAN_SLOTS,
    PROD_CORE_ONLY_BEFORE, SLOT_GRACE_MIN, WEB_API_PORT, WEB_STATIC_DIR, get_trade_cost_pct,
    is_trading_day,
)

log = logging.getLogger("traqo_api")

IST = timezone(timedelta(hours=5, minutes=30))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("TRAQO_DB") or os.path.join(BASE_DIR, "paper_trades", "paper_trades.db")
ALERTS_LOG = os.path.join(BASE_DIR, "paper_trades", "ALERTS.log")
STATIC_DIR = os.path.join(BASE_DIR, WEB_STATIC_DIR)
LOCK_FILE = os.environ.get("TRAQO_LOCK_FILE", "/tmp/traqo.lock")
SCHEDULE_SLOTS = sorted([PROD_MONITOR_TIME, *PROD_SCAN_SLOTS])
MARKET_OPEN, MARKET_CLOSE = "09:15", "15:30"
VERSION = "1.0"
STARTED = time.time()

COOKIE_NAME = "traqo_session"
SESSION_TTL = 12 * 3600
REMEMBER_TTL = 30 * 24 * 3600
MAX_FAILED_LOGINS, FAILED_WINDOW = 5, 300
MAX_BODY = 64 * 1024
WIN_STATUSES = ("WON", "EXPIRED_WIN")


def now_ist() -> datetime:
    return datetime.now(IST)


class ApiError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# ════════════════════════════════════════════════════════════════════════════
# AUTH
# ════════════════════════════════════════════════════════════════════════════

class WebAuth:
    """Tokens are `<device_id>.<expires>.<sig>`; revoking a device invalidates its cookie."""

    def __init__(self, password: str, secret: str, secure_cookie: bool):
        self.password = password or ""
        self.secret = (secret or secrets.token_urlsafe(32)).encode()
        self.secure_cookie = secure_cookie
        self._failures: Dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> "WebAuth":
        production = os.environ.get("APP_ENV", "development") == "production"
        password = os.environ.get("APP_PASSWORD", "")
        if production and not password:
            raise RuntimeError("APP_PASSWORD must be set when APP_ENV=production")
        secure = os.environ.get("COOKIE_SECURE", "1" if production else "0") == "1"
        return cls(password, os.environ.get("SESSION_SECRET", ""), secure)

    @property
    def enabled(self) -> bool:
        return bool(self.password)

    def check_password(self, candidate: str) -> bool:
        a = hashlib.sha256((candidate or "").encode()).digest()
        b = hashlib.sha256(self.password.encode()).digest()
        return hmac.compare_digest(a, b)

    def _sign(self, payload: str) -> str:
        return base64.urlsafe_b64encode(
            hmac.new(self.secret, payload.encode(), hashlib.sha256).digest()).decode().rstrip("=")

    def issue(self, device_id: str, ttl: int) -> str:
        exp = int(time.time() + ttl)
        return f"{device_id}.{exp}.{self._sign(f'{device_id}.{exp}')}"

    def device_of(self, token: Optional[str], store: traqo_notify.WebStore) -> Optional[str]:
        """Device id for a valid, unexpired, non-revoked token; None otherwise."""
        if not token:
            return None
        parts = token.split(".")
        if len(parts) != 3 or not parts[0] or not parts[1].isdigit():
            return None
        dev, exp, sig = parts
        if not hmac.compare_digest(sig, self._sign(f"{dev}.{exp}")) or int(exp) <= time.time():
            return None
        if not store.device_is_active(dev):
            return None
        store.touch_device(dev)
        return dev

    def rate_limited(self, client: str) -> bool:
        with self._lock:
            q = self._failures[client]
            while q and time.time() - q[0] > FAILED_WINDOW:
                q.popleft()
            return len(q) >= MAX_FAILED_LOGINS

    def record_failure(self, client: str) -> None:
        with self._lock:
            self._failures[client].append(time.time())


# ════════════════════════════════════════════════════════════════════════════
# DATA HELPERS
# ════════════════════════════════════════════════════════════════════════════

@contextmanager
def ro_conn():
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def rows(conn, sql: str, params: tuple = ()) -> List[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def pats(t: dict) -> List[str]:
    return [p.strip() for p in (t.get("patterns") or "").split(",") if p.strip()] or ["(none)"]


def scope_clause(scope: str) -> str:
    """prod = production-profile trades (exec_mode set); paper/live = that mode; all = everything."""
    return {"prod": "exec_mode IS NOT NULL", "paper": "exec_mode='PAPER'", "live": "exec_mode='LIVE'",
            "legacy": "exec_mode IS NULL", "all": "1=1"}.get(scope or "prod", "exec_mode IS NOT NULL")


def summary_stats(closed: List[dict]) -> dict:
    rets = [t["actual_return_pct"] for t in closed]
    pnl = [t.get("net_pnl_rs") or 0 for t in closed]
    wins = [r for r in rets if r > 0]
    gains, losses = sum(wins), -sum(r for r in rets if r <= 0)
    equity = peak = max_dd = 0.0
    for t in sorted(closed, key=lambda t: (t.get("exit_date") or "", t.get("id") or 0)):
        equity += t.get("net_pnl_rs") or 0
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    n = len(rets)
    return {
        "trades": n, "wins": len(wins), "losses": n - len(wins),
        "win_rate": round(len(wins) / n * 100, 1) if n else None,
        "profit_factor": round(gains / losses, 2) if losses > 0 else None,
        "avg_return_pct": round(sum(rets) / n, 2) if n else None,
        "avg_win_pct": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss_pct": round(-losses / (n - len(wins)), 2) if n - len(wins) else None,
        "net_pnl_rs": round(sum(pnl), 0),
        "best_rs": round(max(pnl), 0) if pnl else None,
        "worst_rs": round(min(pnl), 0) if pnl else None,
        "max_drawdown_rs": round(max_dd, 0),
        "max_drawdown_pct": round(max_dd / PROD_CAPITAL * 100, 2),
    }


def closed_trades(conn, scope: str, date_from: str = None, date_to: str = None) -> List[dict]:
    sql = (f"SELECT * FROM trades WHERE {scope_clause(scope)} AND status NOT IN ('OPEN','CANCELLED') "
           "AND actual_return_pct IS NOT NULL")
    params: list = []
    if date_from:
        sql += " AND exit_date >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND exit_date <= ?"
        params.append(date_to)
    return [traqo_export._enrich_trade(t) for t in rows(conn, sql + " ORDER BY exit_date, id", tuple(params))]


def hhmm_plus(hhmm: str, minutes: int) -> str:
    h, m = (int(x) for x in hhmm.split(":"))
    t = h * 60 + m + minutes
    return f"{t // 60:02d}:{t % 60:02d}"


def market_phase(now: datetime) -> str:
    if not is_trading_day(now.date()):
        return "WEEKEND" if now.weekday() >= 5 else "HOLIDAY"
    hm = now.strftime("%H:%M")
    if hm < MARKET_OPEN:
        return "PRE_MARKET"
    return "MARKET_OPEN" if hm < MARKET_CLOSE else "CLOSED"


def slot_runs_for(conn, d: str) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = defaultdict(list)
    if table_exists(conn, "slot_runs"):
        for r in rows(conn, "SELECT * FROM slot_runs WHERE run_date=? ORDER BY id", (d,)):
            out[r["slot"]].append(r)
    return out


def apply_session_stop(state: str, slot: str, day: date, stop_rec: Optional[dict]) -> str:
    """Slots at/after the moment the session was stopped never ran on purpose: show 'stopped', not 'missed'."""
    if not stop_rec or state not in ("missed", "due", "pending"):
        return state
    at = _parse_local(stop_rec.get("stopped_at"))
    if at is None or day.isoformat() != stop_rec.get("date"):
        return state
    return "stopped" if _slot_dt(day, slot) >= at.astimezone(IST) else state


def slot_state(runs: List[dict], slot: str, day: date, now: datetime) -> str:
    """done | failed | data_unavailable | missed | due | pending | off"""
    if runs:
        last = runs[-1]["status"]
        if any(r["status"] == "ok" for r in runs):
            return "done"
        return "failed" if last == "error" else last
    if not is_trading_day(day):
        return "off"
    if day < now.date():
        return "missed"
    if day > now.date():
        return "pending"
    hm = now.strftime("%H:%M")
    if hm >= hhmm_plus(slot, SLOT_GRACE_MIN):
        return "missed"
    return "due" if hm >= slot else "pending"


# ---- catch-up of a missed slot ----
# The API (400 MB cap) never runs the engine itself. It drops this request file; the systemd path unit
# traqo-manual.path starts traqo-manual.service, which runs `paper_trader.py slot <HH:MM>` under the same flock.
MANUAL_REQUEST_FILE = os.path.join(BASE_DIR, "paper_trades", "manual_slot.request")
CATCH_UP_STATES = ("missed", "failed", "data_unavailable")


def _engine_busy() -> bool:
    """True while a manual request is queued or any engine run holds the cron flock."""
    if os.path.exists(MANUAL_REQUEST_FILE):
        return True
    try:
        import fcntl
        with open(LOCK_FILE, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
    except (ImportError, OSError):
        pass
    return False


def catch_up_status(conn, now: datetime, include_due: bool = False) -> dict:
    """Whether the 'run missed slot' button is active, and which slot it would run.

    Active only when the latest slot whose time has passed is missed/failed/data_unavailable. Budgets are
    cumulative and later slots re-run the monitor, so running that latest slot also covers earlier misses.
    include_due also accepts a 'due' slot more than a minute old (cron fired while the session was stopped)."""
    out = {"eligible": False, "slot": None, "kind": None, "running": False, "reason": None}
    today = now.date()
    if not is_trading_day(today):
        out["reason"] = "Not a trading day"
        return out
    if session_control.is_stopped(now):
        out["reason"] = "Session stopped — press Start session to resume"
        return out
    hm = now.strftime("%H:%M")
    runs = slot_runs_for(conn, today.isoformat())
    started = [s for s in SCHEDULE_SLOTS if s <= hm]
    if not started:
        out["reason"] = "No slot is due yet"
        return out
    slot = started[-1]
    state = slot_state(runs.get(slot, []), slot, today, now)
    stale_due = include_due and state == "due" and (now - _slot_dt(today, slot)).total_seconds() >= 60
    if state not in CATCH_UP_STATES and not stale_due:
        out["reason"] = {"done": "Automatic runs are on schedule",
                         "due": f"Automatic {slot} run is due and starting"}.get(state, f"Slot {slot} is {state}")
        return out
    kind = "monitor" if slot == PROD_MONITOR_TIME else "scan"
    out.update(slot=slot, kind=kind)
    if _engine_busy():
        out.update(running=True, reason="A run is in progress")
    elif kind == "scan" and hm >= ENTRY_CUTOFF_IST:
        out["reason"] = f"Past entry cut-off {ENTRY_CUTOFF_IST} — no new entries allowed"
    elif not md.ready()[0]:
        out["reason"] = f"FYERS data unavailable — log in first ({md.ready()[1]})"
    elif kind == "scan" and prod.kill_switch_status(conn)["tripped"]:
        out["reason"] = "Kill-switch tripped — entries are blocked"
    else:
        out["eligible"] = True
    return out


# ---- dashboard slot clock: running / countdown / completed / problem ----
CLOCK_WINDOW_SEC = 30 * 60
SLOT_MARKER_FILE = os.path.join(BASE_DIR, "paper_trades", "slot_running.json")
MARKER_MAX_AGE_SEC = 2 * 3600


def read_slot_marker(now_epoch: float) -> Optional[dict]:
    """The engine's 'I am running slot X' marker. Only meaningful while the engine lock is held (caller checks)."""
    try:
        with open(SLOT_MARKER_FILE, encoding="utf-8") as f:
            m = json.load(f)
        if isinstance(m, dict) and 0 <= now_epoch - float(m.get("epoch", 0)) <= MARKER_MAX_AGE_SEC:
            return m
    except (OSError, ValueError, TypeError):
        pass
    return None


def _slot_kind(slot: str) -> str:
    return "monitor" if slot == PROD_MONITOR_TIME else "scan"


def _slot_dt(day: date, slot: str) -> datetime:
    h, m = (int(x) for x in slot.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=IST)


def _next_slot_after(now: datetime) -> Optional[dict]:
    """First scheduled slot strictly after `now`, rolling to the next trading day."""
    for offset in range(0, 11):
        day = now.date() + timedelta(days=offset)
        if not is_trading_day(day):
            continue
        for s in SCHEDULE_SLOTS:
            dt = _slot_dt(day, s)
            if dt > now:
                return {"slot": s, "kind": _slot_kind(s), "date": day.isoformat(), "today": offset == 0,
                        "epoch": dt.timestamp()}
    return None


def _parse_local(ts) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None


def slot_clock(conn, now: datetime, busy: bool = False, marker: Optional[dict] = None,
               local_now: Optional[datetime] = None) -> dict:
    """What the dashboard banner should show. Priority: running > problem > countdown > completed > idle.

    slot_runs timestamps are naive server-local time (same host as this API), hence `local_now`."""
    local_now = local_now or datetime.now()
    today = now.date()
    nxt = _next_slot_after(now)
    out = {"mode": "idle", "slot": None, "kind": None, "server_epoch": now.timestamp(), "next": nxt,
           "target_epoch": None, "seconds_left": None, "elapsed_seconds": None, "run_seconds": None,
           "state": None, "qualifying": None, "entered": None, "starting": False, "stopped_at": None,
           "window_minutes": CLOCK_WINDOW_SEC // 60}
    if not is_trading_day(today):
        out["mode"] = "off"
        return out
    hm = now.strftime("%H:%M")
    started = [s for s in SCHEDULE_SLOTS if s <= hm]
    runs = slot_runs_for(conn, today.isoformat())
    states = {s: slot_state(runs.get(s, []), s, today, now) for s in started}

    # 1. running (engine holds the lock) or about to start (slot time reached, cron has not recorded anything yet)
    if busy:
        slot = (marker or {}).get("slot") or (started[-1] if started else None)
        started_epoch = (marker or {}).get("epoch")
        out.update(mode="running", slot=slot, kind=_slot_kind(slot) if slot else None,
                   elapsed_seconds=max(0, int(now.timestamp() - float(started_epoch))) if started_epoch else None)
        return out
    stop_rec = session_control.read(now)
    if stop_rec:
        out.update(mode="stopped", stopped_at=stop_rec.get("stopped_at"))
        return out
    if started and states[started[-1]] == "due":
        slot = started[-1]
        out.update(mode="running", slot=slot, kind=_slot_kind(slot), starting=True,
                   elapsed_seconds=max(0, int((now - _slot_dt(today, slot)).total_seconds())))
        return out

    # 2. problem: failed / data unavailable (30 min after it ended) or missed (30 min after the grace period)
    for s in reversed(started):
        st = states[s]
        if st in ("failed", "data_unavailable"):
            fin = _parse_local(runs[s][-1].get("finished_at"))
            age = (local_now - fin).total_seconds() if fin else None
            if age is not None and 0 <= age <= CLOCK_WINDOW_SEC:
                out.update(mode="problem", slot=s, kind=_slot_kind(s), state=st, elapsed_seconds=int(age))
                return out
        elif st == "missed":
            age = (now - _slot_dt(today, s)).total_seconds() - SLOT_GRACE_MIN * 60
            if 0 <= age <= CLOCK_WINDOW_SEC:
                out.update(mode="problem", slot=s, kind=_slot_kind(s), state=st, elapsed_seconds=int(age))
                return out

    # 3. countdown inside the last 30 minutes before the next slot
    if nxt and nxt["today"] and nxt["epoch"] - now.timestamp() <= CLOCK_WINDOW_SEC:
        out.update(mode="countdown", slot=nxt["slot"], kind=nxt["kind"], target_epoch=nxt["epoch"],
                   seconds_left=max(0, int(nxt["epoch"] - now.timestamp())))
        return out

    # 4. completed (30 minutes after a successful run)
    for s in reversed(started):
        if states[s] != "done":
            continue
        ok = [r for r in runs[s] if r["status"] == "ok"][-1]
        fin, beg = _parse_local(ok.get("finished_at")), _parse_local(ok.get("started_at"))
        if not fin or not 0 <= (local_now - fin).total_seconds() <= CLOCK_WINDOW_SEC:
            continue
        out.update(mode="completed", slot=s, kind=_slot_kind(s), state="done",
                   elapsed_seconds=int((local_now - fin).total_seconds()),
                   run_seconds=max(0, int((fin - beg).total_seconds())) if beg else None)
        if out["kind"] == "scan" and table_exists(conn, "signal_log"):
            found = conn.execute("SELECT COUNT(*), COALESCE(SUM(status='rejected'),0) FROM signal_log "
                                 "WHERE scan_date=? AND scan_time=?", (today.isoformat(), s)).fetchone()
            out["qualifying"] = (found[0] or 0) - (found[1] or 0)
            out["entered"] = conn.execute(
                "SELECT COUNT(*) FROM trades WHERE entry_date=? AND entry_scan_time=? AND exec_mode IS NOT NULL",
                (today.isoformat(), s)).fetchone()[0]
        return out
    return out


# ---- LTP cache (FYERS calls are rate-limited; share one snapshot across requests) ----
_ltp_cache: Dict[str, Tuple[float, float]] = {}
_ltp_lock = threading.Lock()


def cached_ltp(tickers: List[str]) -> Dict[str, float]:
    if not tickers:
        return {}
    ttl = 60 if market_phase(now_ist()) == "MARKET_OPEN" else 1800
    with _ltp_lock:
        fresh = {t: v for t, (v, ts) in _ltp_cache.items() if t in tickers and time.time() - ts < ttl}
        missing = [t for t in tickers if t not in fresh]
        if missing and md.ready()[0]:
            try:
                for t, v in md.get_ltp(missing).items():
                    _ltp_cache[t] = (v, time.time())
                    fresh[t] = v
            except Exception as e:
                log.warning(f"LTP fetch failed: {e}")
        return fresh


def kill_file() -> str:
    return KILL_SWITCH_FILE if os.path.isabs(KILL_SWITCH_FILE) else os.path.join(BASE_DIR, KILL_SWITCH_FILE)


# ════════════════════════════════════════════════════════════════════════════
# ENDPOINT IMPLEMENTATIONS
# ════════════════════════════════════════════════════════════════════════════

def api_status(_req) -> dict:
    now = now_ist()
    today = now.date()
    lights = {"server": {"state": "ok", "label": "Server", "detail": f"up {int(time.time() - STARTED)}s"}}

    fs = md.status()
    last = fs.get("last_event") or {}
    stale_fail = last.get("ok") is False and str(last.get("at", ""))[:10] == today.isoformat()
    fy_ok = fs["ok"] and not stale_fail
    lights["fyers"] = {"state": "ok" if fy_ok else "error", "label": "FYERS data",
                       "detail": fs["reason"] if not stale_fail else f"last call failed: {last.get('reason')}",
                       "calls_today": fs.get("calls_today")}

    ks = broker_bridge.kite_status()
    if ks["state"] == "logged_in":
        kite = {"state": "ok", "detail": "logged in today"}
    elif EXECUTION_MODE != "LIVE":
        kite = {"state": "off", "detail": f"not needed in {EXECUTION_MODE} mode ({ks['state']})"}
    else:
        kite = {"state": "error", "detail": "LIVE mode: Kite login needed"}
    lights["kite"] = {**kite, "label": "Kite orders", "kite_state": ks["state"]}

    with ro_conn() as conn:
        runs = slot_runs_for(conn, today.isoformat())
        stop_rec = session_control.read(now)
        states = {s: apply_session_stop(slot_state(runs.get(s, []), s, today, now), s, today, stop_rec)
                  for s in SCHEDULE_SLOTS}
        bad = {s: st for s, st in states.items() if st in ("failed", "missed", "data_unavailable")}
        if not is_trading_day(today):
            bot = {"state": "off", "detail": "no market today"}
        elif stop_rec:
            bot = {"state": "off", "detail": "session stopped — bot is off until you start it or tomorrow 09:20"}
        elif bad:
            bot = {"state": "error", "detail": ", ".join(f"{s} {st}" for s, st in bad.items())}
        else:
            done = [s for s, st in states.items() if st == "done"]
            bot = {"state": "ok", "detail": f"last run {done[-1]}" if done else "waiting for 09:20"}
        last_run = conn.execute("SELECT run_date, slot, status, finished_at FROM slot_runs "
                                "ORDER BY id DESC LIMIT 1").fetchone() if table_exists(conn, "slot_runs") else None
        bot["last_run"] = dict(last_run) if last_run else None
        lights["bot"] = {**bot, "label": "Bot runs"}
        catch_up = catch_up_status(conn, now)

        ew = exit_watch.health(now)
        n_open = conn.execute("SELECT COUNT(*) FROM trades WHERE status='OPEN'").fetchone()[0] \
            if table_exists(conn, "trades") else 0
        if stop_rec:
            lights["exit_watch"] = {"state": "off", "label": "Exit watch",
                                    "detail": f"session stopped — {n_open} open position(s) NOT monitored"
                                    if n_open else "session stopped"}
        elif ew["state"] in ("stale", "error") and n_open == 0:
            lights["exit_watch"] = {"state": "off", "label": "Exit watch", "detail": "no open positions"}
        else:
            lights["exit_watch"] = {"state": "error" if ew["state"] in ("stale", "error") else ew["state"],
                                    "label": "Exit watch", "detail": ew["detail"],
                                    "last_check": ew["last_check"], "last_exit": ew["last_exit"]}

        kss = prod.kill_switch_status(conn)
        lights["kill_switch"] = {"state": "error" if kss["tripped"] else "ok", "label": "Kill-switch",
                                 "detail": "; ".join(kss["reasons"]) or "armed, not tripped",
                                 "manual": os.path.exists(kill_file()),
                                 "rolling_pf": kss["rolling_pf"], "drawdown_pct": kss["drawdown_pct"]}

    hm = now.strftime("%H:%M")
    nxt = next((s for s in SCHEDULE_SLOTS if s > hm), None) if is_trading_day(today) else None
    return {"server_time": now.isoformat(timespec="seconds"), "phase": market_phase(now),
            "mode": EXECUTION_MODE, "version": VERSION, "trading_day": is_trading_day(today),
            "next_slot": nxt, "lights": lights, "catch_up": catch_up,
            "session": {"stopped": bool(stop_rec), "stopped_at": (stop_rec or {}).get("stopped_at"),
                        "open_positions": n_open},
            "all_ok": all(l["state"] in ("ok", "off") for l in lights.values())}


def api_today(req) -> dict:
    now = now_ist()
    d = req.q("date") or now.date().isoformat()
    day = date.fromisoformat(d)
    with ro_conn() as conn:
        runs = slot_runs_for(conn, d)
        sig_counts: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        if table_exists(conn, "signal_log"):
            for r in conn.execute("SELECT scan_time, status, COUNT(*) n FROM signal_log WHERE scan_date=? "
                                  "GROUP BY scan_time, status", (d,)):
                sig_counts[r["scan_time"] or "?"][r["status"]] = r["n"]
        entries = [traqo_export._enrich_trade(t) for t in rows(
            conn, "SELECT * FROM trades WHERE entry_date=? AND exec_mode IS NOT NULL ORDER BY id", (d,))]
        exits = [traqo_export._enrich_trade(t) for t in rows(
            conn, "SELECT * FROM trades WHERE exit_date=? AND exec_mode IS NOT NULL "
                  "AND status NOT IN ('OPEN','CANCELLED') ORDER BY id", (d,))]
        open_n = conn.execute("SELECT COUNT(*) FROM trades WHERE status='OPEN' "
                              "AND exec_mode IS NOT NULL").fetchone()[0]
        is_today = day == now.date()
        catch_up = catch_up_status(conn, now) if is_today else None
        clock = None
        if is_today:
            busy = _engine_busy()
            clock = slot_clock(conn, now, busy, read_slot_marker(now.timestamp()) if busy else None)
    slots = []
    stop_rec = session_control.read(now) if day == now.date() else None
    for s in SCHEDULE_SLOTS:
        rs = runs.get(s, [])
        detail = None
        if rs:
            try:
                detail = json.loads(rs[-1]["detail"] or "null")
            except ValueError:
                detail = rs[-1]["detail"]
        slots.append({
            "slot": s, "kind": "monitor" if s == PROD_MONITOR_TIME else ("final" if s == PROD_FINAL_SLOT else "scan"),
            "budget": PROD_SCAN_SLOTS.get(s, 0),
            "core_only": s < PROD_CORE_ONLY_BEFORE and s in PROD_SCAN_SLOTS and not prod.uncapped_entries(),
            "state": apply_session_stop(slot_state(rs, s, day, now), s, day, stop_rec),
            "runs": [{k: r[k] for k in ("started_at", "finished_at", "status")} for r in rs],
            "signals": dict(sig_counts.get(s, {})),
            "entered": sum(1 for e in entries if e.get("entry_scan_time") == s),
            "detail": detail,
        })
    realised = sum(t.get("net_pnl_rs") or 0 for t in exits)
    return {"date": d, "trading_day": is_trading_day(day), "phase": market_phase(now),
            "slots": slots, "used": len(entries), "cap": PROD_MAX_TRADES_PER_DAY, "uncapped": prod.uncapped_entries(),
            "entries": entries, "exits": exits, "realised_pnl_rs": round(realised, 0),
            "open_positions": open_n, "cutoff": ENTRY_CUTOFF_IST, "catch_up": catch_up, "slot_clock": clock}


def api_signals(req) -> dict:
    with ro_conn() as conn:
        if not table_exists(conn, "signal_log"):
            return {"date": None, "dates": [], "signals": [], "counts": {}}
        dates = [r[0] for r in conn.execute(
            "SELECT DISTINCT scan_date FROM signal_log ORDER BY scan_date DESC LIMIT 60")]
        d = req.q("date") or (dates[0] if dates else now_ist().date().isoformat())
        sql, params = "SELECT * FROM signal_log WHERE scan_date=?", [d]
        if req.q("status"):
            sql += " AND status=?"
            params.append(req.q("status"))
        if req.q("scan_time"):
            sql += " AND scan_time=?"
            params.append(req.q("scan_time"))
        out = rows(conn, sql + " ORDER BY scan_time, id", tuple(params))
        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT status, COUNT(*) FROM signal_log WHERE scan_date=? GROUP BY status", (d,))}
    for s in out:
        try:
            s["reasons"] = json.loads(s["reasons"] or "[]")
        except ValueError:
            s["reasons"] = [s["reasons"]]
        s["core_pattern"] = bool(s["core_pattern"])
    return {"date": d, "dates": dates, "signals": out, "counts": counts}


def _unrealised(t: dict, ltp: Optional[float]) -> dict:
    out = {"ltp": ltp, "unrealised_pct": None, "unrealised_rs": None, "to_sl_pct": None, "to_target_pct": None}
    if not ltp:
        return out
    bull = (t.get("direction") or "").upper() == "BULLISH"
    gross = (ltp - t["entry_price"]) / t["entry_price"] * 100 * (1 if bull else -1)
    pv = t.get("position_value") or PROD_POSITION_SIZE
    cost = get_trade_cost_pct(t.get("entry_date") or "", now_ist().date().isoformat(), pv)
    out["unrealised_pct"] = round(gross - cost, 2)
    out["unrealised_rs"] = round((gross - cost) / 100 * pv, 0)
    out["to_sl_pct"] = round((ltp - t["sl_price"]) / ltp * 100 * (1 if bull else -1), 2)
    out["to_target_pct"] = round((t["target_price"] - ltp) / ltp * 100 * (1 if bull else -1), 2)
    return out


def api_positions(req) -> dict:
    with ro_conn() as conn:
        opens = rows(conn, f"SELECT * FROM trades WHERE status='OPEN' AND {scope_clause(req.q('scope', 'all'))} "
                           "ORDER BY entry_date, id")
    ltp = cached_ltp(sorted({t["ticker"] for t in opens}))
    today = now_ist().date()
    for t in opens:
        t["position_value_used"] = t.get("position_value") or PROD_POSITION_SIZE
        t["gap_exit_level"] = round(t["entry_price"] * (1 - PROD_GAP_EXIT_PCT / 100), 2)
        t["days_held"] = (today - date.fromisoformat(t["entry_date"])).days
        t["production"] = t.get("exec_mode") is not None
        t.update(_unrealised(t, ltp.get(t["ticker"])))
        t.pop("indicators_json", None)
    total = sum(t["unrealised_rs"] or 0 for t in opens)
    fyers_ready = bool(md.ready()[0])
    return {"positions": opens, "unrealised_rs": round(total, 0),
            "quotes_live": bool(ltp) if opens else fyers_ready, "fyers_ready": fyers_ready,
            "deployed_rs": round(sum(t["position_value_used"] for t in opens if t["production"]), 0),
            "capital": PROD_CAPITAL}


def api_trades(req) -> dict:
    sql = f"SELECT * FROM trades WHERE {scope_clause(req.q('scope', 'prod'))}"
    params: list = []
    for col, key, op in (("entry_date", "from", ">="), ("entry_date", "to", "<="),
                         ("horizon_label", "horizon", "="), ("sector", "sector", "=")):
        if req.q(key):
            sql += f" AND {col} {op} ?"
            params.append(req.q(key))
    if req.q("ticker"):
        sql += " AND ticker LIKE ?"
        params.append(f"%{req.q('ticker').upper()}%")
    if req.q("pattern"):
        sql += " AND patterns LIKE ?"
        params.append(f"%{req.q('pattern')}%")
    outcome = req.q("outcome")
    if outcome == "won":
        sql += " AND status IN ('WON','EXPIRED_WIN')"
    elif outcome == "lost":
        sql += " AND status IN ('LOST','EXPIRED_LOSS')"
    elif outcome == "open":
        sql += " AND status='OPEN'"
    elif outcome == "manual":
        sql += " AND exit_reason='manual_exit'"
    limit = min(max(int(req.q("limit", "100")), 1), 1000)
    offset = max(int(req.q("offset", "0")), 0)
    with ro_conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", tuple(params)).fetchone()[0]
        out = [traqo_export._enrich_trade(t) for t in rows(
            conn, sql + " ORDER BY entry_date DESC, id DESC LIMIT ? OFFSET ?", (*params, limit, offset))]
    store = traqo_notify.WebStore()
    try:
        notes = store.get_notes([t["id"] for t in out])
    finally:
        store.close()
    for t in out:
        t.pop("indicators_json", None)
        t["journal"] = notes.get(t["id"])
    return {"total": total, "limit": limit, "offset": offset, "trades": out}


def api_set_note(req, trade_id: str) -> dict:
    body = req.json()
    store = traqo_notify.WebStore()
    try:
        return store.set_note(int(trade_id), str(body.get("note", "")), list(body.get("tags") or []))
    finally:
        store.close()


def api_performance(req) -> dict:
    scope = req.q("scope", "prod")
    with ro_conn() as conn:
        closed = closed_trades(conn, scope, req.q("from"), req.q("to"))
        shadow = []
        if table_exists(conn, "shadow_trades"):
            sql = ("SELECT * FROM shadow_trades WHERE status NOT IN ('SHADOW_OPEN') "
                   "AND actual_return_pct IS NOT NULL")
            params: list = []
            if req.q("from"):
                sql += " AND exit_date >= ?"
                params.append(req.q("from"))
            if req.q("to"):
                sql += " AND exit_date <= ?"
                params.append(req.q("to"))
            shadow = rows(conn, sql, tuple(params))
    manual = [t for t in closed if t.get("exit_reason") == "manual_exit"]
    strategy = [t for t in closed if t.get("exit_reason") != "manual_exit"]
    prod_h = [s for s in shadow if s.get("horizon_label") in PROD_HORIZONS]
    g = traqo_export._group_stats

    def shadow_stats(ss: List[dict]) -> dict:
        r = [s["actual_return_pct"] for s in ss]
        gains, losses = sum(x for x in r if x > 0), -sum(x for x in r if x <= 0)
        return {"trades": len(r), "win_rate": round(sum(1 for x in r if x > 0) / len(r) * 100, 1) if r else None,
                "profit_factor": round(gains / losses, 2) if losses > 0 else None,
                "avg_return_pct": round(sum(r) / len(r), 2) if r else None}

    return {
        "scope": scope, "from": req.q("from"), "to": req.q("to"),
        "stats": summary_stats(strategy), "stats_incl_manual": summary_stats(closed),
        "manual_exits": summary_stats(manual),
        "daily": traqo_export._daily_pnl(closed),
        "by_pattern": g(strategy, pats),
        "by_sector": g(strategy, lambda t: [t.get("sector") or "unknown"]),
        "by_horizon": g(strategy, lambda t: [t.get("horizon_label") or "?"]),
        "by_scan_time": g(strategy, lambda t: [t.get("entry_scan_time") or "legacy"]),
        "by_month": g(strategy, lambda t: [(t.get("exit_date") or "")[:7]]),
        "by_exit_reason": g(closed, lambda t: [re.sub(r"\s*\(.*", "", t.get("exit_reason") or "?")]),
        "by_weekday": g(strategy, lambda t: [date.fromisoformat(t["entry_date"]).strftime("%a")]),
        "by_mode": g(closed, lambda t: [t.get("exec_mode") or "pre-production"]),
        "shadow": {"all": shadow_stats(shadow), "prod_horizons": shadow_stats(prod_h)},
    }


def _trading_days(start: date, end: date) -> List[date]:
    out, d = [], start
    while d <= end:
        if is_trading_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def api_gate(_req) -> dict:
    now = now_ist()
    with ro_conn() as conn:
        first = conn.execute("SELECT MIN(entry_date) FROM trades WHERE exec_mode='PAPER'").fetchone()[0]
        first_run = conn.execute("SELECT MIN(run_date) FROM slot_runs").fetchone()[0] \
            if table_exists(conn, "slot_runs") else None
        start = min(x for x in (first, first_run) if x) if (first or first_run) else None
        closed = closed_trades(conn, "paper", start) if start else []
        closed = [t for t in closed if t.get("exit_reason") != "manual_exit"]
        kss = prod.kill_switch_status(conn)
        kill_blocks = conn.execute("SELECT COUNT(*) FROM signal_log WHERE status='blocked' AND reasons LIKE "
                                   "'%kill-switch%' AND scan_date>=?", (start or "9999",)).fetchone()[0] \
            if table_exists(conn, "signal_log") else 0
        order_fail = conn.execute("SELECT COUNT(*) FROM signal_log WHERE status='order_failed' AND scan_date>=?",
                                  (start or "9999",)).fetchone()[0] if table_exists(conn, "signal_log") else 0
        infra, missed = [], []
        if start:
            for day in _trading_days(date.fromisoformat(start), now.date()):
                runs = slot_runs_for(conn, day.isoformat())
                for s in SCHEDULE_SLOTS:
                    st = slot_state(runs.get(s, []), s, day, now)
                    if st in ("failed", "data_unavailable"):
                        infra.append(f"{day} {s} {st}")
                    elif st == "missed":
                        missed.append(f"{day} {s}")
    days = len(_trading_days(date.fromisoformat(start), now.date())) if start else 0
    st = summary_stats(closed)
    pf = st["profit_factor"]
    errors = len(infra) + len(missed) + order_fail
    criteria = [
        {"key": "trades", "label": f"Closed paper trades ≥ {GATE_MIN_TRADES}", "value": st["trades"],
         "target": GATE_MIN_TRADES, "pass": st["trades"] >= GATE_MIN_TRADES},
        {"key": "days", "label": f"Paper phase ≥ {GATE_MIN_DAYS} trading days", "value": days,
         "target": GATE_MIN_DAYS, "pass": days >= GATE_MIN_DAYS},
        {"key": "pf", "label": f"Net profit factor ≥ {GATE_MIN_PF}", "value": pf, "target": GATE_MIN_PF,
         "pass": pf is not None and pf >= GATE_MIN_PF},
        {"key": "kill_switch", "label": "Kill-switch never tripped", "value": kill_blocks + (1 if kss["tripped"] else 0),
         "target": 0, "pass": not kss["tripped"] and kill_blocks == 0},
        {"key": "infra", "label": "Zero missed/failed runs and order errors", "value": errors, "target": 0,
         "pass": errors == 0, "details": (infra + [f"missed {m}" for m in missed])[:50]},
        {"key": "drawdown", "label": f"Max drawdown < {KILL_SWITCH_MAX_DD_PCT}% of capital",
         "value": st["max_drawdown_pct"], "target": KILL_SWITCH_MAX_DD_PCT,
         "pass": st["max_drawdown_pct"] < KILL_SWITCH_MAX_DD_PCT},
    ]
    hard_fail = (not criteria[3]["pass"]) or (st["trades"] >= GATE_MIN_TRADES and not criteria[2]["pass"])
    matured = criteria[0]["pass"] and criteria[1]["pass"]
    verdict = ("NO_DATA" if not start else "FAIL" if hard_fail else
               "PASS" if all(c["pass"] for c in criteria) else "FAIL" if matured else "IN_PROGRESS")
    return {"window_start": start, "today": now.date().isoformat(), "days_elapsed": days,
            "stats": st, "criteria": criteria, "verdict": verdict, "mode": EXECUTION_MODE,
            "rolling_pf": kss["rolling_pf"], "rolling_n": kss["rolling_n"]}


def api_alerts(req) -> dict:
    store = traqo_notify.WebStore()
    try:
        after = int(req.q("after", "0"))
        limit = min(int(req.q("limit", "100")), 500)
        res = {"notifications": store.list_notifications(after, limit),
               "unread": store.unread_count(), "read_upto": store.read_upto()}
    finally:
        store.close()
    log_lines: List[str] = []
    if os.path.exists(ALERTS_LOG):
        with open(ALERTS_LOG, encoding="utf-8", errors="replace") as f:
            log_lines = [ln.rstrip() for ln in deque(f, maxlen=200) if ln.strip()]
    res["engine_alerts"] = list(reversed(log_lines))
    return res


def api_mark_read(req) -> dict:
    body = req.json()
    store = traqo_notify.WebStore()
    try:
        unread = store.mark_read(body.get("upto"))
        return {"unread": unread, "read_upto": store.read_upto()}
    finally:
        store.close()


def api_settings(req) -> dict:
    store = traqo_notify.WebStore()
    try:
        devices = store.list_devices()
    finally:
        store.close()
    return {
        "mode": EXECUTION_MODE, "capital": PROD_CAPITAL,
        "strategy": {"name": "BTST Core", "horizons": sorted(PROD_HORIZONS),
                     "min_confidence": PROD_MIN_CONFIDENCE,
                     "core_patterns": sorted(PROD_CORE_PATTERNS),
                     "blocked_patterns": sorted(PROD_BLOCKED_PATTERNS),
                     "blocked_sectors": sorted(PROD_BLOCKED_SECTORS)},
        "sizing": {"core": PROD_POSITION_SIZE, "reduced": PROD_REDUCED_POSITION_SIZE,
                   "ramp": PROD_RAMP_POSITION_SIZE, "ramp_trades": PROD_RAMP_TRADES,
                   "max_trades_per_day": PROD_MAX_TRADES_PER_DAY, "uncapped": prod.uncapped_entries()},
        "schedule": {"monitor": PROD_MONITOR_TIME, "slots": PROD_SCAN_SLOTS, "final": PROD_FINAL_SLOT,
                     "core_only_before": PROD_CORE_ONLY_BEFORE, "entry_cutoff": ENTRY_CUTOFF_IST,
                     "gap_exit_pct": PROD_GAP_EXIT_PCT},
        "kill_switch": {"rolling_n": KILL_SWITCH_ROLLING_N, "min_pf": KILL_SWITCH_MIN_PF,
                        "min_trades": KILL_SWITCH_MIN_TRADES, "max_dd_pct": KILL_SWITCH_MAX_DD_PCT,
                        "manual_stop": os.path.exists(kill_file())},
        "gate": {"min_trades": GATE_MIN_TRADES, "min_pf": GATE_MIN_PF, "min_days": GATE_MIN_DAYS},
        "brokers": {"fyers": fyers_auth.status(), "kite": broker_bridge.kite_status()},
        "push_enabled": traqo_notify.push_enabled(),
        "devices": devices, "current_device": req.device_id,
        "auth_required": req.server.auth.enabled,
    }


def _require_reauth(req, body: dict, action: str) -> None:
    if EXECUTION_MODE == "LIVE" and req.server.auth.enabled:
        if not req.server.auth.check_password(str(body.get("password", ""))):
            raise ApiError(403, f"Password required to {action} in LIVE mode")


class _EngineLock:
    """Hold the cron flock while writing so a manual exit never races an engine run (Linux only)."""

    def __enter__(self):
        self.f = None
        try:
            import fcntl
        except ImportError:
            return self
        self.f = open(LOCK_FILE, "a")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            self.f = None
            raise ApiError(409, "An engine run is in progress — retry in a minute")
        return self

    def __exit__(self, *exc):
        if self.f:
            import fcntl
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()


def api_manual_exit(req, trade_id: str) -> dict:
    body = req.json()
    _require_reauth(req, body, "exit a position")
    with _EngineLock():
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM trades WHERE id=?", (int(trade_id),)).fetchone()
            if row is None:
                raise ApiError(404, "Trade not found")
            t = dict(row)
            if t["status"] != "OPEN":
                raise ApiError(409, f"Trade is already {t['status']}")
            px = cached_ltp([t["ticker"]]).get(t["ticker"])
            if not px:
                raise ApiError(503, "No live FYERS price — cannot price the exit (login to FYERS?)")
            trade_closer.ensure_exit_columns(conn)
            existing = t.get("broker_exit_order_id") or ""
            if t.get("exec_mode") == "LIVE" and (not existing or existing.startswith(trade_closer.CLAIM_PREFIX)):
                # Same atomic claim the exit watcher uses, so only one of us places the SELL.
                if not trade_closer.claim_live_exit(conn, t["id"]):
                    raise ApiError(409, "This position is already being exited — refresh")
                order = broker_bridge.place_exit_order(t, "manual_exit")
                if not order.get("ok"):
                    conn.execute("UPDATE trades SET broker_exit_order_id=NULL WHERE id=?", (t["id"],))
                    conn.commit()
                    raise ApiError(502, f"Kite exit order failed: {order.get('error')} — sell manually in Kite")
                conn.execute("UPDATE trades SET broker_exit_order_id=? WHERE id=?", (order.get("order_id"), t["id"]))
                px = order.get("avg_price") or px
            d = now_ist().date().isoformat()
            pv = t.get("position_value") or PROD_POSITION_SIZE
            bull = (t.get("direction") or "").upper() == "BULLISH"
            gross = (px - t["entry_price"]) / t["entry_price"] * 100 * (1 if bull else -1)
            ret = round(gross - get_trade_cost_pct(t["entry_date"], d, pv), 2)
            status = "WON" if ret > 0 else "LOST"
            cur = conn.execute("UPDATE trades SET status=?, exit_price=?, exit_date=?, exit_time=?, "
                               "exit_reason='manual_exit', actual_return_pct=?, updated_at=datetime('now') "
                               "WHERE id=? AND status='OPEN'",
                               (status, px, d, now_ist().strftime("%H:%M:%S"), ret, t["id"]))
            conn.commit()
            if cur.rowcount != 1:
                raise ApiError(409, "Trade was closed by the exit watcher a moment ago — refresh")
        finally:
            conn.close()
    traqo_notify.notify("trade_exited", f"✋ Manual exit {t['ticker']} {ret:+.2f}%",
                        f"@ {px:.2f} · ₹{ret / 100 * pv:+,.0f}", "/trades")
    return {"ok": True, "trade_id": t["id"], "exit_price": px, "return_pct": ret, "status": status}


def _queue_manual_slot(slot: str) -> bool:
    """Drop the request file that the systemd path unit turns into a slot run. False if one is already queued."""
    try:
        fd = os.open(MANUAL_REQUEST_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        f.write(slot)
    return True


def api_run_missed(req) -> tuple:
    body = req.json()
    _require_reauth(req, body, "run a missed slot")
    with ro_conn() as conn:
        info = catch_up_status(conn, now_ist())
    if not info["eligible"]:
        raise ApiError(409, info["reason"] or "Nothing to catch up")
    if body.get("slot") and body["slot"] != info["slot"]:
        raise ApiError(409, f"State changed: the slot to run is now {info['slot']} — refresh and retry")
    if not _queue_manual_slot(info["slot"]):
        raise ApiError(409, "A manual run is already queued")
    log.warning(f"manual catch-up requested for slot {info['slot']} by device {req.device_id}")
    return 202, {"ok": True, "slot": info["slot"], "kind": info["kind"]}, {}


def api_session_stop(req) -> dict:
    """Bot off for the rest of today (IST): slots skip, exit watch idles. Auto-resumes the next day."""
    now = now_ist()
    if session_control.is_stopped(now):
        return {"stopped": True, "already": True, "stopped_at": session_control.read(now).get("stopped_at")}
    rec = session_control.stop(by=req.device_id or "", now=now)
    with ro_conn() as conn:
        n_open = conn.execute("SELECT COUNT(*) FROM trades WHERE status='OPEN'").fetchone()[0] \
            if table_exists(conn, "trades") else 0
    log.warning(f"session STOPPED by device {req.device_id} ({n_open} open positions)")
    traqo_notify.notify("kill_switch", "⏹ Session stopped (manual)",
                        f"Bot is off until you start it or tomorrow 09:20 · {n_open} open position(s) not monitored",
                        "/dashboard")
    return {"stopped": True, "already": False, "stopped_at": rec["stopped_at"], "open_positions": n_open}


def api_session_start(req) -> dict:
    """Resume the session and queue the latest due slot (same path as the 'Run missed scan' button)."""
    body = req.json()
    _require_reauth(req, body, "start the session")
    now = now_ist()
    was_stopped = session_control.is_stopped(now)
    session_control.clear()
    if not was_stopped:
        return {"started": True, "was_stopped": False, "catch_up": None}
    with ro_conn() as conn:
        info = catch_up_status(conn, now, include_due=True)
    queued = info["eligible"] and _queue_manual_slot(info["slot"])
    log.warning(f"session STARTED by device {req.device_id}; catch-up slot={info['slot']} queued={queued}")
    traqo_notify.notify("kill_switch", "▶ Session started (manual)",
                        "Bot is on again" + (f" · running the {info['slot']} slot now" if queued else ""),
                        "/dashboard")
    return {"started": True, "was_stopped": True,
            "catch_up": {"queued": bool(queued), "slot": info["slot"] if queued else None,
                         "kind": info["kind"] if queued else None,
                         "reason": None if queued else (info["reason"] or "A run is already queued")}}


def api_kill_switch(req) -> dict:
    body = req.json()
    on = bool(body.get("on"))
    path = kill_file()
    if on:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"manual stop from PWA at {now_ist().isoformat(timespec='seconds')}\n")
        traqo_notify.notify("kill_switch", "⛔ Kill-switch ON (manual)", "New entries are blocked", "/settings")
    else:
        _require_reauth(req, body, "re-enable entries")
        if os.path.exists(path):
            os.remove(path)
        traqo_notify.notify("kill_switch", "✅ Kill-switch OFF (manual)",
                            "Entries allowed again (automatic PF/DD checks still apply)", "/settings")
    with ro_conn() as conn:
        kss = prod.kill_switch_status(conn)
    return {"manual_stop": os.path.exists(path), "tripped": kss["tripped"], "reasons": kss["reasons"]}


def api_export(req):
    data = traqo_export.build_export(DB_PATH, req.q("from"), req.q("to"))
    name = traqo_export.export_filename(req.q("from"), req.q("to"))
    return 200, data, {
        "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "Content-Disposition": f'attachment; filename="{os.path.basename(name)}"'}


# ---- push / notifications / devices ----

def _with_store(fn: Callable):
    store = traqo_notify.WebStore()
    try:
        return fn(store)
    finally:
        store.close()


def api_push_config(req) -> dict:
    enabled = traqo_notify.push_enabled()
    return _with_store(lambda s: {
        "push_enabled": enabled, "public_key": os.environ.get("VAPID_PUBLIC_KEY") if enabled else None,
        "subscribed": s.device_has_subscription(req.device_id)})


def api_push_subscribe(req) -> dict:
    if not traqo_notify.push_enabled():
        raise ApiError(503, "Push is not configured on the server (VAPID keys missing)")
    b = req.json()
    keys = b.get("keys") or {}
    endpoint = str(b.get("endpoint", ""))
    if not endpoint.startswith("https://") or len(endpoint) > 1000 or not keys.get("p256dh") or not keys.get("auth"):
        raise ApiError(400, "Invalid push subscription")
    _with_store(lambda s: s.upsert_subscription(req.device_id, endpoint, str(keys["p256dh"])[:300],
                                                str(keys["auth"])[:100]))
    return {"subscribed": True}


def api_push_unsubscribe(req) -> dict:
    endpoint = str(req.json().get("endpoint", ""))
    _with_store(lambda s: s.remove_subscription(endpoint))
    return {"subscribed": False}


def api_push_test(req) -> dict:
    if not traqo_notify.push_enabled():
        raise ApiError(503, "Push is not configured on the server (VAPID keys missing)")
    return {"delivered": _with_store(lambda s: traqo_notify.send_test(s, req.device_id))}


def api_get_prefs(req) -> dict:
    return _with_store(lambda s: s.get_prefs(req.device_id))


def api_put_prefs(req) -> dict:
    cats = req.json().get("categories") or {}
    return _with_store(lambda s: s.set_prefs(req.device_id, cats))


def api_devices(req) -> dict:
    return _with_store(lambda s: {"devices": s.list_devices(), "current": req.device_id})


def api_revoke_device(req, device_id: str) -> dict:
    if not _with_store(lambda s: s.revoke_device(device_id)):
        raise ApiError(404, "Device not found")
    return {"ok": True}


# ---- broker logins ----
_oauth_states: Dict[str, Tuple[str, float]] = {}
OAUTH_STATE_TTL = 900


def _new_oauth_state(broker: str) -> str:
    now = time.time()
    for k in [k for k, (_, ts) in _oauth_states.items() if now - ts > OAUTH_STATE_TTL]:
        _oauth_states.pop(k, None)
    state = secrets.token_urlsafe(16)
    _oauth_states[state] = (broker, now)
    return state


def _take_oauth_state(broker: str, state: Optional[str]) -> bool:
    entry = _oauth_states.pop(state or "", None)
    return bool(entry) and entry[0] == broker and time.time() - entry[1] <= OAUTH_STATE_TTL


def _login_response(req, url: str):
    # An installed iOS PWA opens broker pages in a separate browser without our cookie, so the app fetches the URL
    # as JSON (authenticated) and opens it itself; the callback is then authorised by the one-time state.
    if req.q("format") == "json":
        return {"login_url": url}
    return 302, b"", {"Location": url}


def auth_fyers_login(req):
    return _login_response(req, fyers_auth.login_url(_new_oauth_state("fyers")))


def auth_fyers_callback(req):
    code, state = req.q("auth_code"), req.q("state")
    if not _take_oauth_state("fyers", state):
        return _redirect("/settings?fyers=error&msg=" + quote("login expired or state mismatch — retry"))
    if not code:
        return _redirect("/settings?fyers=error&msg=" + quote("missing auth_code"))
    try:
        fyers_auth.exchange_code(code)
        md._fail_reason = None
    except Exception as e:
        return _redirect("/settings?fyers=error&msg=" + quote(str(e)[:200]))
    return _redirect("/settings?fyers=ok")


def auth_kite_login(req):
    try:
        return _login_response(req, broker_bridge.kite_login_url(_new_oauth_state("kite")))
    except RuntimeError as e:
        raise ApiError(503, str(e))


def auth_kite_callback(req):
    if not _take_oauth_state("kite", req.q("state")):
        return _redirect("/settings?kite=error&msg=" + quote("login expired or state mismatch — retry"))
    if req.q("status") != "success" or not req.q("request_token"):
        return _redirect("/settings?kite=error&msg=" + quote(req.q("message") or "login cancelled"))
    try:
        broker_bridge.kite_exchange(req.q("request_token"))
        broker_bridge._kite = None
    except Exception as e:
        return _redirect("/settings?kite=error&msg=" + quote(str(e)[:200]))
    return _redirect("/settings?kite=ok")


def auth_status(_req) -> dict:
    return {"fyers": fyers_auth.status(), "kite": broker_bridge.kite_status()}


def _redirect(location: str):
    return 303, b"", {"Location": location}


# ---- web login ----

def _device_label(ua: str, supplied: str) -> str:
    if supplied.strip():
        return supplied.strip()[:80]
    os_name = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                                   ("Windows", "Windows"), ("Mac OS", "Mac"), ("Linux", "Linux")) if k in ua), "Device")
    browser = next((n for k, n in (("Edg/", "Edge"), ("Firefox", "Firefox"), ("CriOS", "Chrome"),
                                   ("Chrome", "Chrome"), ("Safari", "Safari")) if k in ua), "browser")
    return f"{os_name} {browser}"


def web_login(req):
    auth = req.server.auth
    if not auth.enabled:
        if not req.authenticated:
            raise ApiError(403, "Remote login is disabled: set APP_PASSWORD in the server .env")
        return {"authenticated": True, "auth_required": False}
    client = req.client_ip()
    if auth.rate_limited(client):
        raise ApiError(429, "Too many failed attempts; try again in a few minutes")
    body = req.json()
    if not auth.check_password(str(body.get("password", ""))):
        auth.record_failure(client)
        raise ApiError(401, "Wrong password")
    ttl = REMEMBER_TTL if body.get("remember") else SESSION_TTL
    dev = req.device_id if req.device_id != "local" else None
    if not dev:
        dev = _with_store(lambda s: s.create_device(_device_label(req.headers.get("User-Agent", ""),
                                                                   str(body.get("label", "")))))
    cookie = (f"{COOKIE_NAME}={auth.issue(dev, ttl)}; Max-Age={ttl}; Path=/; HttpOnly; SameSite=Lax"
              + ("; Secure" if auth.secure_cookie else ""))
    return 200, {"authenticated": True, "auth_required": True, "device_id": dev}, {"Set-Cookie": cookie}


def web_logout(req):
    cookie = f"{COOKIE_NAME}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"
    return 200, {"authenticated": False}, {"Set-Cookie": cookie}


def web_me(req) -> dict:
    return {"auth_required": req.server.auth.enabled or not req.authenticated,
            "authenticated": req.authenticated,
            "device_id": req.device_id if req.authenticated else None}


# ════════════════════════════════════════════════════════════════════════════
# ROUTING + SERVER
# ════════════════════════════════════════════════════════════════════════════

# (method, pattern, handler, needs_auth)
ROUTES: List[Tuple[str, "re.Pattern", Callable, bool]] = [(m, re.compile(f"^{p}$"), h, a) for m, p, h, a in [
    ("GET", "/api/health", lambda r: {"ok": True, "version": VERSION}, False),
    ("POST", "/web/login", web_login, False),
    ("POST", "/web/logout", web_logout, False),
    ("GET", "/web/me", web_me, False),
    ("GET", "/api/status", api_status, True),
    ("GET", "/api/today", api_today, True),
    ("GET", "/api/signals", api_signals, True),
    ("GET", "/api/positions", api_positions, True),
    ("POST", r"/api/positions/(\d+)/exit", api_manual_exit, True),
    ("GET", "/api/trades", api_trades, True),
    ("PUT", r"/api/trades/(\d+)/note", api_set_note, True),
    ("GET", "/api/performance", api_performance, True),
    ("GET", "/api/gate", api_gate, True),
    ("GET", "/api/alerts", api_alerts, True),
    ("POST", "/api/notifications/read", api_mark_read, True),
    ("GET", "/api/notifications/prefs", api_get_prefs, True),
    ("PUT", "/api/notifications/prefs", api_put_prefs, True),
    ("GET", "/api/settings", api_settings, True),
    ("POST", "/api/kill-switch", api_kill_switch, True),
    ("POST", "/api/run-missed", api_run_missed, True),
    ("POST", "/api/session-stop", api_session_stop, True),
    ("POST", "/api/session-start", api_session_start, True),
    ("GET", "/api/export.xlsx", api_export, True),
    ("GET", "/api/push/config", api_push_config, True),
    ("POST", "/api/push/subscribe", api_push_subscribe, True),
    ("POST", "/api/push/unsubscribe", api_push_unsubscribe, True),
    ("POST", "/api/push/test", api_push_test, True),
    ("GET", "/api/devices", api_devices, True),
    ("DELETE", r"/api/devices/([\w-]+)", api_revoke_device, True),
    ("GET", "/auth/status", auth_status, True),
    ("GET", "/auth/fyers/login", auth_fyers_login, True),
    ("GET", "/auth/fyers/callback", auth_fyers_callback, False),
    ("GET", "/auth/kite/login", auth_kite_login, True),
    ("GET", "/auth/kite/callback", auth_kite_callback, False),
]]


class TraqoServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, handler, auth: WebAuth, trust_proxy: bool):
        super().__init__(addr, handler)
        self.auth = auth
        self.trust_proxy = trust_proxy


class Handler(BaseHTTPRequestHandler):
    server: TraqoServer
    server_version = "Traqo"
    sys_version = ""

    # ---- request helpers ----
    def q(self, key: str, default: str = None) -> Optional[str]:
        v = self._query.get(key)
        return v[0] if v else default

    def json(self) -> dict:
        if self._body is None:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ApiError(413, "Request body too large")
            raw = self.rfile.read(n) if n else b""
            try:
                self._body = json.loads(raw or b"{}")
            except ValueError:
                raise ApiError(400, "Invalid JSON body")
            if not isinstance(self._body, dict):
                raise ApiError(400, "JSON body must be an object")
        return self._body

    def client_ip(self) -> str:
        if self.server.trust_proxy:
            fwd = self.headers.get("X-Forwarded-For")
            if fwd:
                return fwd.split(",")[0].strip()
        return self.client_address[0]

    def log_message(self, fmt, *args):
        log.info("%s %s", self.client_ip(), fmt % args)

    # ---- dispatch ----
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str):
        url = urlparse(self.path)
        self._query = parse_qs(url.query)
        self._body = None
        path = url.path.rstrip("/") or "/"
        auth = self.server.auth
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        token = cookie[COOKIE_NAME].value if COOKIE_NAME in cookie else None
        if auth.enabled:
            self.device_id = _with_store(lambda s: auth.device_of(token, s))
            self.authenticated = self.device_id is not None
        else:
            # No APP_PASSWORD: trust direct/SSH-tunnel callers only, never traffic arriving via a reverse proxy.
            self.device_id = "local"
            self.authenticated = not self.headers.get("X-Forwarded-For")
        try:
            for m, pat, handler, needs_auth in ROUTES:
                match = pat.match(path)
                if not match:
                    continue
                if m != method:
                    continue
                if needs_auth and not self.authenticated:
                    raise ApiError(401, "Login required")
                if method in ("POST", "PUT") \
                        and "application/json" not in (self.headers.get("Content-Type") or ""):
                    raise ApiError(415, "Content-Type must be application/json")
                result = handler(self, *match.groups())
                self._respond(result)
                return
            if any(p.match(path) for _, p, _, _ in ROUTES):
                raise ApiError(405, "Method not allowed")
            if path.startswith(("/api/", "/web/", "/auth/")):
                raise ApiError(404, "Not found")
            if method != "GET":
                raise ApiError(405, "Method not allowed")
            self._static(url.path)
        except ApiError as e:
            self._send(e.status, {"detail": e.detail})
        except Exception as e:
            log.exception(f"{method} {path} failed")
            self._send(500, {"detail": f"Internal error: {type(e).__name__}"})

    def _respond(self, result):
        if isinstance(result, tuple):
            status, body, headers = result
            self._send(status, body, headers)
        else:
            self._send(200, result)

    def _send(self, status: int, body, headers: Dict[str, str] = None):
        headers = dict(headers or {})
        if isinstance(body, (dict, list)):
            data = json.dumps(body, default=str).encode()
            headers.setdefault("Content-Type", "application/json")
        else:
            data = body or b""
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", headers.get("Cache-Control", "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _static(self, raw_path: str):
        root = os.path.realpath(STATIC_DIR)
        index = os.path.join(root, "index.html")
        if not os.path.exists(index):
            html = (b"<!doctype html><meta name=viewport content='width=device-width'><title>Traqo</title>"
                    b"<body style='font-family:system-ui;padding:2rem'><h1>Traqo API is running</h1>"
                    b"<p>The PWA is not built yet (web/dist missing). API: <a href='/api/health'>/api/health</a></p>")
            return self._send(200, html, {"Content-Type": "text/html; charset=utf-8"})
        target = os.path.realpath(os.path.join(root, raw_path.lstrip("/")))
        if not target.startswith(root + os.sep) or not os.path.isfile(target):
            target = index
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        if target.endswith(".webmanifest"):
            ctype = "application/manifest+json"
        name = os.path.basename(target)
        cache = ("no-cache" if name in ("index.html", "sw.js", "manifest.webmanifest")
                 else "public, max-age=31536000, immutable" if "/assets/" in target.replace(os.sep, "/")
                 else "public, max-age=3600")
        with open(target, "rb") as f:
            data = f.read()
        self._send(200, data, {"Content-Type": ctype, "Cache-Control": cache})


def make_server(host: str, port: int) -> TraqoServer:
    auth = WebAuth.from_env()
    if not auth.enabled:
        log.warning("APP_PASSWORD not set — web login DISABLED (local use only)")
    if auth.enabled and not os.environ.get("SESSION_SECRET"):
        log.warning("SESSION_SECRET not set — logins reset on every restart")
    trust_proxy = os.environ.get("TRUST_PROXY", "1" if host in ("127.0.0.1", "localhost") else "0") == "1"
    return TraqoServer((host, port), Handler, auth, trust_proxy)


def main():
    ap = argparse.ArgumentParser(description="Traqo web API + PWA host")
    ap.add_argument("--host", default=os.environ.get("TRAQO_API_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("TRAQO_API_PORT", WEB_API_PORT)))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    srv = make_server(args.host, args.port)
    log.info(f"Traqo API on http://{args.host}:{args.port} (mode {EXECUTION_MODE}, db {DB_PATH})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
