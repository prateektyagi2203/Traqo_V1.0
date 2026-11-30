"""
Market data — FYERS-backed, yfinance-compatible, fail-closed.

`download(ticker, start=None, end=None, period=None, interval="1d")` returns the same
shape callers already expect from `yf.download(..., multi_level_index=False)`:
columns Open/High/Low/Close/Volume, a tz-naive DatetimeIndex for daily bars and an
Asia/Kolkata DatetimeIndex for intraday bars, `end` exclusive.

Budget (FYERS Standard plan: 5/s, 50/min, 5,000/day):
  * Completed daily candles are fetched once per symbol per day and cached on disk.
  * Today's (partial) daily bar comes from batched quotes — call `prefetch_quotes(tickers)`
    before a scan so 260 symbols cost ~6 requests instead of 260.
  * A cross-process SQLite limiter keeps every process under FYERS_MAX_REQ_PER_* limits.

Fail-closed: Indian tickers are never silently served from Yahoo. If FYERS is not
logged in, rate-limited or erroring, `download()` returns an empty DataFrame, logs an
error and records the reason in market_cache/fyers_status.json (read by `ready()`).
Non-Indian tickers (global indices, commodities) still use yfinance — sentiment only.
Set trading_config.DATA_BROKER = "yahoo" (or env TRAQO_DATA_BROKER=yahoo) for dev only.
"""

import json
import logging
import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd

from trading_config import (
    DATA_BROKER,
    FYERS_MAX_REQ_PER_DAY,
    FYERS_MAX_REQ_PER_MIN,
    FYERS_MAX_REQ_PER_SEC,
    FYERS_QUOTE_TTL_SEC,
    MARKET_CACHE_DIR,
)

log = logging.getLogger("market_data")

IST = timezone(timedelta(hours=5, minutes=30))
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_CACHE_DIR = MARKET_CACHE_DIR if os.path.isabs(MARKET_CACHE_DIR) else os.path.join(_BASE_DIR, MARKET_CACHE_DIR)
_DAILY_DIR = os.path.join(_CACHE_DIR, "daily")
_STATUS_FILE = os.path.join(_CACHE_DIR, "fyers_status.json")
_RATE_DB = os.path.join(_CACHE_DIR, "fyers_rate.db")

_DEFAULT_LOOKBACK_DAYS = 365            # one history request covers every engine caller
_MAX_DAILY_SPAN = 365                   # FYERS daily history: ≤366 days per request
_MAX_INTRADAY_SPAN = 99                 # FYERS intraday history: ≤100 days per request
_AUTH_ERROR_CODES = {-8, -15, -16, -17}
_COLS = ["Open", "High", "Low", "Close", "Volume"]

# Yahoo-style index tickers → FYERS symbols (verified against NSE_CM_sym_master.json)
_INDEX_TO_FYERS = {
    "^NSEI": "NSE:NIFTY50-INDEX",
    "^NSEBANK": "NSE:NIFTYBANK-INDEX",
    "^CNXIT": "NSE:NIFTYIT-INDEX",
    "^CNXPHARMA": "NSE:NIFTYPHARMA-INDEX",
    "^CNXAUTO": "NSE:NIFTYAUTO-INDEX",
    "^CNXMETAL": "NSE:NIFTYMETAL-INDEX",
    "^CNXFMCG": "NSE:NIFTYFMCG-INDEX",
    "^CNXENERGY": "NSE:NIFTYENERGY-INDEX",
    "^CNXINFRA": "NSE:NIFTYINFRA-INDEX",
    "^CNXMEDIA": "NSE:NIFTYMEDIA-INDEX",
    "^CNXPSUBANK": "NSE:NIFTYPSUBANK-INDEX",
    "^CNXREALTY": "NSE:NIFTYREALTY-INDEX",
    "^INDIAVIX": "NSE:INDIAVIX-INDEX",
}

# Internal/Yahoo base symbol → current NSE trading symbol (renames, demergers, legacy names)
_NSE_ALIAS = {
    "SBI": "SBIN",
    "INFOSYS": "INFY",
    "INDIANHOTELS": "INDHOTEL",
    "LTIM": "LTM",                  # LTIMindtree renamed
    "TATAMOTORS": "TMPV",           # Tata Motors demerger → passenger vehicles entity
    "ICICIPRULI": "ICICILIFE",      # ICICI Prudential Life renamed
}

