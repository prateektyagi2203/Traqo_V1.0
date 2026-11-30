"""
Production profile gate, sizing and kill-switch for the "BTST Core" strategy.

All thresholds live in trading_config.py (PROD_* / KILL_SWITCH_*). Signals that
fail the gate are not discarded — callers route them to shadow tracking so the
RAG feedback loop keeps learning from every horizon.
"""

import os
from typing import List, Optional, Tuple

from trading_config import (
    INSTRUMENT_SECTORS,
    PRODUCTION_PROFILE_ENABLED,
    PROD_HORIZONS, PROD_MIN_CONFIDENCE, PROD_ALLOWED_REGIMES,
    PROD_ALLOWED_TIER_PREFIXES, PROD_BLOCKED_SECTORS,
    PROD_CORE_PATTERNS, PROD_BLOCKED_PATTERNS,
    PROD_CAPITAL, PROD_MAX_TRADES_PER_DAY, PAPER_UNCAPPED_ENTRIES,
    PROD_POSITION_SIZE, PROD_REDUCED_POSITION_SIZE,
    PROD_RAMP_POSITION_SIZE, PROD_RAMP_TRADES,
    KILL_SWITCH_ROLLING_N, KILL_SWITCH_MIN_PF, KILL_SWITCH_MIN_TRADES,
    KILL_SWITCH_MAX_DD_PCT, KILL_SWITCH_FILE,
    EXECUTION_MODE,
)

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_CONF_RANK = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}


def _patterns(signal: dict) -> set:
    raw = signal.get("patterns") or ""
    if isinstance(raw, (list, tuple, set)):
        return {p.strip() for p in raw if p and p.strip()}
    return {p.strip() for p in raw.split(",") if p.strip()}


def _sector(signal: dict) -> str:
    sec = signal.get("sector")
    if sec and sec != "unknown":
        return sec
    return INSTRUMENT_SECTORS.get((signal.get("instrument") or "").lower(), "unknown")


def signal_regime(signal: dict) -> str:
    if signal.get("entry_regime"):
        return signal["entry_regime"]
    ts = (signal.get("indicators") or {}).get("trend_short", "neutral")
    return ts if ts in ("bullish", "bearish") else "neutral"


def is_core_signal(signal: dict) -> bool:
    return bool(_patterns(signal) & PROD_CORE_PATTERNS)


def evaluate(signal: dict) -> Tuple[bool, List[str]]:
    """Return (passes, reasons). Reasons list why a signal is not production-eligible."""
    if not PRODUCTION_PROFILE_ENABLED:
        return True, []
    reasons = []
    if signal.get("horizon_label") not in PROD_HORIZONS:
        reasons.append(f"PROD: horizon {signal.get('horizon_label')} is shadow-only")
    if (signal.get("direction") or "").upper() != "BULLISH":
        reasons.append("PROD: long-only")
    conf = (signal.get("confidence") or "LOW").upper()
    if _CONF_RANK.get(conf, 0) < _CONF_RANK[PROD_MIN_CONFIDENCE]:
        reasons.append(f"PROD: confidence {conf} < {PROD_MIN_CONFIDENCE}")
    regime = signal_regime(signal)
    if regime not in PROD_ALLOWED_REGIMES:
        reasons.append(f"PROD: regime {regime} not in {sorted(PROD_ALLOWED_REGIMES)}")
    tier = signal.get("match_tier") or ""
    if not tier.startswith(PROD_ALLOWED_TIER_PREFIXES):
        reasons.append(f"PROD: match tier {tier or 'unknown'} not allowed")
    sector = _sector(signal)
    if sector in PROD_BLOCKED_SECTORS:
        reasons.append(f"PROD: sector {sector} blocked")
    blocked = _patterns(signal) & PROD_BLOCKED_PATTERNS
    if blocked:
        reasons.append(f"PROD: blocked pattern(s) {sorted(blocked)}")
    return not reasons, reasons


