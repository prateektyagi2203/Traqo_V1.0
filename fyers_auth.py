"""
FYERS login + token store (data only — this module never places orders).

FYERS access tokens expire daily at 06:30 IST, so log in once each trading morning:

    python fyers_auth.py login     # opens the FYERS login page, captures the redirect, stores the token
    python fyers_auth.py status    # prints whether today's token is valid

Credentials come from environment variables (a local `.env` file is read if present):
    FYERS_APP_ID        (alias FYERS_CLIENT_ID)        e.g. XXXXXXXXXX-100
    FYERS_SECRET_KEY    (alias FYERS_SECRET_ID)
    FYERS_REDIRECT_URI  (default http://127.0.0.1:8000/)
The token is written to trading_config.FYERS_TOKEN_FILE (gitignored), never to the repo.
"""

import json
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qs, urlparse

from trading_config import FYERS_TOKEN_FILE

IST = timezone(timedelta(hours=5, minutes=30))
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_REDIRECT = "http://127.0.0.1:8000/"


def load_dotenv(path: Optional[str] = None) -> None:
    """Minimal KEY=VALUE .env reader; never overrides variables already set."""
    path = path or os.path.join(_BASE_DIR, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            value = value.split(" #")[0].strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)


def _env(*names: str, default: Optional[str] = None) -> Optional[str]:
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return default


def credentials() -> dict:
    load_dotenv()
    creds = {
        "app_id": _env("FYERS_APP_ID", "FYERS_CLIENT_ID"),
        "secret_key": _env("FYERS_SECRET_KEY", "FYERS_SECRET_ID", "FYERS_SECRET"),
        "redirect_uri": _env("FYERS_REDIRECT_URI", "FYERS_REDIRECT_URL", default=_DEFAULT_REDIRECT),
    }
    missing = [k for k in ("app_id", "secret_key") if not creds[k]]
    if missing:
        raise RuntimeError(f"FYERS credentials missing from environment/.env: {missing}")
    return creds


def _token_path() -> str:
    return FYERS_TOKEN_FILE if os.path.isabs(FYERS_TOKEN_FILE) else os.path.join(_BASE_DIR, FYERS_TOKEN_FILE)


def last_expiry(now: Optional[datetime] = None) -> datetime:
    """Most recent 06:30 IST — tokens issued before this instant are expired."""
    now = (now or datetime.now(IST)).astimezone(IST)
    cut = now.replace(hour=6, minute=30, second=0, microsecond=0)
    return cut if now >= cut else cut - timedelta(days=1)


def save_token(access_token: str, issued_at: Optional[datetime] = None) -> None:
    path = _token_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"access_token": access_token,
                   "issued_at": (issued_at or datetime.now(IST)).isoformat()}, f)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_token(now: Optional[datetime] = None) -> Optional[str]:
    """Today's access token, or None if absent / issued before the last 06:30 IST expiry."""
    path = _token_path()
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        issued = datetime.fromisoformat(data["issued_at"])
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=IST)
        if issued < last_expiry(now):
            return None
        return data.get("access_token") or None
    except (OSError, ValueError, KeyError):
        return None


def status() -> dict:
    tok = load_token()
    if tok:
        with open(_token_path(), encoding="utf-8") as f:
            issued = json.load(f).get("issued_at")
        return {"state": "logged_in", "issued_at": issued}
    return {"state": "logged_out", "expires_daily": "06:30 IST"}


def _session(creds: dict, state: str):
    from fyers_apiv3 import fyersModel
    return fyersModel.SessionModel(
        client_id=creds["app_id"], secret_key=creds["secret_key"],
        redirect_uri=creds["redirect_uri"], response_type="code",
        grant_type="authorization_code", state=state,
    )


def login_url(state: str) -> str:
    return _session(credentials(), state).generate_authcode()


def exchange_code(auth_code: str) -> str:
    """Exchange the redirect's auth_code for today's access token and store it."""
    sess = _session(credentials(), "x")
    sess.set_token(auth_code)
    resp = sess.generate_token()
    token = resp.get("access_token") if isinstance(resp, dict) else None
    if not token:
        msg = resp.get("message", resp) if isinstance(resp, dict) else resp
        raise RuntimeError(f"FYERS token exchange failed: {msg}")
    save_token(token)
    return token


def _extract_code(url_or_code: str, expected_state: Optional[str]) -> str:
    text = url_or_code.strip()
    if "auth_code=" not in text:
        return text
    qs = parse_qs(urlparse(text).query)
    if expected_state and qs.get("state", [None])[0] not in (None, expected_state):
        raise RuntimeError("State mismatch on FYERS redirect — retry login")
    return qs["auth_code"][0]


def _capture_redirect(redirect_uri: str, timeout: int = 180) -> Optional[str]:
    """Listen once on a localhost redirect URI and return the full redirected URL."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    u = urlparse(redirect_uri)
    if u.hostname not in ("127.0.0.1", "localhost"):
        return None
    captured = {}

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            captured["url"] = redirect_uri.rstrip("/") + self.path
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Traqo: FYERS login received. You can close this tab.")

        def log_message(self, *a):
            pass

    try:
        srv = HTTPServer((u.hostname, u.port or 80), _H)
    except OSError:
        return None
    srv.timeout = timeout
    srv.handle_request()
    srv.server_close()
    return captured.get("url")


def cli_login() -> None:
    import webbrowser
    creds = credentials()
    state = secrets.token_urlsafe(12)
    url = login_url(state)
    print(f"Open this URL and log in to FYERS:\n  {url}\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    redirected = _capture_redirect(creds["redirect_uri"])
    if not redirected:
        redirected = input("Paste the full redirected URL (or the auth_code): ")
    exchange_code(_extract_code(redirected, state))
    print(f"FYERS token stored → {_token_path()}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "login":
        cli_login()
    elif cmd == "status":
        print(json.dumps(status()))
    else:
        print(__doc__)
