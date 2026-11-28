"""
Broker bridge — FYERS for market data, Zerodha Kite for order execution.

Execution is controlled by trading_config.EXECUTION_MODE:
  PAPER : no broker orders; market data still comes from FYERS (fail-closed, see market_data.py)
  LIVE  : CNC (delivery) orders are sent to Zerodha Kite

Credentials are read from environment variables only (never commit them):
  KITE_API_KEY, KITE_API_SECRET          (daily Kite login via the PWA writes KITE_TOKEN_FILE;
  KITE_ACCESS_TOKEN                       an env token, if set, overrides the file)
  FYERS data uses market_data.py + fyers_auth.py (daily `python fyers_auth.py login`)

SDKs are imported lazily so PAPER mode needs neither:
  pip install kiteconnect fyers-apiv3
"""

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import market_data as md
from trading_config import ENTRY_CUTOFF_IST, EXECUTION_MODE, KITE_TOKEN_FILE

log = logging.getLogger("broker_bridge")

_kite = None
_IST = timezone(timedelta(hours=5, minutes=30))
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ─── Kite login (token file written by the PWA callback; env var still wins) ──

def _kite_token_path() -> str:
    return KITE_TOKEN_FILE if os.path.isabs(KITE_TOKEN_FILE) else os.path.join(_BASE_DIR, KITE_TOKEN_FILE)


def _kite_last_expiry(now: Optional[datetime] = None) -> datetime:
    """Kite access tokens expire at 06:00 IST every day."""
    now = (now or datetime.now(_IST)).astimezone(_IST)
    cut = now.replace(hour=6, minute=0, second=0, microsecond=0)
    return cut if now >= cut else cut - timedelta(days=1)


def kite_token(now: Optional[datetime] = None) -> Optional[str]:
    if os.environ.get("KITE_ACCESS_TOKEN"):
        return os.environ["KITE_ACCESS_TOKEN"]
    try:
        with open(_kite_token_path(), encoding="utf-8") as f:
            data = json.load(f)
        issued = datetime.fromisoformat(data["issued_at"])
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=_IST)
        return data.get("access_token") if issued >= _kite_last_expiry(now) else None
    except (OSError, ValueError, KeyError):
        return None


def kite_status() -> dict:
    if not os.environ.get("KITE_API_KEY"):
        return {"state": "not_configured"}
    if kite_token():
        return {"state": "logged_in"}
    return {"state": "logged_out", "expires_daily": "06:00 IST"}


def kite_login_url(state: Optional[str] = None) -> str:
    """Kite echoes `redirect_params` back on the redirect, which carries our CSRF state."""
    api_key = os.environ.get("KITE_API_KEY")
    if not api_key:
        raise RuntimeError("KITE_API_KEY not set")
    url = f"https://kite.zerodha.com/connect/login?v=3&api_key={api_key}"
    if state:
        from urllib.parse import quote
        url += "&redirect_params=" + quote(f"state={state}", safe="")
    return url


def kite_exchange(request_token: str) -> None:
    """Exchange the Kite redirect's request_token for today's access token and store it."""
    api_key, secret = os.environ.get("KITE_API_KEY"), os.environ.get("KITE_API_SECRET")
    if not api_key or not secret:
        raise RuntimeError("KITE_API_KEY / KITE_API_SECRET not set")
    from kiteconnect import KiteConnect
    data = KiteConnect(api_key=api_key).generate_session(request_token, api_secret=secret)
    path = _kite_token_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"access_token": data["access_token"],
                   "issued_at": datetime.now(_IST).isoformat()}, f)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ─── Clients ────────────────────────────────────────────────────────────────

def _kite_client():
    global _kite
    if _kite is None:
        api_key = os.environ.get("KITE_API_KEY")
        token = kite_token()
        if not api_key or not token:
            raise RuntimeError("Kite not logged in today (KITE_API_KEY / access token missing)")
        from kiteconnect import KiteConnect
        _kite = KiteConnect(api_key=api_key)
        _kite.set_access_token(token)
    return _kite


def _nse_symbol(ticker: str) -> str:
    """'RELIANCE.NS' → 'RELIANCE'; legacy names mapped to current NSE symbols ('SBI.NS' → 'SBIN')."""
    return md.nse_symbol(ticker)


# ─── Market data (FYERS, fail-closed) ───────────────────────────────────────

def get_quotes(tickers: List[str]) -> Dict[str, float]:
    """Return {ticker: ltp} from FYERS, or {} if unavailable (never Yahoo)."""
    return md.get_ltp(tickers)


