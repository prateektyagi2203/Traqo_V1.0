"""60-second exit watcher: exit price/time, gap window, quote sanity, race-safe close, slot gating."""
import json
import os
import time
from datetime import date, datetime

import pytest

os.environ["TRAQO_NOTIFY"] = "0"

import exit_watch as ew  # noqa: E402
import paper_trader as pt  # noqa: E402
import trade_closer as tc  # noqa: E402

DAY = "2026-11-30"  # a Monday and trading day


def _at(hms):
    return datetime.fromisoformat(f"{DAY}T{hms}").replace(tzinfo=ew.IST)


def _trade(**kw):
    t = dict(ticker="ICICIBANK.NS", instrument="ICICIBANK.NS", sector="Banks", direction="BULLISH",
             horizon_days=1, horizon_label="BTST_1d", patterns="x", entry_price=1000.0,
             target_price=1037.5, sl_price=975.0, entry_date=DAY, expiry_date="2026-12-01",
             position_value=100000)
    t.update(kw)
    return t


@pytest.fixture
def env(tmp_path, monkeypatch):
    dbp = str(tmp_path / "t.db")
    monkeypatch.setenv("TRAQO_DB", dbp)
    monkeypatch.setenv("TRAQO_EXITWATCH_HEARTBEAT", str(tmp_path / "hb.json"))
    db = pt.PaperTradeDB(dbp)
    return db


def _quote(lp, prev=1000.0, tt=None):
    tt = tt or int(datetime.fromisoformat(f"{DAY}T00:00:00").replace(tzinfo=ew.IST).timestamp())
    return lambda tickers: {t: {"lp": lp, "open": lp, "prev_close": prev, "tt": tt} for t in tickers}


def _row(db, tid):
    return {k: v for k, v in zip([c[0] for c in db.conn.execute("SELECT * FROM trades LIMIT 1").description],
                                 db.conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone())}


def test_stop_loss_exits_at_observed_price_with_time(env):
    tid = env.insert_trade(_trade())
    hb = ew.cycle(_at("13:35:03"), quote_fn=_quote(980.0))  # still above SL → stays open
    assert hb["closed"] == []
    hb = ew.cycle(_at("13:36:03"), quote_fn=_quote(970.0))
    assert hb["closed"] == [tid]
    r = _row(env, tid)
    assert (r["status"], r["exit_reason"], r["exit_price"], r["exit_time"], r["exit_date"]) == \
        ("LOST", "sl_hit_intraday", 970.0, "13:36:03", DAY)


def test_target_exits_at_observed_price(env):
    tid = env.insert_trade(_trade())
    ew.cycle(_at("13:20:03"), quote_fn=_quote(1040.0))
    r = _row(env, tid)
    assert (r["status"], r["exit_reason"], r["exit_price"]) == ("WON", "target_hit_intraday", 1040.0)
    assert r["actual_return_pct"] > 0


def test_gap_rule_only_before_0920_and_only_for_carried_trades(env):
    carried = env.insert_trade(_trade(entry_date="2026-11-27", ticker="A.NS"))
    same_day = env.insert_trade(_trade(ticker="B.NS"))
    # -2.2% gap: below the 2% gap threshold but above the 2.5% stop-loss
    ew.cycle(_at("09:16:03"), quote_fn=_quote(978.0, prev=1000.0))
    assert _row(env, carried)["exit_reason"] == "gap_down_exit_at_open"
    assert _row(env, same_day)["status"] == "OPEN"

    late = env.insert_trade(_trade(entry_date="2026-11-27", ticker="C.NS"))
    ew.cycle(_at("10:30:03"), quote_fn=_quote(978.0, prev=1000.0))
    assert _row(env, late)["status"] == "OPEN"


def test_bad_or_stale_quotes_are_ignored(env):
    tid = env.insert_trade(_trade())
    hb = ew.cycle(_at("11:00:03"), quote_fn=_quote(100.0, prev=1000.0))  # -90% glitch
    assert hb["closed"] == [] and hb["unpriced"] == ["ICICIBANK.NS"]
    yesterday = int(datetime.fromisoformat("2026-11-27T00:00:00").replace(tzinfo=ew.IST).timestamp())
    hb = ew.cycle(_at("11:01:03"), quote_fn=_quote(900.0, prev=1000.0, tt=yesterday))
    assert hb["closed"] == [] and hb["unpriced"] == ["ICICIBANK.NS"]
    assert _row(env, tid)["status"] == "OPEN"