def uncapped_entries() -> bool:
    """Paper trading enters every qualifying signal; the slot budgets and daily cap apply only in LIVE."""
    return bool(PAPER_UNCAPPED_ENTRIES) and EXECUTION_MODE != "LIVE"


def rank_key(signal: dict):
    """Core-pattern signals first, then highest predicted win rate."""
    return (0 if is_core_signal(signal) else 1, -(signal.get("predicted_win_rate") or 0))


def select_daily(signals: List[dict], already_entered_today: int = 0) -> Tuple[List[dict], List[dict]]:
    """Split eligible signals into (selected, overflow) honouring PROD_MAX_TRADES_PER_DAY."""
    slots = max(0, PROD_MAX_TRADES_PER_DAY - already_entered_today)
    ordered = sorted(signals, key=rank_key)
    return ordered[:slots], ordered[slots:]


def live_trade_count(conn) -> int:
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM trades WHERE exec_mode='LIVE' AND status != 'CANCELLED'"
        ).fetchone()[0]
    except Exception:
        return 0


def position_size(signal: dict, conn=None) -> float:
    size = PROD_POSITION_SIZE if is_core_signal(signal) else PROD_REDUCED_POSITION_SIZE
    if EXECUTION_MODE == "LIVE" and conn is not None and live_trade_count(conn) < PROD_RAMP_TRADES:
        size = min(size, PROD_RAMP_POSITION_SIZE)
    return float(size)


def kill_switch_status(conn) -> dict:
    """Evaluate the production kill-switch over closed production-horizon trades."""
    status = {"tripped": False, "reasons": [], "rolling_pf": None,
              "rolling_n": 0, "drawdown_pct": 0.0}
    if os.path.exists(os.path.join(_BASE_DIR, KILL_SWITCH_FILE)):
        status["tripped"] = True
        status["reasons"].append(f"manual stop file {KILL_SWITCH_FILE} present")

    placeholders = ",".join("?" for _ in PROD_HORIZONS)
    rows = conn.execute(
        f"SELECT actual_return_pct, COALESCE(position_value, ?) FROM trades "
        f"WHERE horizon_label IN ({placeholders}) AND exec_mode IS NOT NULL "
        f"AND status NOT IN ('OPEN','CANCELLED') AND actual_return_pct IS NOT NULL "
        f"ORDER BY exit_date, id",
        (PROD_POSITION_SIZE, *PROD_HORIZONS),
    ).fetchall()

    recent = [r[0] for r in rows[-KILL_SWITCH_ROLLING_N:]]
    status["rolling_n"] = len(recent)
    if recent:
        gains = sum(r for r in recent if r > 0)
        losses = -sum(r for r in recent if r <= 0)
        status["rolling_pf"] = round(gains / losses, 2) if losses > 0 else None
        if (len(recent) >= KILL_SWITCH_MIN_TRADES and status["rolling_pf"] is not None
                and status["rolling_pf"] < KILL_SWITCH_MIN_PF):
            status["tripped"] = True
            status["reasons"].append(
                f"rolling PF {status['rolling_pf']} < {KILL_SWITCH_MIN_PF} over {len(recent)} trades")

    equity = peak = 0.0
    max_dd = 0.0
    for ret, value in rows:
        equity += ret / 100 * value
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    current_dd_pct = (peak - equity) / PROD_CAPITAL * 100
    status["drawdown_pct"] = round(current_dd_pct, 2)
    if current_dd_pct > KILL_SWITCH_MAX_DD_PCT:
        status["tripped"] = True
        status["reasons"].append(
            f"drawdown {current_dd_pct:.1f}% > {KILL_SWITCH_MAX_DD_PCT}% of capital")
    return status


def gap_exit_price(trade: dict, open_price: Optional[float], gap_pct: float) -> Optional[float]:
    """Return the open price if a long trade gapped down ≥ gap_pct from entry, else None."""
    if open_price is None or (trade.get("direction") or "").upper() != "BULLISH":
        return None
    if trade.get("horizon_label") not in PROD_HORIZONS:
        return None
    if open_price <= trade["entry_price"] * (1 - gap_pct / 100):
        return open_price
    return None
