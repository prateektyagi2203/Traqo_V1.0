"""09:00 morning reminder: login nags repeat, ready/stopped confirmations are once per day."""
from datetime import datetime

import pytest

import morning_reminder as mr
import session_control as sc

MON = "2026-11-30"  # trading Monday
SAT = "2026-11-28"


def _at(hm, day=MON):
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=mr.IST)


@pytest.fixture
def sent(monkeypatch, tmp_path):
    out = []
    monkeypatch.setattr(sc, "stop_path", lambda: str(tmp_path / "SESSION_STOPPED"))
    monkeypatch.setattr(mr.traqo_notify, "notify", lambda kind, title, body="", url="/": out.append(("n", kind, url, body)))
    seen = set()

    def once(key, kind, title, body="", url="/"):
        if key in seen:
            return None
        seen.add(key)
        out.append(("once", kind, url, body))
        return 1
    monkeypatch.setattr(mr.traqo_notify, "notify_once", once)
    return out


def _login(monkeypatch, ok):
    monkeypatch.setattr(mr.fyers_auth, "load_token", lambda now=None: "tok" if ok else None)


def test_not_a_trading_day_is_silent(sent, monkeypatch):
    _login(monkeypatch, False)
    assert mr.run(_at("09:00", SAT)) == "none" and sent == []


def test_logged_out_nags_on_every_run_and_opens_settings(sent, monkeypatch):
    _login(monkeypatch, False)
    for hm in ("09:00", "09:02", "09:04"):
        assert mr.run(_at(hm)) == "login"
    assert [s[:3] for s in sent] == [("n", "login_needed", "/settings")] * 3


def test_logged_in_sends_ready_once_then_stays_silent(sent, monkeypatch):
    _login(monkeypatch, True)
    assert mr.run(_at("09:00")) == "ready"
    assert mr.run(_at("09:02")) == "none"
    assert len(sent) == 1 and sent[0][1:3] == ("bot_ready", "/dashboard")


def test_stopped_session_is_reported_once_with_dashboard_link(sent, monkeypatch):
    _login(monkeypatch, True)
    sc.stop("dev", _at("08:30"))
    assert mr.run(_at("09:00")) == "stopped" and mr.run(_at("09:02")) == "none"
    assert sent[0][2] == "/dashboard" and "Start session" in sent[0][3]


def test_logged_out_and_stopped_mentions_both(sent, monkeypatch):
    _login(monkeypatch, False)
    sc.stop("dev", _at("08:30"))
    assert mr.run(_at("09:00")) == "login" and "stopped" in sent[0][3]
