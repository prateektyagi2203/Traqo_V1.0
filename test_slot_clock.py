"""Dashboard slot clock (traqo_api.slot_clock): running > problem > countdown > completed > idle."""
import sqlite3
from datetime import datetime, timedelta

import traqo_api as api

DAY = "2026-11-30"  # a Monday


def _conn(runs=(), signals=(), trades=()):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE slot_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_date TEXT, slot TEXT, "
              "started_at TEXT, finished_at TEXT, status TEXT, detail TEXT)")
    c.execute("CREATE TABLE signal_log (id INTEGER PRIMARY KEY, scan_date TEXT, scan_time TEXT, status TEXT)")
    c.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, entry_date TEXT, entry_scan_time TEXT, exec_mode TEXT)")
    for slot, status, start, end in runs:
        c.execute("INSERT INTO slot_runs (run_date, slot, started_at, finished_at, status) VALUES (?,?,?,?,?)",
                  (DAY, slot, f"{DAY}T{start}:00", f"{DAY}T{end}:00", status))
    for slot, status in signals:
        c.execute("INSERT INTO signal_log (scan_date, scan_time, status) VALUES (?,?,?)", (DAY, slot, status))
    for slot in trades:
        c.execute("INSERT INTO trades (entry_date, entry_scan_time, exec_mode) VALUES (?,?,'PAPER')", (DAY, slot))
    return c


def _clock(conn, hm, sec=0, day=DAY, **kw):
    t = datetime.fromisoformat(f"{day}T{hm}:{sec:02d}")
    return api.slot_clock(conn, t.replace(tzinfo=api.IST), local_now=t, **kw)


def test_no_countdown_earlier_than_30_minutes():
    c = _clock(_conn([("09:20", "ok", "09:20", "09:21")]), "12:10")
    assert c["mode"] == "idle" and c["next"]["slot"] == "12:45" and c["seconds_left"] is None


def test_countdown_inside_30_minutes_ticks_to_the_slot():
    c = _clock(_conn([("09:20", "ok", "09:20", "09:21")]), "12:39", 30)
    assert c["mode"] == "countdown" and c["slot"] == "12:45" and c["seconds_left"] == 330


def test_countdown_beats_completed():
    conn = _conn([("12:45", "ok", "12:45", "12:46")])
    c = _clock(conn, "13:20")
    assert c["mode"] == "countdown" and c["slot"] == "13:45"


def test_completed_shows_run_time_and_counts_for_30_minutes():
    conn = _conn(    [("12:45", "ok", "12:45", "12:46")],
                 signals=[("12:45", "taken"), ("12:45", "rejected"), ("12:45", "rejected")], trades=["12:45"])
    c = _clock(conn, "12:50")
    assert c["mode"] == "completed" and c["slot"] == "12:45" and c["run_seconds"] == 60
    assert c["qualifying"] == 1 and c["entered"] == 1
    assert _clock(conn, "13:20")["mode"] != "completed"  # >30 min after finish (and countdown takes over)


def test_completed_expires_after_30_minutes_when_no_countdown_due():
    conn = _conn([("09:20", "ok", "09:20", "09:21"), ("12:45", "ok", "12:45", "12:46"),
                  ("13:45", "ok", "13:45", "13:46"), ("14:45", "ok", "14:45", "14:46"),
                  ("15:10", "ok", "15:10", "15:11")])
    assert _clock(conn, "15:30")["mode"] == "completed"
    assert _clock(conn, "15:45")["mode"] == "idle"


def test_monitor_completed_has_no_counts():
    c = _clock(_conn([("09:20", "ok", "09:20", "09:21")]), "09:25")
    assert c["mode"] == "completed" and c["kind"] == "monitor" and c["qualifying"] is None


def test_running_beats_countdown_and_uses_marker():
    now = datetime.fromisoformat(f"{DAY}T13:40:00").replace(tzinfo=api.IST)
    marker = {"slot": "12:45", "epoch": now.timestamp() - 90}
    c = _clock(_conn(), "13:40", busy=True, marker=marker)
    assert c["mode"] == "running" and c["slot"] == "12:45" and c["elapsed_seconds"] == 90


def test_slot_time_reached_without_record_shows_starting():
    c = _clock(_conn([("09:20", "ok", "09:20", "09:21")]), "12:45", 20)
    assert c["mode"] == "running" and c["starting"] and c["slot"] == "12:45"


def test_missed_slot_is_a_problem_for_30_minutes_then_clears():
    conn = _conn([("09:20", "ok", "09:20", "09:21")])
    c = _clock(conn, "13:05")  # 12:45 + 15 min grace = 13:00
    assert c["mode"] == "problem" and c["state"] == "missed" and c["slot"] == "12:45"
    assert _clock(conn, "13:25")["mode"] == "problem"  # still inside the 30 min window (13:00-13:30)
    assert _clock(conn, "13:35")["mode"] == "countdown"  # problem window is over


def test_failed_run_is_a_problem_until_30_minutes_after_it_ended():
    conn = _conn([("12:45", "error", "12:45", "12:46")])
    c = _clock(conn, "12:55")
    assert c["mode"] == "problem" and c["state"] == "failed"
    assert _clock(conn, "13:20")["mode"] == "countdown"


def test_problem_outranks_countdown():
    conn = _conn([("12:45", "data_unavailable", "12:45", "12:55")])
    c = _clock(conn, "13:20")  # 13:45 countdown is active too
    assert c["mode"] == "problem" and c["state"] == "data_unavailable"
    assert _clock(conn, "13:30")["mode"] == "countdown"


def test_after_last_slot_points_to_next_trading_day():
    c = _clock(_conn(), "16:30")
    assert c["mode"] != "countdown" and c["next"]["slot"] == "09:20" and c["next"]["date"] == "2026-12-01"


def test_friday_after_close_points_to_monday():
    c = _clock(_conn(), "16:30", day="2026-11-27")
    assert c["next"]["date"] == "2026-11-30" and c["next"]["slot"] == "09:20"


def test_non_trading_day_is_off():
    c = _clock(_conn(), "13:10", day="2026-11-28")
    assert c["mode"] == "off" and c["next"]["date"] == "2026-11-30"


def test_marker_ignored_when_stale(tmp_path, monkeypatch):
    f = tmp_path / "m.json"
    f.write_text('{"slot": "12:45", "epoch": 1000}')
    monkeypatch.setattr(api, "SLOT_MARKER_FILE", str(f))
    assert api.read_slot_marker(1000 + api.MARKER_MAX_AGE_SEC + 5) is None
    assert api.read_slot_marker(1100)["slot"] == "12:45"
    assert api.read_slot_marker(900) is None
    f.unlink()
    assert api.read_slot_marker(1100) is None


def test_run_slot_marker_is_written_and_removed(tmp_path, monkeypatch):
    import paper_trader as pt
    monkeypatch.setattr(pt, "SLOT_MARKER_FILE", str(tmp_path / "slot_running.json"))
    monkeypatch.setattr(pt.traqo_notify, "notify", lambda *a, **k: None)
    seen = {}

    class Eng(pt.PaperTrader):
        def __init__(self):
            pass

        def _run_slot(self, slot):
            seen["exists"] = (tmp_path / "slot_running.json").exists()
            raise RuntimeError("boom")

        def _record_slot_safe(self, *a):
            pass

    try:
        Eng().run_slot("12:45")
    except RuntimeError:
        pass
    assert seen["exists"] is True and not (tmp_path / "slot_running.json").exists()