# Not tradeable in the NSE EQ series on FYERS (delisted / BZ-series) — always skipped
_UNAVAILABLE = {"GUJGASLTD", "RAJESHEXPO"}


class DataUnavailable(RuntimeError):
    pass


# ─── Symbols ────────────────────────────────────────────────────────────────

def _broker() -> str:
    return (os.environ.get("TRAQO_DATA_BROKER") or DATA_BROKER or "fyers").lower()


def nse_symbol(ticker: str) -> str:
    """'SBI.NS' → 'SBIN' (current NSE trading symbol, also valid for Kite)."""
    base = ticker.replace(".NS", "").replace(".BO", "").upper()
    return _NSE_ALIAS.get(base, base)


def is_indian(ticker: str) -> bool:
    t = ticker.upper()
    return t.endswith(".NS") or t.endswith(".BO") or t in _INDEX_TO_FYERS


def fyers_symbol(ticker: str) -> Optional[str]:
    t = ticker.upper()
    if t in _INDEX_TO_FYERS:
        return _INDEX_TO_FYERS[t]
    if not (t.endswith(".NS") or t.endswith(".BO")):
        return None
    sym = nse_symbol(t)
    if sym in _UNAVAILABLE:
        return None
    return f"{'BSE' if t.endswith('.BO') else 'NSE'}:{sym}-EQ"


# ─── Status ─────────────────────────────────────────────────────────────────

_fail_reason: Optional[str] = None
_logged_once: set = set()


def _write_status(ok: bool, reason: str = "") -> None:
    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        tmp = _STATUS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ok": ok, "reason": reason, "at": datetime.now(IST).isoformat()}, f)
        os.replace(tmp, _STATUS_FILE)
    except OSError:
        pass


def _fail(reason: str, sticky: bool) -> None:
    global _fail_reason
    if sticky:
        _fail_reason = reason
    if reason not in _logged_once:
        _logged_once.add(reason)
        log.error(f"[DATA] FYERS unavailable — failing closed: {reason}")
    _write_status(False, reason)


def ready() -> Tuple[bool, str]:
    """(ok, reason). Engine entry points must not trade when ok is False."""
    if _broker() == "yahoo":
        return True, "yahoo (dev override)"
    if _fail_reason:
        return False, _fail_reason
    try:
        import fyers_apiv3  # noqa: F401
    except ImportError:
        return False, "fyers-apiv3 not installed (pip install fyers-apiv3)"
    from fyers_auth import load_token
    if not load_token():
        return False, "FYERS token missing or expired (06:30 IST) — run: python fyers_auth.py login"
    return True, "fyers"


def status() -> dict:
    ok, reason = ready()
    last = {}
    if os.path.exists(_STATUS_FILE):
        try:
            with open(_STATUS_FILE, encoding="utf-8") as f:
                last = json.load(f)
        except (OSError, ValueError):
            pass
    return {"ok": ok, "reason": reason, "last_event": last, "calls_today": calls_today()}


# ─── Rate limiter (cross-process) ───────────────────────────────────────────

def _rate_con() -> sqlite3.Connection:
    os.makedirs(_CACHE_DIR, exist_ok=True)
    con = sqlite3.connect(_RATE_DB, timeout=30, isolation_level=None)
    con.execute("CREATE TABLE IF NOT EXISTS calls (ts REAL NOT NULL, day TEXT NOT NULL)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_calls_ts ON calls(ts)")
    return con


def calls_today() -> int:
    try:
        con = _rate_con()
        try:
            return con.execute("SELECT COUNT(*) FROM calls WHERE day=?",
                               (datetime.now(IST).date().isoformat(),)).fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return -1


