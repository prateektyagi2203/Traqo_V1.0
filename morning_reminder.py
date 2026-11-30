"""09:00-09:18 IST morning check (cron, every 2 min): nudge the user to log in to FYERS and start the bot.

Light on purpose (no pandas / engine). Not logged in -> a login push on every run until the token exists.
Logged in -> one 'ready' (or 'session stopped') push per day, then silence."""
import logging
import sys
from datetime import datetime, timedelta, timezone

import fyers_auth
import session_control
import traqo_notify
from trading_config import is_trading_day

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("morning_reminder")


def run(now: datetime = None) -> str:
    """Returns what was sent: login | stopped | ready | none (for logs and tests)."""
    now = (now or datetime.now(IST)).astimezone(IST)
    if not is_trading_day(now.date()):
        return "none"
    stopped = session_control.is_stopped(now)
    if fyers_auth.load_token(now) is None:
        body = "FYERS token expired at 06:30. Tap to log in so the 09:20 run can use live data."
        if stopped:
            body += " The session is also stopped — press Start session on the Dashboard after logging in."
        traqo_notify.notify("login_needed", "🔑 FYERS login needed — tap to log in", body, "/settings")
        return "login"
    if stopped:
        sent = traqo_notify.notify_once("morning_stopped", "bot_ready", "⏹ Traqo session is stopped",
                                        "FYERS is logged in, but the bot is off. Tap to open the Dashboard and press Start session.",
                                        "/dashboard")
        return "stopped" if sent else "none"
    sent = traqo_notify.notify_once("morning_ready", "bot_ready", "✅ Traqo ready for 09:20",
                                    "FYERS is logged in and the session is running.", "/dashboard")
    return "ready" if sent else "none"


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    log.info("[MORNING] %s", run())
    sys.exit(0)
