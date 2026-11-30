"""
Traqo web-side state + Web Push notifications.

Kept in its own SQLite file (trading_config.WEB_DB_FILE) so the trading DB schema
stays untouched: login devices, push subscriptions, notification inbox, per-device
notification preferences and per-trade journal notes.

`notify()` is called from the engine (paper_trader.py) and the API. It never raises:
a broken push service must not stop trading.

VAPID keys (needed for push) come from the environment:
  VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT (mailto:you@example.com)
Generate once:  python traqo_notify.py vapid
"""

import base64
import json
import logging
import os
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from trading_config import WEB_DB_FILE

log = logging.getLogger("traqo_notify")

IST = timezone(timedelta(hours=5, minutes=30))
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# kind → (label, default on). The PWA Settings page renders one toggle per kind.
CATEGORIES: Dict[str, tuple] = {
    "trade_entered": ("Trade entered", True),
    "trade_exited": ("Trade exited (target / expiry / manual)", True),
    "sl_exit": ("Stop-loss or gap-down exit", True),
    "kill_switch": ("Kill-switch tripped", True),
    "login_needed": ("FYERS / Kite login needed", True),
    "bot_ready": ("Morning readiness check (09:00)", True),
    "run_failure": ("Missed or failed scan", True),
    "daily_summary": ("Daily summary (after 15:10 run)", True),
    "weekly_report": ("Weekly report", True),
}
URGENT = {"kill_switch", "login_needed", "run_failure", "sl_exit"}


def _now() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def db_path() -> str:
    p = os.environ.get("TRAQO_WEB_DB") or WEB_DB_FILE
    return p if os.path.isabs(p) else os.path.join(_BASE_DIR, p)