def _acquire() -> None:
    while True:
        con = _rate_con()
        try:
            con.execute("BEGIN IMMEDIATE")
            now = time.time()
            today = datetime.now(IST).date().isoformat()
            con.execute("DELETE FROM calls WHERE ts < ?", (now - 2 * 86400,))
            if con.execute("SELECT COUNT(*) FROM calls WHERE day=?", (today,)).fetchone()[0] >= FYERS_MAX_REQ_PER_DAY:
                con.execute("COMMIT")
                raise DataUnavailable(f"daily FYERS request budget ({FYERS_MAX_REQ_PER_DAY}) exhausted")
            in_sec = con.execute("SELECT COUNT(*), MIN(ts) FROM calls WHERE ts > ?", (now - 1,)).fetchone()
            in_min = con.execute("SELECT COUNT(*), MIN(ts) FROM calls WHERE ts > ?", (now - 60,)).fetchone()
            if in_sec[0] < FYERS_MAX_REQ_PER_SEC and in_min[0] < FYERS_MAX_REQ_PER_MIN:
                con.execute("INSERT INTO calls (ts, day) VALUES (?, ?)", (now, today))
                con.execute("COMMIT")
                return
            con.execute("COMMIT")
            wait = (in_min[1] + 60 - now) if in_min[0] >= FYERS_MAX_REQ_PER_MIN else (in_sec[1] + 1 - now)
        finally:
            con.close()
        time.sleep(max(wait, 0.05) + 0.02)


# ─── FYERS client ───────────────────────────────────────────────────────────

_client = None
_client_token: Optional[str] = None


def _get_client():
    global _client, _client_token
    if _fail_reason:
        raise DataUnavailable(_fail_reason)
    ok, reason = ready()
    if not ok:
        _fail(reason, sticky=True)
        raise DataUnavailable(reason)
    from fyers_auth import credentials, load_token
    token = load_token()
    if _client is None or token != _client_token:
        from fyers_apiv3 import fyersModel
        os.makedirs(_CACHE_DIR, exist_ok=True)
        _client = fyersModel.FyersModel(client_id=credentials()["app_id"], token=token,
                                        is_async=False, log_path=_CACHE_DIR)
        _client_token = token
    return _client


def _call(method: str, payload: dict) -> dict:
    """Rate-limited FYERS call. Raises DataUnavailable on auth/limit/API errors."""
    for attempt in range(2):
        client = _get_client()
        _acquire()
        try:
            resp = getattr(client, method)(data=payload)
        except Exception as e:
            raise DataUnavailable(f"FYERS {method} error: {e}")
        if not isinstance(resp, dict):
            raise DataUnavailable(f"FYERS {method} returned {type(resp).__name__}")
        if resp.get("s") in ("ok", "no_data"):
            return resp
        code = resp.get("code")
        msg = resp.get("message", "")
        if code in _AUTH_ERROR_CODES:
            reason = f"FYERS token rejected (code {code}: {msg}) — run: python fyers_auth.py login"
            _fail(reason, sticky=True)
            raise DataUnavailable(reason)
        if code == 429 or code == -429 or "limit" in str(msg).lower():
            if attempt == 0:
                log.warning(f"[DATA] FYERS rate limit hit ({msg}) — backing off 65s")
                time.sleep(65)
                continue
            _fail(f"FYERS rate limit: {msg}", sticky=True)
        raise DataUnavailable(f"FYERS {method} failed (code {code}): {msg}")
    raise DataUnavailable(f"FYERS {method} failed")


# ─── Quotes (today's bar) ───────────────────────────────────────────────────

_quotes: Dict[str, Tuple[float, dict]] = {}


def prefetch_quotes(tickers: Iterable[str]) -> int:
    """Batch-fetch quotes (50 symbols/request) so per-ticker downloads reuse them."""
    if _broker() == "yahoo":
        return 0
    now = time.time()
    syms = []
    for t in tickers:
        fs = fyers_symbol(t)
        if fs and (fs not in _quotes or now - _quotes[fs][0] > FYERS_QUOTE_TTL_SEC):
            syms.append(fs)
    syms = list(dict.fromkeys(syms))
    got = 0
    try:
        for i in range(0, len(syms), 50):
            resp = _call("quotes", {"symbols": ",".join(syms[i:i + 50])})
            got += _store_quotes(resp)
    except DataUnavailable as e:
        _fail(str(e), sticky=False)
    return got


