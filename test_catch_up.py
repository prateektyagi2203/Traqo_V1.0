"""Eligibility rules of the PWA 'run missed slot' button (traqo_api.catch_up_status)."""
import sqlite3
from datetime import datetime

import pytest

import traqo_api as api


def _conn(runs=()):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE slot_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_date TEXT, slot TEXT, "
              "started_at TEXT, finished_at TEXT, status TEXT, detail TEXT)")
    for slot, status in runs:
        c.execute("INSERT INTO slot_runs (run_date, slot, status) VALUES ('2026-11-30', ?, ?)", (slot, status))
    return c


def _at(hm, day="2026-11-30"):
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=api.IST)


@pytest.fixture(autouse=True)
def _healthy(monkeypatch):
    monkeypatch.setattr(api, "_engine_busy", lambda: False)
    monkeypatch.setattr(api.md, "ready", lambda: (True, "fyers"))
    monkeypatch.setattr(api.prod, "kill_switch_status", lambda conn: {"tripped": False, "reasons": []})


def test_missed_scan_slot_is_active():
    r = api.catch_up_status(_conn([("09:20", "ok")]), _at("13:10"))
    assert r["eligible"] and r["slot"] == "12:45" and r["kind"] == "scan"


def test_runs_latest_due_slot_not_the_oldest_miss():
    r = api.catch_up_status(_conn([("09:20", "ok")]), _at("15:05"))
    assert r["eligible"] and r["slot"] == "14:45"


def test_done_slot_greys_out_even_if_earlier_one_was_missed():
    r = api.catch_up_status(_conn([("12:45", "ok"), ("13:45", "ok")]), _at("14:00"))
    assert not r["eligible"]


def test_inside_grace_window_the_automatic_run_is_still_due():
    r = api.catch_up_status(_conn(), _at("12:50"))
    assert not r["eligible"] and "due" in r["reason"]


@pytest.mark.parametrize("status", ["error", "data_unavailable"])
def test_failed_runs_reactivate_the_button(status):
    r = api.catch_up_status(_conn([("12:45", status)]), _at("13:20"))
    assert r["eligible"] and r["slot"] == "12:45"


def test_missed_monitor_runs_monitor_only():
    r = api.catch_up_status(_conn(), _at("10:00"))
    assert r["eligible"] and r["slot"] == "09:20" and r["kind"] == "monitor"


def test_blocked_after_entry_cutoff():
    r = api.catch_up_status(_conn([("09:20", "ok")]), _at("15:26"))
    assert not r["eligible"] and "cut-off" in r["reason"]


def test_holiday_and_weekend_are_inactive():
    assert not api.catch_up_status(_conn(), _at("13:10", "2026-11-28"))["eligible"]
    assert not api.catch_up_status(_conn(), _at("13:10", "2026-12-25"))["eligible"]


def test_blocked_while_engine_busy_or_fyers_down_or_kill_switch(monkeypatch):
    conn = _conn([("09:20", "ok")])
    monkeypatch.setattr(api, "_engine_busy", lambda: True)
    r = api.catch_up_status(conn, _at("13:10"))
    assert not r["eligible"] and r["running"]
    monkeypatch.setattr(api, "_engine_busy", lambda: False)
    monkeypatch.setattr(api.md, "ready", lambda: (False, "no token"))
    assert not api.catch_up_status(conn, _at("13:10"))["eligible"]
    monkeypatch.setattr(api.md, "ready", lambda: (True, "fyers"))
    monkeypatch.setattr(api.prod, "kill_switch_status", lambda c: {"tripped": True, "reasons": ["x"]})
    assert not api.catch_up_status(conn, _at("13:10"))["eligible"]