class WebStore:
    def __init__(self, path: Optional[str] = None):
        self.path = path or db_path()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY, label TEXT, created_at TEXT, last_seen TEXT,
                revoked INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS push_subs (
                endpoint TEXT PRIMARY KEY, device_id TEXT, p256dh TEXT, auth TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, title TEXT,
                body TEXT, url TEXT, pushed INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS prefs (device_id TEXT PRIMARY KEY, categories TEXT);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS journal (
                trade_id INTEGER PRIMARY KEY, note TEXT, tags TEXT, updated_at TEXT);
        """)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- devices ----
    def create_device(self, label: str) -> str:
        dev = secrets.token_urlsafe(12)
        self.conn.execute("INSERT INTO devices (id, label, created_at, last_seen) VALUES (?,?,?,?)",
                          (dev, label[:80], _now(), _now()))
        self.conn.commit()
        return dev

    def device_is_active(self, device_id: str) -> bool:
        row = self.conn.execute("SELECT revoked FROM devices WHERE id=?", (device_id,)).fetchone()
        return row is not None and not row["revoked"]

    def touch_device(self, device_id: str) -> None:
        self.conn.execute("UPDATE devices SET last_seen=? WHERE id=?", (_now(), device_id))
        self.conn.commit()

    def list_devices(self) -> List[dict]:
        rows = self.conn.execute("""
            SELECT d.id, d.label, d.created_at, d.last_seen,
                   EXISTS(SELECT 1 FROM push_subs s WHERE s.device_id=d.id) AS push_enabled
            FROM devices d WHERE d.revoked=0 ORDER BY d.last_seen DESC""").fetchall()
        return [{**dict(r), "push_enabled": bool(r["push_enabled"])} for r in rows]

    def revoke_device(self, device_id: str) -> bool:
        cur = self.conn.execute("UPDATE devices SET revoked=1 WHERE id=? AND revoked=0", (device_id,))
        self.conn.execute("DELETE FROM push_subs WHERE device_id=?", (device_id,))
        self.conn.commit()
        return cur.rowcount > 0

    # ---- push subscriptions ----
    def upsert_subscription(self, device_id: str, endpoint: str, p256dh: str, auth: str) -> None:
        self.conn.execute("""INSERT INTO push_subs (endpoint, device_id, p256dh, auth, created_at)
            VALUES (?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE SET
            device_id=excluded.device_id, p256dh=excluded.p256dh, auth=excluded.auth""",
                          (endpoint, device_id, p256dh, auth, _now()))
        self.conn.commit()

    def remove_subscription(self, endpoint: str) -> None:
        self.conn.execute("DELETE FROM push_subs WHERE endpoint=?", (endpoint,))
        self.conn.commit()

    def device_has_subscription(self, device_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM push_subs WHERE device_id=?",
                                 (device_id,)).fetchone() is not None

    def subscriptions(self, device_id: Optional[str] = None) -> List[dict]:
        sql = ("SELECT s.* FROM push_subs s LEFT JOIN devices d ON d.id=s.device_id "
               "WHERE COALESCE(d.revoked,0)=0")
        args: tuple = ()
        if device_id:
            sql += " AND s.device_id=?"
            args = (device_id,)
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ---- prefs ----
    def get_prefs(self, device_id: str) -> dict:
        row = self.conn.execute("SELECT categories FROM prefs WHERE device_id=?", (device_id,)).fetchone()
        saved = json.loads(row["categories"]) if row else {}
        return {"categories": {k: bool(saved.get(k, on)) for k, (_, on) in CATEGORIES.items()},
                "labels": {k: label for k, (label, _) in CATEGORIES.items()}}

    def set_prefs(self, device_id: str, categories: dict) -> dict:
        clean = {k: bool(v) for k, v in (categories or {}).items() if k in CATEGORIES}
        self.conn.execute("INSERT INTO prefs (device_id, categories) VALUES (?,?) "
                          "ON CONFLICT(device_id) DO UPDATE SET categories=excluded.categories",
                          (device_id, json.dumps(clean)))
        self.conn.commit()
        return self.get_prefs(device_id)

    # ---- inbox ----
    def add_notification(self, kind: str, title: str, body: str, url: str) -> int:
        cur = self.conn.execute("INSERT INTO notifications (ts, kind, title, body, url) VALUES (?,?,?,?,?)",
                                (_now(), kind, title, body, url))
        self.conn.commit()
        return cur.lastrowid

    def list_notifications(self, after: int = 0, limit: int = 100) -> List[dict]:
        rows = self.conn.execute("SELECT id, ts, kind, title, body, url FROM notifications "
                                 "WHERE id>? ORDER BY id DESC LIMIT ?", (after, limit)).fetchall()
        return [dict(r) for r in rows]

    def _meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def read_upto(self) -> int:
        return int(self._meta("read_upto", "0") or 0)

    def unread_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM notifications WHERE id>?",
                                 (self.read_upto(),)).fetchone()[0]

    def mark_read(self, upto: Optional[int] = None) -> int:
        if upto is None:
            upto = self.conn.execute("SELECT COALESCE(MAX(id),0) FROM notifications").fetchone()[0]
        self.conn.execute("INSERT INTO meta (key, value) VALUES ('read_upto', ?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(int(upto)),))
        self.conn.commit()
        return self.unread_count()

    # ---- journal ----
    def get_notes(self, trade_ids: List[int]) -> Dict[int, dict]:
        if not trade_ids:
            return {}
        q = ",".join("?" for _ in trade_ids)
        rows = self.conn.execute(f"SELECT * FROM journal WHERE trade_id IN ({q})", trade_ids).fetchall()
        return {r["trade_id"]: {"note": r["note"], "tags": json.loads(r["tags"] or "[]"),
                                "updated_at": r["updated_at"]} for r in rows}

    def set_note(self, trade_id: int, note: str, tags: List[str]) -> dict:
        tags = [str(t)[:30] for t in (tags or [])][:10]
        self.conn.execute("INSERT INTO journal (trade_id, note, tags, updated_at) VALUES (?,?,?,?) "
                          "ON CONFLICT(trade_id) DO UPDATE SET note=excluded.note, tags=excluded.tags, "
                          "updated_at=excluded.updated_at",
                          (trade_id, (note or "")[:4000], json.dumps(tags), _now()))
        self.conn.commit()
        return self.get_notes([trade_id])[trade_id]


# ─── Push ───────────────────────────────────────────────────────────────────

def _vapid() -> Optional[tuple]:
    if not os.environ.get("VAPID_PRIVATE_KEY"):
        try:
            from fyers_auth import load_dotenv
            load_dotenv()
        except Exception:
            pass
    priv, pub = os.environ.get("VAPID_PRIVATE_KEY"), os.environ.get("VAPID_PUBLIC_KEY")
    if not priv or not pub:
        return None
    return priv, pub, os.environ.get("VAPID_SUBJECT") or "mailto:admin@example.com"


def push_enabled() -> bool:
    if _vapid() is None:
        return False
    try:
        import pywebpush  # noqa: F401
        return True
    except ImportError:
        return False


def _send(store: WebStore, subs: List[dict], payload: dict) -> int:
    keys = _vapid()
    if keys is None or not subs:
        return 0
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        return 0
    priv, _, subject = keys
    delivered = 0
    for s in subs:
        try:
            webpush(subscription_info={"endpoint": s["endpoint"],
                                       "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}},
                    data=json.dumps(payload), vapid_private_key=priv,
                    vapid_claims={"sub": subject}, ttl=3600, timeout=10)
            delivered += 1
        except WebPushException as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (404, 410):
                store.remove_subscription(s["endpoint"])
            else:
                log.warning(f"[PUSH] send failed ({code}): {e}")
        except Exception as e:
            log.warning(f"[PUSH] send failed: {e}")
    return delivered


def notify(kind: str, title: str, body: str = "", url: str = "/") -> Optional[int]:
    """Store in the inbox and push to devices that have this category on. Never raises."""
    if os.environ.get("TRAQO_NOTIFY", "1") == "0":
        return None
    try:
        store = WebStore()
        try:
            nid = store.add_notification(kind, title, body, url)
            subs = [s for s in store.subscriptions()
                    if store.get_prefs(s["device_id"])["categories"].get(kind, True)]
            payload = {"id": nid, "kind": kind, "title": title, "body": body, "url": url,
                       "tag": kind, "urgent": kind in URGENT}
            if _send(store, subs, payload):
                store.conn.execute("UPDATE notifications SET pushed=1 WHERE id=?", (nid,))
                store.conn.commit()
            return nid
        finally:
            store.close()
    except Exception as e:
        log.warning(f"[NOTIFY] {kind} failed: {e}")
        return None


def notify_once(key: str, kind: str, title: str, body: str = "", url: str = "/") -> Optional[int]:
    """notify() at most once per IST day per key (e.g. kill-switch checked at every slot)."""
    if os.environ.get("TRAQO_NOTIFY", "1") == "0":
        return None
    try:
        store = WebStore()
        try:
            today = datetime.now(IST).date().isoformat()
            mk = f"once:{key}"
            if store._meta(mk) == today:
                return None
            store.conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (mk, today))
            store.conn.commit()
        finally:
            store.close()
    except Exception as e:
        log.warning(f"[NOTIFY] dedupe {key} failed: {e}")
    return notify(kind, title, body, url)


def send_test(store: WebStore, device_id: str) -> int:
    return _send(store, store.subscriptions(device_id),
                 {"kind": "test", "title": "Traqo test notification",
                  "body": "Push notifications are working.", "url": "/settings", "tag": "test"})


def generate_vapid() -> Dict[str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    raw_priv = key.private_numbers().private_value.to_bytes(32, "big")
    raw_pub = key.public_key().public_bytes(serialization.Encoding.X962,
                                            serialization.PublicFormat.UncompressedPoint)
    b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")  # noqa: E731
    return {"VAPID_PRIVATE_KEY": b64(raw_priv), "VAPID_PUBLIC_KEY": b64(raw_pub)}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "vapid":
        for k, v in generate_vapid().items():
            print(f"{k}={v}")
        print("VAPID_SUBJECT=mailto:you@example.com")
        print("# Add these three lines to .env (never commit them)")
    elif cmd == "test":
        print("inbox id:", notify("daily_summary", "Traqo test", "Notification pipeline OK"))
    else:
        print("Usage: python traqo_notify.py vapid | test")