# ─── Execution (Zerodha Kite) ───────────────────────────────────────────────

def _past_cutoff() -> bool:
    hh, mm = (int(x) for x in ENTRY_CUTOFF_IST.split(":"))
    now = datetime.now()
    return (now.hour, now.minute) > (hh, mm)


def share_quantity(position_value: float, price: float) -> int:
    if not price or price <= 0:
        return 0
    return int(math.floor(position_value / price))


def _avg_fill(kite, order_id: str) -> Optional[float]:
    try:
        for o in reversed(kite.order_history(order_id)):
            if o.get("status") == "COMPLETE" and o.get("average_price"):
                return float(o["average_price"])
    except Exception as e:
        log.warning(f"order_history failed for {order_id}: {e}")
    return None


def place_entry_order(trade: dict) -> dict:
    """Place a CNC market BUY for a BULLISH trade. Returns {ok, order_id, qty, avg_price | error}."""
    if EXECUTION_MODE != "LIVE":
        return {"ok": True, "order_id": None, "paper": True}
    if (trade.get("direction") or "").upper() != "BULLISH":
        return {"ok": False, "error": "only BULLISH (long delivery) entries are supported live"}
    if _past_cutoff():
        return {"ok": False, "error": f"past entry cutoff {ENTRY_CUTOFF_IST} IST"}
    qty = share_quantity(trade.get("position_value") or 0, trade.get("entry_price"))
    if qty < 1:
        return {"ok": False, "error": "position value too small for one share"}
    try:
        kite = _kite_client()
        order_id = kite.place_order(
            variety=kite.VARIETY_REGULAR, exchange=kite.EXCHANGE_NSE,
            tradingsymbol=_nse_symbol(trade["ticker"]), transaction_type=kite.TRANSACTION_TYPE_BUY,
            quantity=qty, product=kite.PRODUCT_CNC, order_type=kite.ORDER_TYPE_MARKET,
            tag="traqo_btst",
        )
        log.info(f"[LIVE] BUY {trade['ticker']} x{qty} → order {order_id}")
        return {"ok": True, "order_id": str(order_id), "qty": qty, "avg_price": _avg_fill(kite, order_id)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def place_exit_order(trade: dict, reason: str) -> dict:
    """Sell the full CNC holding opened for this trade (quantity taken from the broker)."""
    if EXECUTION_MODE != "LIVE":
        return {"ok": True, "order_id": None, "paper": True}
    symbol = _nse_symbol(trade["ticker"])
    try:
        kite = _kite_client()
        qty = 0
        for h in kite.holdings():
            if h.get("tradingsymbol") == symbol:
                qty = int(h.get("quantity", 0)) + int(h.get("t1_quantity", 0))
        if qty < 1:
            for p in kite.positions().get("net", []):
                if p.get("tradingsymbol") == symbol and p.get("product") == "CNC":
                    qty = max(qty, int(p.get("quantity", 0)))
        if qty < 1:
            return {"ok": False, "error": f"no {symbol} holding found at broker"}
        order_id = kite.place_order(
            variety=kite.VARIETY_REGULAR, exchange=kite.EXCHANGE_NSE,
            tradingsymbol=symbol, transaction_type=kite.TRANSACTION_TYPE_SELL,
            quantity=qty, product=kite.PRODUCT_CNC, order_type=kite.ORDER_TYPE_MARKET,
            tag="traqo_exit",
        )
        log.info(f"[LIVE] SELL {trade['ticker']} x{qty} ({reason}) → order {order_id}")
        return {"ok": True, "order_id": str(order_id), "qty": qty, "avg_price": _avg_fill(kite, order_id)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def reconcile(open_trades: List[dict]) -> dict:
    """Compare DB LIVE open trades with Kite holdings. Broker is the source of truth."""
    if EXECUTION_MODE != "LIVE":
        return {"ok": True, "paper": True}
    kite = _kite_client()
    held = {h["tradingsymbol"] for h in kite.holdings()
            if int(h.get("quantity", 0)) + int(h.get("t1_quantity", 0)) > 0}
    held |= {p["tradingsymbol"] for p in kite.positions().get("net", [])
             if p.get("product") == "CNC" and int(p.get("quantity", 0)) > 0}
    live_db = {_nse_symbol(t["ticker"]) for t in open_trades if t.get("exec_mode") == "LIVE"}
    return {"ok": live_db <= held,
            "missing_at_broker": sorted(live_db - held),
            "untracked_at_broker": sorted(held - live_db)}