def _store_quotes(resp: dict) -> int:
    n = 0
    now = time.time()
    for item in resp.get("d", []) or []:
        v = item.get("v") or {}
        sym = item.get("n") or v.get("symbol")
        if item.get("s") == "ok" and sym and v.get("lp"):
            _quotes[sym] = (now, v)
            n += 1
    return n


def _quote(fsym: str) -> Optional[dict]:
    hit = _quotes.get(fsym)
    if hit and time.time() - hit[0] <= FYERS_QUOTE_TTL_SEC:
        return hit[1]
    _store_quotes(_call("quotes", {"symbols": fsym}))
    hit = _quotes.get(fsym)
    return hit[1] if hit else None


def get_ltp(tickers: Iterable[str]) -> Dict[str, float]:
    """{ticker: last traded price} for Indian tickers (batched)."""
    tickers = list(tickers)
    prefetch_quotes(tickers)
    out = {}
    for t in tickers:
        fs = fyers_symbol(t)
        hit = _quotes.get(fs) if fs else None
        if hit and hit[1].get("lp"):
            out[t] = float(hit[1]["lp"])
    return out


def fresh_quotes(tickers: Iterable[str]) -> Dict[str, dict]:
    """Uncached {ticker: {lp, open, prev_close, tt}} for the exit watcher (ignores FYERS_QUOTE_TTL_SEC).

    Raises DataUnavailable. A sticky failure from an earlier call is cleared first so a
    fresh login is picked up by a long-running process; a failed call re-arms it.
    """
    global _fail_reason
    _fail_reason = None
    by_sym: Dict[str, List[str]] = {}
    for t in tickers:
        fs = fyers_symbol(t)
        if fs:
            by_sym.setdefault(fs, []).append(t)
    syms = list(by_sym)
    out: Dict[str, dict] = {}
    for i in range(0, len(syms), 50):
        resp = _call("quotes", {"symbols": ",".join(syms[i:i + 50])})
        _store_quotes(resp)
        for item in resp.get("d", []) or []:
            v = item.get("v") or {}
            sym = item.get("n") or v.get("symbol")
            if item.get("s") == "ok" and sym in by_sym and v.get("lp"):
                q = {"lp": float(v["lp"]), "open": v.get("open_price"),
                     "prev_close": v.get("prev_close_price"), "tt": v.get("tt")}
                for t in by_sym[sym]:
                    out[t] = q
    _logged_once.clear()
    if os.path.exists(_STATUS_FILE):
        try:
            with open(_STATUS_FILE, encoding="utf-8") as f:
                failed = json.load(f).get("ok") is False
        except (OSError, ValueError):
            failed = False
        if failed:
            _write_status(True)
    return out


def _today_bar(fsym: str) -> Optional[Tuple[date, float, float, float, float, float]]:
    now = datetime.now(IST)
    if now.weekday() >= 5 or (now.hour, now.minute) < (9, 15):
        return None
    v = _quote(fsym)
    if not v:
        return None
    tt = v.get("tt")
    try:
        if tt and datetime.fromtimestamp(int(float(tt)), IST).date() != now.date():
            return None  # holiday: the quote is from the previous session
    except (TypeError, ValueError, OSError):
        pass
    o, h, l, c = (v.get("open_price"), v.get("high_price"), v.get("low_price"), v.get("lp"))
    if not all(x and float(x) > 0 for x in (o, h, l, c)):
        return None
    return (now.date(), float(o), float(h), float(l), float(c), float(v.get("volume") or 0))


# ─── Daily history with disk cache ──────────────────────────────────────────

def _cache_path(fsym: str) -> str:
    return os.path.join(_DAILY_DIR, re.sub(r"[^A-Za-z0-9_-]", "_", fsym) + ".json")


def _fetch_daily(fsym: str, a: date, b: date) -> List[list]:
    rows: List[list] = []
    cur = a
    while cur <= b:
        stop = min(b, cur + timedelta(days=_MAX_DAILY_SPAN))
        resp = _call("history", {"symbol": fsym, "resolution": "D", "date_format": "1",
                                 "range_from": cur.isoformat(), "range_to": stop.isoformat(),
                                 "cont_flag": "1"})
        for ep, o, h, l, c, v in resp.get("candles", []) or []:
            rows.append([datetime.fromtimestamp(int(ep), IST).date().isoformat(), o, h, l, c, v])
        cur = stop + timedelta(days=1)
    return rows


