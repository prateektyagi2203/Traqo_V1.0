"""Paper mode enters every qualifying signal; the slot budgets / core-only window apply only in LIVE."""
import json
import os

import pytest

os.environ["TRAQO_NOTIFY"] = "0"

import paper_trader as pt  # noqa: E402
import production_profile as prod  # noqa: E402

DAY = "2026-11-30"
CORE = sorted(prod.PROD_CORE_PATTERNS)[0]
NON_CORE = "zz_not_a_core_pattern"
SECTORS = ["Banks", "IT", "Pharma", "Auto", "FMCG", "Metals", "Energy", "Telecom"]


def _sig(i, patterns=CORE, sector=None):
    return dict(ticker=f"T{i}.NS", instrument=f"T{i}.NS", sector=sector or SECTORS[i % len(SECTORS)],
                direction="BULLISH", horizon_days=1, horizon_label="BTST_1d", patterns=patterns,
                entry_price=100.0, target_price=103.75, sl_price=97.5, entry_date=DAY,
                expiry_date="2026-12-01", predicted_win_rate=60.0 + i)


@pytest.fixture
def trader(tmp_path, monkeypatch):
    t = pt.PaperTrader.__new__(pt.PaperTrader)
    t.db = pt.PaperTradeDB(str(tmp_path / "t.db"))
    monkeypatch.setattr(pt, "PENDING_SIGNALS_FILE", str(tmp_path / "pending.json"))
    monkeypatch.setattr(pt, "HAVE_GLOBAL_SENTIMENT", False)
    monkeypatch.setattr(prod, "kill_switch_status",
                        lambda conn: {"tripped": False, "reasons": [], "rolling_pf": None,
                                      "rolling_n": 0, "drawdown_pct": 0.0})
    return t


def _stage(trader, signals):
    with open(pt.PENDING_SIGNALS_FILE, "w", encoding="utf-8") as f:
        json.dump({"scan_date": DAY, "signals": signals}, f)


def _entered(trader):
    return trader.db.conn.execute("SELECT COUNT(*) FROM trades WHERE exec_mode IS NOT NULL").fetchone()[0]


def test_all_qualifying_signals_enter_at_first_slot(trader):
    _stage(trader, [_sig(i) for i in range(8)])
    res = trader.approve_signals(slot="12:45")
    assert res["entered"] == 8
    assert res["waiting"] == 0 and res["daily_cap_overflow"] == 0
    assert _entered(trader) == 8


def test_non_core_signal_enters_before_core_only_cutoff(trader):
    _stage(trader, [_sig(0, patterns=NON_CORE)])
    assert trader.approve_signals(slot="12:45")["entered"] == 1
    size = trader.db.conn.execute("SELECT position_value FROM trades").fetchone()[0]
    assert size == prod.PROD_REDUCED_POSITION_SIZE


def test_final_slot_does_not_overflow_to_shadow(trader):
    _stage(trader, [_sig(i) for i in range(8)])
    res = trader.approve_signals(slot=pt.PROD_FINAL_SLOT)
    assert res["entered"] == 8 and res["daily_cap_overflow"] == 0
    assert trader.db.conn.execute("SELECT COUNT(*) FROM trades WHERE exec_mode IS NULL").fetchone()[0] == 0


def test_sector_limit_and_duplicate_guard_still_hold(trader):
    _stage(trader, [_sig(i, sector="Banks") for i in range(6)])
    res = trader.approve_signals(slot="12:45")
    assert res["entered"] == pt.MAX_POSITIONS_PER_SECTOR
    assert res["sector_blocked"] == 6 - pt.MAX_POSITIONS_PER_SECTOR

    _stage(trader, [_sig(5, sector="Banks"), _sig(20, sector="IT")])  # T5 is the highest-ranked, so already entered
    res = trader.approve_signals(slot="13:45")
    assert res["entered"] == 1 and res["duplicates"] == 1


def test_live_mode_keeps_core_only_window_and_budget(trader, monkeypatch):
    monkeypatch.setattr(prod, "EXECUTION_MODE", "LIVE")
    monkeypatch.setattr(pt, "EXECUTION_MODE", "LIVE")
    assert prod.uncapped_entries() is False
    _stage(trader, [_sig(i, patterns=NON_CORE) for i in range(3)])
    res = trader.approve_signals(slot="12:45")
    assert res["entered"] == 0 and res["waiting"] == 3
