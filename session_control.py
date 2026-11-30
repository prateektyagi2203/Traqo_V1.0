"""Manual session stop: the bot does nothing for the rest of the IST day it was stopped on.

Stdlib + config only, so the cron entry point can check it before loading the heavy engine. The marker file holds
the IST date it was written; any other date means the session has auto-resumed (no cleanup job needed)."""
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from trading_config import SESSION_STOP_FILE

IST = timezone(timedelta(hours=5, minutes=30))
_BASE = os.path.dirname(os.path.abspath(__file__))


def stop_path() -> str:
    return SESSION_STOP_FILE if os.path.isabs(SESSION_STOP_FILE) else os.path.join(_BASE, SESSION_STOP_FILE)


def read(now: Optional[datetime] = None) -> Optional[dict]:
    """The stop record if the session is stopped for `now`'s IST date, else None."""
    now = now or datetime.now(IST)
    path = stop_path()
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
        if not isinstance(rec, dict):
            rec = {}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        rec = {}
    day = rec.get("date")
    if not day:  # unreadable/odd file: fail safe to "stopped on the day it was written"
        try:
            day = datetime.fromtimestamp(os.path.getmtime(path), IST).date().isoformat()
        except OSError:
            return None
        rec["date"] = day
    return rec if day == now.astimezone(IST).date().isoformat() else None


def is_stopped(now: Optional[datetime] = None) -> bool:
    return read(now) is not None


def stop(by: str = "", now: Optional[datetime] = None) -> dict:
    now = (now or datetime.now(IST)).astimezone(IST)
    rec = {"date": now.date().isoformat(), "stopped_at": now.isoformat(timespec="seconds"), "by": by}
    path = stop_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f)
    os.replace(tmp, path)
    return rec


def clear() -> bool:
    try:
        os.remove(stop_path())
        return True
    except FileNotFoundError:
        return False