def _daily_completed(fsym: str, start: date) -> List[list]:
    """Completed daily candles from `start` through yesterday (IST), cached per day."""
    yesterday = datetime.now(IST).date() - timedelta(days=1)
    path = _cache_path(fsym)
    cache = None
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                cache = json.load(f)
        except (OSError, ValueError):
            cache = None

    if cache and cache["from"] <= start.isoformat():
        through = date.fromisoformat(cache["through"])
        if through < yesterday:
            new = _fetch_daily(fsym, through + timedelta(days=1), yesterday)
            seen = {r[0] for r in cache["candles"]}
            cache["candles"] += [r for r in new if r[0] not in seen]
            cache["through"] = yesterday.isoformat()
            _save_cache(path, cache)
    else:
        frm = min(start, yesterday - timedelta(days=_DEFAULT_LOOKBACK_DAYS))
        cache = {"from": frm.isoformat(), "through": yesterday.isoformat(),
                 "candles": _fetch_daily(fsym, frm, yesterday)}
        _save_cache(path, cache)
    s = start.isoformat()
    return [r for r in cache["candles"] if r[0] >= s]


def _save_cache(path: str, cache: dict) -> None:
    os.makedirs(_DAILY_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, separators=(",", ":"))
    os.replace(tmp, path)


# ─── yfinance-compatible download ───────────────────────────────────────────

def _to_date(x) -> Optional[date]:
    if x is None:
        return None
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    return pd.Timestamp(x).date()


def _to_ist_dt(x) -> Optional[datetime]:
    if x is None:
        return None
    ts = pd.Timestamp(x)
    if ts.tzinfo is None:
        return ts.to_pydatetime().replace(tzinfo=IST)
    return ts.to_pydatetime().astimezone(IST)


def _parse_period(period: str) -> Tuple[int, str]:
    m = re.fullmatch(r"(\d+)\s*(d|wk|mo|y)", str(period).strip().lower())
    if not m:
        raise ValueError(f"unsupported period {period!r}")
    return int(m.group(1)), m.group(2)


def _empty(intraday: bool = False) -> pd.DataFrame:
    idx = pd.DatetimeIndex([], name="Datetime" if intraday else "Date")
    if intraday:
        idx = idx.tz_localize("Asia/Kolkata")
    return pd.DataFrame(columns=_COLS, index=idx, dtype=float)


def _frame(rows: List[list]) -> pd.DataFrame:
    if not rows:
        return _empty()
    df = pd.DataFrame(rows, columns=["Date"] + _COLS)
    df["Date"] = pd.to_datetime(df["Date"])
    df = df.drop_duplicates("Date", keep="last").set_index("Date").sort_index()
    return df.astype(float)


def _yahoo_download(ticker, **kwargs) -> pd.DataFrame:
    import yfinance as yf
    kwargs.setdefault("progress", False)
    kwargs.setdefault("multi_level_index", False)
    return yf.download(ticker, **kwargs)


def download(ticker: str, start=None, end=None, period: Optional[str] = None,
             interval: str = "1d", **kwargs) -> pd.DataFrame:
    """Drop-in for `yf.download(ticker, ..., multi_level_index=False)` on a single ticker."""
    if _broker() == "yahoo" or not is_indian(ticker):
        return _yahoo_download(ticker, start=start, end=end, period=period, interval=interval, **kwargs)
    fsym = fyers_symbol(ticker)
    intraday = interval not in ("1d", "1D", "D")
    if fsym is None:
        key = f"unmapped:{ticker}"
        if key not in _logged_once:
            _logged_once.add(key)
            log.warning(f"[DATA] {ticker} has no FYERS EQ symbol — skipped")
        return _empty(intraday)
    try:
        if intraday:
            return _download_intraday(fsym, start, end, period, interval)
        return _download_daily(fsym, start, end, period)
    except DataUnavailable as e:
        _fail(str(e), sticky=False)
        return _empty(intraday)


