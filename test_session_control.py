"""Manual Stop/Start session: date-scoped stop file, API views, cron guard and exit-watch gating."""
import os
import sqlite3
import subprocess
import sys
from datetime import datetime

import pytest

import session_control as sc
import traqo_api as api

DAY = "2026-11-30"  # a Monday
BASE = os.path.dirname(os.path.abspath(__file__))


def _at(hm, day=DAY):
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=api.IST)


@pytest.fixture(autouse=True)
def _stop_file(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "stop_path", lambda: str(tmp_path / "SESSION_STOPPED"))
    monkeypatch.setattr(api, "_engine_busy", lambda: False)
    monkeypatch.setattr(api.md, "ready", lambda: (True, "fyers"))
    monkeypatch.setattr(api.prod, "kill_switch_status", lambda conn: {"tripped": False, "reasons": []})
    return tmp_path


def _conn(runs=()):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE slot_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_date TEXT, slot TEXT, "
              "started_at TEXT, finished_at TEXT, status TEXT, detail TEXT)")
    c.execute("CREATE TABLE signal_log (id INTEGER PRIMARY KEY, scan_date TEXT, scan_time TEXT, status TEXT)")
    c.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, entry_date TEXT, entry_scan_time TEXT, exec_mode TEXT)")
    for slot, status in runs:
        c.execute("INSERT INTO slot_runs (run_date, slot, status) VALUES (?,?,?)", (DAY, slot, status))
    return c


def test_stop_is_effective_only_on_its_own_ist_day():
    assert not sc.is_stopped(_at("10:00"))
    sc.stop("dev", _at("10:00"))
    assert sc.is_stopped(_at("23:59"))
    assert not sc.is_stopped(_at("09:20", day="2026-12-01"))  # auto-resumes next day, no cleanup needed


def test_clear_resumes_and_is_idempotent():
    sc.stop("dev", _at("10:00"))
    assert sc.clear() is True and not sc.is_stopped(_at("10:05"))
    assert sc.clear() is False


def test_corrupt_file_is_treated_as_stopped_today(_stop_file):
    (_stop_file / "SESSION_STOPPED").write_text("{not json")
    assert sc.is_stopped()  # falls back to the file's mtime date (today)


def test_catch_up_is_blocked_while_stopped():
    sc.stop("dev", _at("13:00"))
    r = api.catch_up_status(_conn([("09:20", "ok")]), _at("13:10"))
    assert not r["eligible"] and "stopped" in r["reason"].lower()


def test_include_due_accepts_a_slot_cron_skipped_while_stopped():
    conn = _conn([("09:20", "ok")])
    assert not api.catch_up_status(conn, _at("12:46"))["eligible"]  # inside grace: normally "due"
    r = api.catch_up_status(conn, _at("12:46"), include_due=True)
    assert r["eligible"] and r["slot"] == "12:45"


def test_apply_session_stop_only_marks_slots_after_the_stop():
    rec = sc.stop("dev", _at("13:00"))
    day = _at("13:00").date()
    assert api.apply_session_stop("missed", "13:45", day, rec) == "stopped"
    assert api.apply_session_stop("pending", "14:45", day, rec) == "stopped"
    assert api.apply_session_stop("missed", "12:45", day, rec) == "missed"  # missed before the stop
    assert api.apply_session_stop("done", "13:45", day, rec) == "done"
    assert api.apply_session_stop("missed", "13:45", day, None) == "missed"


def test_slot_clock_reports_stopped():
    sc.stop("dev", _at("13:00"))
    c = api.slot_clock(_conn([("09:20", "ok")]), _at("13:30"), local_now=datetime(2026, 11, 30, 13, 30))
    assert c["mode"] == "stopped" and c["stopped_at"]


def test_cron_entry_point_exits_before_loading_the_engine(_stop_file):
    # The subprocess reads the real stop path, so point it at a temp copy of the config via the repo file.
    real = os.path.join(BASE, "paper_trades", "SESSION_STOPPED")
    if os.path.exists(real):
        pytest.skip("a real SESSION_STOPPED file exists")
    os.makedirs(os.path.dirname(real), exist_ok=True)
    sc.stop_path = lambda: real  # noqa: E731 (fixture restores via monkeypatch)
    try:
        sc.stop("test")
        r = subprocess.run([sys.executable, "paper_trader.py", "slot", "12:45"], cwd=BASE,
                           capture_output=True, text=True, timeout=60)
    finally:
        if os.path.exists(real):
            os.remove(real)
    assert r.returncode == 0 and "stopped" in (r.stdout + r.stderr).lower()