def test_dry_run_changes_nothing(env):
    tid = env.insert_trade(_trade())
    ew.cycle(_at("12:00:03"), dry_run=True, quote_fn=_quote(900.0))
    assert _row(env, tid)["status"] == "OPEN" and ew.read_heartbeat() is None


def test_feed_failure_marks_heartbeat_unhealthy(env):
    env.insert_trade(_trade())

    def boom(_):
        raise RuntimeError("FYERS down")
    hb = ew.cycle(_at("12:00:03"), quote_fn=boom)
    assert hb["fetch_ok"] is False and hb["closed"] == []


def test_close_trade_only_once(env, monkeypatch):
    tid = env.insert_trade(_trade())
    assert env.close_trade(tid, 970.0, DAY, "sl_hit_intraday", -3.0, "LOST", exit_time="13:36:03") is True
    assert env.close_trade(tid, 1040.0, DAY, "target_hit_intraday", 4.0, "WON") is False
    r = _row(env, tid)
    assert (r["status"], r["exit_price"]) == ("LOST", 970.0)


def test_live_exit_places_a_single_sell(env, monkeypatch):
    sells = []
    import broker_bridge
    monkeypatch.setattr(broker_bridge, "place_exit_order",
                        lambda row, reason: sells.append(row["id"]) or {"ok": True, "order_id": "K1"})
    tid = env.insert_trade(_trade(exec_mode="LIVE"))
    assert env.close_trade(tid, 970.0, DAY, "sl_hit_intraday", -3.0, "LOST") is True
    assert env.close_trade(tid, 970.0, DAY, "sl_hit_intraday", -3.0, "LOST") is False
    assert sells == [tid] and _row(env, tid)["broker_exit_order_id"] == "K1"


def test_live_exit_blocked_while_another_process_holds_claim(env, monkeypatch):
    import broker_bridge
    monkeypatch.setattr(broker_bridge, "place_exit_order",
                        lambda *a: pytest.fail("second SELL must not be placed"))
    tid = env.insert_trade(_trade(exec_mode="LIVE"))
    env.conn.execute("UPDATE trades SET broker_exit_order_id=? WHERE id=?", (f"PENDING:{int(time.time())}", tid))
    env.conn.commit()
    assert env.close_trade(tid, 970.0, DAY, "sl_hit_intraday", -3.0, "LOST") is False
    assert _row(env, tid)["status"] == "OPEN"


def test_failed_live_sell_releases_claim(env, monkeypatch):
    import broker_bridge
    monkeypatch.setattr(broker_bridge, "place_exit_order", lambda *a: {"ok": False, "error": "rejected"})
    tid = env.insert_trade(_trade(exec_mode="LIVE"))
    env.close_trade(tid, 970.0, DAY, "sl_hit_intraday", -3.0, "LOST")
    assert not (_row(env, tid)["broker_exit_order_id"] or "").startswith("PENDING")


def test_health_states(env, monkeypatch):
    now = _at("13:00:00")
    assert ew.health(now)["state"] == "stale"
    env.insert_trade(_trade())
    ew.cycle(now, quote_fn=_quote(1000.0))
    h = ew.health(now)
    assert h["state"] == "ok" and h["healthy"]
    hb = ew.read_heartbeat()
    hb["epoch"] = time.time() - 400
    ew.write_heartbeat(hb)
    assert ew.health(now)["state"] == "stale"
    assert ew.health(_at("16:00:00"))["state"] == "off"


def test_covers_only_priced_tickers(env, monkeypatch):
    now = _at("13:00:00")
    env.insert_trade(_trade())
    ew.cycle(now, quote_fn=_quote(100.0))  # glitch → unpriced
    assert not ew.covers("ICICIBANK.NS", now)
    ew.cycle(now, quote_fn=_quote(1000.0))
    assert ew.covers("ICICIBANK.NS", now)


def test_slot_skips_trades_the_watcher_covers(env, monkeypatch):
    tid = env.insert_trade(_trade())
    trader = pt.PaperTrader.__new__(pt.PaperTrader)
    trader.db = env
    monkeypatch.setattr(pt.md, "get_ltp", lambda tickers: {"ICICIBANK.NS": 900.0})
    monkeypatch.setattr(pt.exit_watch, "covers", lambda t, now=None: True)
    assert trader._check_same_day_exits(date.fromisoformat(DAY))["closed"] == 0
    assert _row(env, tid)["status"] == "OPEN"
    monkeypatch.setattr(pt.exit_watch, "covers", lambda t, now=None: False)
    assert trader._check_same_day_exits(date.fromisoformat(DAY))["closed"] == 1
    assert _row(env, tid)["exit_time"]