def _download_daily(fsym: str, start, end, period) -> pd.DataFrame:
    today = datetime.now(IST).date()
    tail = None
    if period:
        n, unit = _parse_period(period)
        days = {"d": n * 2 + 7, "wk": n * 7 + 3, "mo": n * 31, "y": n * 366}[unit]
        s, e = today - timedelta(days=days), today + timedelta(days=1)
        if unit == "d":
            tail = n
    else:
        s = _to_date(start) or today - timedelta(days=_DEFAULT_LOOKBACK_DAYS)
        e = _to_date(end) or today + timedelta(days=1)

    rows = _daily_completed(fsym, s) if s < today else []
    if e > today:
        bar = _today_bar(fsym)
        if bar:
            rows = rows + [[bar[0].isoformat(), *bar[1:]]]
    s_iso, e_iso = s.isoformat(), e.isoformat()
    df = _frame([r for r in rows if s_iso <= r[0] < e_iso])
    return df.tail(tail) if tail else df


_INTRADAY_RES = {"1m": "1", "2m": "2", "3m": "3", "5m": "5", "10m": "10", "15m": "15",
                 "30m": "30", "60m": "60", "1h": "60", "90m": None}


def _download_intraday(fsym: str, start, end, period, interval) -> pd.DataFrame:
    res = _INTRADAY_RES.get(interval)
    if not res:
        raise ValueError(f"unsupported interval {interval!r}")
    now = datetime.now(IST)
    keep_days = None
    if period:
        n, unit = _parse_period(period)
        if unit != "d":
            raise ValueError(f"unsupported intraday period {period!r}")
        frm = (now - timedelta(days=0 if n == 1 else n * 2 + 7)).replace(hour=0, minute=0, second=0, microsecond=0)
        to = now
        keep_days = n
    else:
        frm = _to_ist_dt(start) or now.replace(hour=0, minute=0, second=0, microsecond=0)
        to = min(_to_ist_dt(end) or now, now)
    if to <= frm:
        return _empty(True)

    candles = []
    cur = frm
    while cur < to:
        stop = min(to, cur + timedelta(days=_MAX_INTRADAY_SPAN))
        resp = _call("history", {"symbol": fsym, "resolution": res, "date_format": "0",
                                 "range_from": str(int(cur.timestamp())),
                                 "range_to": str(int(stop.timestamp())), "cont_flag": "1"})
        candles += resp.get("candles", []) or []
        cur = stop
    if not candles:
        return _empty(True)
    df = pd.DataFrame(candles, columns=["ts"] + _COLS)
    idx = pd.to_datetime(df["ts"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    df = df.drop(columns="ts").set_index(pd.DatetimeIndex(idx, name="Datetime")).astype(float)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[(df.index >= pd.Timestamp(frm)) & (df.index < pd.Timestamp(to))]
    if keep_days:
        days = sorted(set(df.index.date))[-keep_days:]
        df = df[pd.Index(df.index.date).isin(days)]
    return df


def warm_daily(tickers: Iterable[str]) -> dict:
    """Pre-fetch completed daily history for all tickers (run at 09:20 so scans hit cache)."""
    done = skipped = failed = 0
    start = datetime.now(IST).date() - timedelta(days=_DEFAULT_LOOKBACK_DAYS)
    for t in tickers:
        fs = fyers_symbol(t) if is_indian(t) else None
        if not fs:
            skipped += 1
            continue
        try:
            _daily_completed(fs, start)
            done += 1
        except DataUnavailable as e:
            _fail(str(e), sticky=False)
            failed += 1
            if _fail_reason:
                break
    return {"warmed": done, "skipped": skipped, "failed": failed, "calls_today": calls_today()}


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if len(sys.argv) > 1 and sys.argv[1] == "status":
        print(json.dumps(status(), indent=2))
    elif len(sys.argv) > 1 and sys.argv[1] == "warm":
        from paper_trader import SCAN_TICKERS
        print(json.dumps(warm_daily(["^NSEI", *SCAN_TICKERS])))
    elif len(sys.argv) > 2 and sys.argv[1] == "test":
        print(download(sys.argv[2], period="10d").tail(10))
    else:
        print("usage: python market_data.py status | warm | test <TICKER.NS>")
