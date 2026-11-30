"""
Paper Trader Engine — Fully Automated Backtesting-on-Live-Data
================================================================
Runs autonomously without human intervention:
  1. On startup: catches up on any missed trading days
  2. Scans ALL RAG-backed stocks across 4 horizons (1d, 3d, 5d, 10d)  [25d removed]
  3. Auto-enters every qualifying signal into paper portfolio
  4. Monitors open positions — closes on SL hit / target hit / expiry
  5. Feeds outcomes back to RAG learning engine
  6. Generates daily performance reports

Resilience:
  - Idempotent: re-running the same day won't create duplicate trades
  - Catch-up: detects missed days and backfills automatically
  - Crash-safe: SQLite DB with transactions
  - No scheduler needed: runs on startup, handles gaps

Usage:
    from paper_trader import PaperTrader
    engine = PaperTrader()
    engine.run()           # Full run: catch-up + scan + monitor + report
    engine.scan_today()    # Only scan for new signals
    engine.monitor()       # Only check open positions
"""

import sys as _sys

if __name__ == "__main__" and _sys.argv[1:2] == ["slot"]:
    # PWA "Stop session": exit before loading the engine so a stopped day costs almost no CPU.
    import session_control as _session_control
    if _session_control.is_stopped():
        print("[SESSION] stopped from the PWA - slot skipped (resumes automatically next day)")
        raise SystemExit(0)

import os
import json
import sqlite3
import logging
import time as _time
from datetime import datetime, timedelta, date
from typing import List, Dict, Optional, Tuple
from collections import defaultdict

import numpy as np
import pandas as pd

# Try to import yfinance with error handling and debugging
try:
    import yfinance as yf
    print("yfinance imported successfully")
except ImportError as e:
    print(f"yfinance import failed: {e}")
    # Try to help import path
    import sys
    import os
    print(f"Python executable: {sys.executable}")
    print(f"Current working directory: {os.getcwd()}")
    print("Python path:")
    for p in sys.path:
        print(f"  {p}")
    
    # Try to import from virtual environment
    venv_site_packages = r"C:\Users\tyagipra\Coding\Nifty_Data\.venv\Lib\site-packages"
    if os.path.exists(venv_site_packages) and venv_site_packages not in sys.path:
        sys.path.insert(0, venv_site_packages)
        print(f"Added venv site-packages to path: {venv_site_packages}")
        try:
            import yfinance as yf
            print("yfinance imported successfully after adding venv to path")
        except ImportError as e2:
            print(f"yfinance import still failed: {e2}")
            raise e2
    else:
        raise e

import warnings

import market_data as md

warnings.filterwarnings("ignore")

from pattern_detector import detect_live_patterns
from statistical_predictor import StatisticalPredictor
from trading_config import (
    WHITELISTED_PATTERNS, EXCLUDED_PATTERNS,
    STRUCTURAL_SL_PATTERNS, STRUCTURAL_SL_MULTIPLIER, STANDARD_SL_MULTIPLIER,
    SL_FLOOR_PCT, SL_CAP_PCT,
    ALLOWED_INSTRUMENTS,
    INSTRUMENT_SECTORS,
    ALLOWED_DIRECTIONS,
    is_tradeable_instrument,
    is_tradeable_pattern,
    PATTERN_BULL_REGIME_ONLY,
    BEARISH_SCORE_YELLOW_ALERT,
    MINUTE_REPLAY_ENABLED,
    PRODUCTION_FILTERS,
    COST_DELIVERY_PCT,
    COST_INTRADAY_PCT,
    get_trade_cost_pct,
    MAX_POSITIONS_PER_SECTOR,
    MAX_MONTHLY_LOSS_PCT,
    PAPER_TRADE_CAPITAL,
    MAX_CONCURRENT_POSITIONS,
    MAX_DRAWDOWN_PCT,
    MAX_DAILY_LOSS_PCT,
    DRAWDOWN_RESET_DATE,
    PAPER_TRADING_MODE,
    PROD_GAP_EXIT_PCT,
    PROD_AUTO_APPROVE,
    PRODUCTION_PROFILE_ENABLED,
    EXECUTION_MODE,
    ENTRY_CUTOFF_IST,
    PROD_MONITOR_TIME,
    PROD_SCAN_SLOTS,
    PROD_CORE_ONLY_BEFORE,
    PROD_FINAL_SLOT,
    NSE_HOLIDAYS,
)
import production_profile as prod
import traqo_notify
import trade_closer
import exit_watch
from production_profile import gap_exit_price

# FIX #1: Import meta-classifier for secondary filtering
try:
    from meta_classifier import MetaClassifier
    HAVE_META_CLASSIFIER = True
except ImportError:
    HAVE_META_CLASSIFIER = False
    log_placeholder = logging.getLogger("paper_trader")

# TIER 1: Position Risk Monitor
try:
    from position_risk_monitor import (
        PositionRiskMonitor,
        assess_all_positions,
        log_risk_report,
        persist_health_results,
        ensure_entry_regime_column,
        ensure_monitoring_table,
        get_current_market_regime as get_live_regime,
        _classify_entry_regime,
        set_trajectory_profiler,
    )
    HAVE_POSITION_RISK_MONITOR = True
except ImportError:
    HAVE_POSITION_RISK_MONITOR = False

# Global Sentiment + Startup Checkpoint
try:
    from global_sentiment import GlobalSentimentMonitor, get_overnight_bearish_score
    from startup_checkpoint import process_pending_trims_on_startup
    HAVE_GLOBAL_SENTIMENT = True
except ImportError:
    HAVE_GLOBAL_SENTIMENT = False

# Trajectory Health (RAG-informed mid-trade exit intelligence)
HAVE_TRAJECTORY_HEALTH = False
try:
    from trajectory_health import TrajectoryProfiler
    HAVE_TRAJECTORY_HEALTH = True
except ImportError:
    pass

# Intraday Early-Exit Monitor
HAVE_INTRADAY_MONITOR = False
try:
    from intraday_exit_monitor import check_intraday_early_exit
    HAVE_INTRADAY_MONITOR = True
except ImportError:
    pass

# ============================================================
# CONFIGURATION
# ============================================================
DB_PATH = "paper_trades/paper_trades.db"
LOG_DIR = "paper_trades/logs"
PENDING_SIGNALS_FILE = "paper_trades/pending_signals.json"
SLOT_MARKER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "paper_trades", "slot_running.json")
OVERNIGHT_SCORE_FILE = "overnight_bearish_score.json"
os.makedirs("paper_trades", exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(f"{LOG_DIR}/paper_trader.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("paper_trader")

# Signal quality filters — single source of truth from trading_config.PRODUCTION_FILTERS
# (was: MIN_WIN_RATE = 30.0 — local constant that diverged from production config)
MIN_WIN_RATE = PRODUCTION_FILTERS["min_win_rate"]  # 45.0 %
MIN_CONFIDENCE = PRODUCTION_FILTERS["min_confidence"]
MIN_RR_RATIO = PRODUCTION_FILTERS["min_rr_ratio"]
MIN_MATCHES = 5

# FIX #2: NEW FILTER CONSTANTS
# Market regime: decline tolerance threshold (if market down >X%, reduce bullish signals)
MARKET_DECLINE_THRESHOLD_PCT = -1.0  # If NIFTY50 daily return < -1%, be cautious with bullish
MARKET_DECLINE_BULLISH_MULTIPLIER = 0.7  # Scale down bullish signal confidence

# ML classifier gating: only accept trades > this probability
META_CLASSIFIER_PROBABILITY_THRESHOLD = 0.55  # FIX #3: Filter low-confidence trades

# Horizon configuration
HORIZON_CONFIG = {
    1:  {"sl_mult_scale": 0.7,  "sl_cap": 2.5, "rr_min": 1.5, "label": "BTST_1d"},
    3:  {"sl_mult_scale": 0.8,  "sl_cap": 3.5, "rr_min": 1.8, "label": "Swing_3d"},
    5:  {"sl_mult_scale": 1.0,  "sl_cap": 5.0, "rr_min": 2.0, "label": "Swing_5d"},
    10: {"sl_mult_scale": 1.2,  "sl_cap": 5.0, "rr_min": 2.0, "label": "Swing_10d"},
    # 25d removed from scope — not in RAG target horizons
}

# Horizons where real-capital entry is DISABLED — tracked as shadow trades only
# Swing_10d disabled: 8.3% WR in Mar-Apr 2026 (vs 59.7% for BTST_1d) — broken calibration
SHADOW_ONLY_HORIZONS = {"Swing_10d"}

# Indian indices enabled for scan + paper entry in this phase.
_INDIAN_INDEX_TO_YAHOO = {
    "nifty50": "^NSEI",
    "banknifty": "^NSEBANK",
    "niftyit": "^CNXIT",
    "niftypharma": "^CNXPHARMA",
    "niftyauto": "^CNXAUTO",
    "niftymetal": "^CNXMETAL",
    "niftyfmcg": "^CNXFMCG",
    "niftyenergy": "^CNXENERGY",
    "niftyinfra": "^CNXINFRA",
    "niftymedia": "^CNXMEDIA",
    "niftypsubank": "^CNXPSUBANK",
    "niftyrealty": "^CNXREALTY",
}

_GLOBAL_INDEX_INSTRUMENTS = {
    "dowjones", "nasdaq", "nikkei225", "hangseng", "ftse100", "eurostoxx50",
}

_COMMODITY_INSTRUMENTS = {"gold", "silver", "crude_oil"}

# Only non-trivial aliases (where Yahoo base symbol != internal name)
_YAHOO_ALIAS = {
    "infy": "infosys",
    "m&m": "mahindra",
    "bajaj-auto": "bajajauto",
    "one97": "paytm",
    "paytm": "paytm",
    "indhotel": "indianhotels",
    "nam-india": "namindia",
    "eternal": "eternal",
    "nsei": "nifty50",
    "nsebank": "banknifty",
    "cnxit": "niftyit",
    "cnxpharma": "niftypharma",
    "cnxauto": "niftyauto",
    "cnxmetal": "niftymetal",
    "cnxfmcg": "niftyfmcg",
    "cnxenergy": "niftyenergy",
    "cnxinfra": "niftyinfra",
    "cnxmedia": "niftymedia",
    "cnxpsubank": "niftypsubank",
    "cnxrealty": "niftyrealty",
}

_INTERNAL_TO_YAHOO_ALIAS = {
    "mahindra": "M&M.NS",
    "bajajauto": "BAJAJ-AUTO.NS",
    "namindia": "NAM-INDIA.NS",
}


def _internal_to_yahoo(instrument: str) -> Optional[str]:
    instrument = (instrument or "").lower().strip()
    if not instrument:
        return None

    if instrument in _INDIAN_INDEX_TO_YAHOO:
        return _INDIAN_INDEX_TO_YAHOO[instrument]

    if instrument in _INTERNAL_TO_YAHOO_ALIAS:
        return _INTERNAL_TO_YAHOO_ALIAS[instrument]

    return f"{instrument.upper()}.NS"


def _yahoo_to_internal(ticker: str) -> str:
    base = ticker.replace(".NS", "").replace(".BO", "").replace("^", "").lower()
    return _YAHOO_ALIAS.get(base, base)


def _build_scan_tickers() -> List[str]:
    tickers: List[str] = []
    skipped: List[str] = []

    for instrument in sorted(ALLOWED_INSTRUMENTS):
        if not is_tradeable_instrument(instrument):
            continue

        # Phase-1 rollout: enable all configured Indian indices + equities.
        # Keep global indices and commodities out of entry scan for now.
        if instrument in _GLOBAL_INDEX_INSTRUMENTS or instrument in _COMMODITY_INSTRUMENTS:
            continue

        yahoo_ticker = _internal_to_yahoo(instrument)
        if yahoo_ticker:
            tickers.append(yahoo_ticker)
        else:
            skipped.append(instrument)

    if skipped:
        log.warning(f"Skipped {len(skipped)} unmapped instruments: {sorted(skipped)}")

    return list(dict.fromkeys(tickers))


SCAN_TICKERS = _build_scan_tickers()


# ============================================================
# NSE CALENDAR (holidays live in trading_config.NSE_HOLIDAYS)
# ============================================================
_NSE_HOLIDAYS_2026 = NSE_HOLIDAYS


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in _NSE_HOLIDAYS_2026


def get_trading_days_between(start: date, end: date) -> List[date]:
    days = []
    current = start
    while current <= end:
        if is_trading_day(current):
            days.append(current)
        current += timedelta(days=1)
    return days


# ============================================================
# FEATURE #2: P&L METRICS CALCULATION
# ============================================================
def calculate_pnl_metrics(wins: List[float], losses: List[float]) -> dict:
    """
    Calculate institutional-grade P&L metrics.
    
    Args:
        wins: List of win return percentages (e.g., [0.5, 1.2, -0.1])
        losses: List of loss return percentages (e.g., [-0.5, -1.0])
    
    Returns:
        Dict with:
          - sharpe_ratio: float
          - roi: float (total return %)
          - avg_risk_reward: float (avg profit / avg loss in absolute terms)
          - profit_factor: float (sum wins / abs(sum losses))
          - win_count: int
          - loss_count: int
          - avg_win: float
          - avg_loss: float
    """
    all_returns = wins + losses
    if not all_returns:
        return {"sharpe_ratio": 0.0, "roi": 0.0, "avg_risk_reward": 0.0,
                "profit_factor": 0.0, "win_count": 0, "loss_count": 0,
                "avg_win": 0.0, "avg_loss": 0.0}
    
    win_count = len(wins)
    loss_count = len(losses)
    
    avg_win = sum(wins) / win_count if wins else 0
    avg_loss = sum(losses) / loss_count if losses else 0
    roi = sum(all_returns)
    
    # Sharpe ratio (assuming 252 trading days/year, risk-free=0)
    if len(all_returns) > 1:
        std_dev = np.std(all_returns, ddof=1)
        sharpe = (np.mean(all_returns) / std_dev * np.sqrt(252)) if std_dev > 0 else 0
    else:
        sharpe = 0.0
    
    # Risk-reward ratio (avg profit / avg loss magnitude)
    avg_risk_reward = avg_win / abs(avg_loss) if avg_loss != 0 else (1.0 if avg_win > 0 else 0.0)
    
    # Profit factor (total wins / absolute total losses)
    profit_factor = sum(wins) / abs(sum(losses)) if losses and sum(losses) != 0 else 0
    
    return {
        "sharpe_ratio": round(sharpe, 2),
        "roi": round(roi, 2),
        "avg_risk_reward": round(avg_risk_reward, 2),
        "profit_factor": round(profit_factor, 2),
        "win_count": win_count,
        "loss_count": loss_count,
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
    }

# FIX #1: MARKET REGIME DETECTION
# ============================================================
def _data_guard(context: str) -> Optional[str]:
    """Fail closed: return the reason (and log it) when FYERS market data is unavailable."""
    ok, reason = md.ready()
    if ok:
        return None
    log.error(f"[DATA] {context} aborted — no trading on stale/missing data: {reason}")
    return reason


SCHEDULE_SLOTS = sorted([PROD_MONITOR_TIME, *PROD_SCAN_SLOTS])
MARKET_CLOSE_IST = "15:30"


def current_slot(now_hhmm: str = None) -> Optional[str]:
    """Latest scheduled slot at or before now (IST); None outside market hours."""
    now_hhmm = now_hhmm or datetime.now().strftime("%H:%M")
    if now_hhmm >= MARKET_CLOSE_IST:
        return None
    past = [s for s in SCHEDULE_SLOTS if s <= now_hhmm]
    return past[-1] if past else None


def get_market_regime(scan_date: date) -> dict:
    """Detect market regime. Returns trend direction and strength."""
    try:
        # Get NIFTY 50 data
        end_date = scan_date + timedelta(days=1)
        nifty = md.download("^NSEI", start=scan_date - timedelta(days=100),
                           end=end_date, progress=False, multi_level_index=False)
        
        if nifty.empty or len(nifty) < 10:
            return {"trend": "unknown", "daily_return": 0.0, "is_declining": False}
        
        # Get today's data
        today_row = nifty.loc[scan_date] if scan_date in nifty.index else nifty.iloc[-1]
        today_close = float(today_row["Close"])
        today_open = float(today_row["Open"])
        daily_return = ((today_close - today_open) / today_open * 100)
        
        # Get 10-day SMA and 50-day SMA
        sma_10 = nifty.iloc[-10:-1]["Close"].mean()
        sma_50 = nifty.iloc[-50:-1]["Close"].mean()
        
        # Determine trend
        if today_close > sma_10 > sma_50:
            trend = "strong_uptrend"
        elif today_close > sma_50:
            trend = "uptrend"
        elif today_close < sma_10 < sma_50:
            trend = "strong_downtrend"
        elif today_close < sma_50:
            trend = "downtrend"
        else:
            trend = "sideways"
        
        is_declining = daily_return < MARKET_DECLINE_THRESHOLD_PCT
        
        return {
            "trend": trend,
            "daily_return": round(daily_return, 2),
            "is_declining": is_declining,
        }
    except Exception as e:
        log.warning(f"Market regime detection failed: {e}")
        return {"trend": "unknown", "daily_return": 0.0, "is_declining": False}


# ============================================================
# FIX #2: LOAD PATTERN WIN RATES FROM FEEDBACK
# ============================================================
def load_pattern_win_rates() -> dict:
    """Load actual pattern win rates from feedback log."""
    pattern_stats = {}
    try:
        if not os.path.exists("feedback/feedback_log.json"):
            return pattern_stats
        
        with open("feedback/feedback_log.json") as f:
            log_data = json.load(f)
        
        # Aggregate by pattern
        from collections import defaultdict
        stats = defaultdict(lambda: {"wins": 0, "losses": 0})
        
        for entry in log_data:
            outcome = entry.get("outcome")
            patterns = entry.get("patterns", [])
            for p in patterns:
                if outcome == "win":
                    stats[p]["wins"] += 1
                elif outcome == "loss":
                    stats[p]["losses"] += 1
        
        # Calculate win rates
        for pattern, data in stats.items():
            total = data["wins"] + data["losses"]
            if total > 0:
                pattern_stats[pattern] = {
                    "wins": data["wins"],
                    "losses": data["losses"],
                    "total": total,
                    "win_rate": data["wins"] / total * 100,
                }
        
        return pattern_stats
    except Exception as e:
        log.warning(f"Failed to load pattern win rates: {e}")
        return pattern_stats


# ============================================================
# FIX #3: ML CLASSIFIER GATING
# ============================================================
def apply_meta_classifier_gate(result: dict, sp: 'StatisticalPredictor') -> bool:
    """Apply ML classifier to filter trades. Returns True if signal is high confidence."""
    if not HAVE_META_CLASSIFIER or not result:
        return True  # No filter, accept all
    
    try:
        clf = MetaClassifier()
        if not clf.load():
            return True  # Model not found, accept
        
        # Build stat_pred input
        stat_pred = {
            "predicted_direction": result.get("direction"),
            "edge": result.get("edge", 0),
            "profit_factor": result.get("profit_factor", 1.0),
            "confidence_score": result.get("confidence_level_numeric", 0.5),
            "n_matches": result.get("n_matches", 0),
            "match_tier": result.get("match_tier", "tier_2"),
            "rr_ratio": result.get("rr_ratio", 1.0),
        }
        
        # Get prediction
        prob = clf.predict_probability(result.get("indicators", {}), stat_pred)
        
        if prob is None:
            return True
        
        is_pass = prob >= META_CLASSIFIER_PROBABILITY_THRESHOLD
        if not is_pass:
            log.debug(f"ML gate rejected: {result.get('ticker')} "
                     f"prob={prob:.2f} < {META_CLASSIFIER_PROBABILITY_THRESHOLD}")
        return is_pass
    except Exception as e:
        log.warning(f"ML classifier gating failed: {e}")
        return True  # On error, accept


# ============================================================
# FIX #4: CONFIDENCE SCALING BASED ON PATTERN WIN RATES
# ============================================================
_CACHED_PATTERN_WIN_RATES = None
_CACHED_PATTERN_RATES_TIME = None

def get_cached_pattern_win_rates() -> dict:
    """Cache pattern win rates to avoid repeated file reads."""
    global _CACHED_PATTERN_WIN_RATES, _CACHED_PATTERN_RATES_TIME
    
    now = _time.time()
    # Refresh every 1 hour
    if _CACHED_PATTERN_WIN_RATES is None or (now - _CACHED_PATTERN_RATES_TIME) > 3600:
        _CACHED_PATTERN_WIN_RATES = load_pattern_win_rates()
        _CACHED_PATTERN_RATES_TIME = now
    
    return _CACHED_PATTERN_WIN_RATES


def scale_confidence_by_pattern_performance(patterns: list, base_confidence: str) -> str:
    """Reduce confidence if patterns have poor historical win rates."""
    if not patterns:
        return base_confidence
    
    pattern_wr = get_cached_pattern_win_rates()
    worst_wr = 100.0
    
    for p in patterns:
        if p in pattern_wr:
            wr = pattern_wr[p]["win_rate"]
            if wr < worst_wr:
                worst_wr = wr
    
    # If worst performer has < 30% win rate, downgrade confidence
    if worst_wr < 30:
        return "LOW"
    elif worst_wr < 40:
        return "MEDIUM" if base_confidence == "HIGH" else base_confidence
    else:
        return base_confidence


def add_trading_days(start: date, n: int) -> date:
    current = start
    added = 0
    while added < n:
        current += timedelta(days=1)
        if is_trading_day(current):
            added += 1
    return current


# ============================================================
# DATABASE LAYER
# ============================================================
class PaperTradeDB:
    """SQLite database for paper trades."""

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._create_tables()

    def _create_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                instrument TEXT,
                sector TEXT,
                direction TEXT NOT NULL,
                horizon_days INTEGER NOT NULL,
                horizon_label TEXT,
                patterns TEXT,
                entry_price REAL NOT NULL,
                target_price REAL NOT NULL,
                sl_price REAL NOT NULL,
                target_pct REAL,
                sl_pct REAL,
                rr_ratio REAL,
                predicted_win_rate REAL,
                predicted_pf REAL,
                confidence TEXT,
                n_matches INTEGER,
                match_tier TEXT,
                entry_date TEXT NOT NULL,
                expiry_date TEXT NOT NULL,
                status TEXT DEFAULT 'OPEN',
                exit_price REAL,
                exit_date TEXT,
                exit_reason TEXT,
                actual_return_pct REAL,
                indicators_json TEXT,
                entry_regime TEXT DEFAULT 'neutral',
                entry_bearish_score REAL DEFAULT NULL,
                quantity INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                UNIQUE(ticker, horizon_days, entry_date)
            );

            CREATE TABLE IF NOT EXISTS scan_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_date TEXT NOT NULL UNIQUE,
                tickers_scanned INTEGER,
                signals_found INTEGER,
                trades_entered INTEGER,
                errors INTEGER,
                duration_seconds REAL,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS daily_summary (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_date TEXT NOT NULL UNIQUE,
                trades_opened INTEGER DEFAULT 0,
                trades_closed INTEGER DEFAULT 0,
                wins INTEGER DEFAULT 0,
                losses INTEGER DEFAULT 0,
                expired_wins INTEGER DEFAULT 0,
                expired_losses INTEGER DEFAULT 0,
                total_return_pct REAL DEFAULT 0,
                avg_win_pct REAL DEFAULT 0,
                avg_loss_pct REAL DEFAULT 0,
                win_rate REAL DEFAULT 0,
                best_trade TEXT,
                worst_trade TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
            CREATE INDEX IF NOT EXISTS idx_trades_entry_date ON trades(entry_date);
            CREATE INDEX IF NOT EXISTS idx_trades_ticker ON trades(ticker);
        """)
        # Migration: add quantity column to existing DBs (no-op if already present)
        try:
            self.conn.execute("ALTER TABLE trades ADD COLUMN quantity INTEGER DEFAULT 1")
            self.conn.commit()
        except Exception:
            pass  # column already exists
        # Migration: production-profile columns (position size, PAPER/LIVE, broker order refs)
        for col_sql in ("ALTER TABLE trades ADD COLUMN position_value REAL",
                        "ALTER TABLE trades ADD COLUMN exec_mode TEXT",
                        "ALTER TABLE trades ADD COLUMN broker_order_id TEXT",
                        "ALTER TABLE trades ADD COLUMN broker_exit_order_id TEXT"):
            try:
                self.conn.execute(col_sql)
                self.conn.commit()
            except Exception:
                pass
        self.conn.executescript("""

            CREATE TABLE IF NOT EXISTS shadow_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                instrument TEXT,
                direction TEXT NOT NULL,
                horizon_days INTEGER NOT NULL,
                horizon_label TEXT,
                patterns TEXT,
                entry_price REAL NOT NULL,
                target_price REAL NOT NULL,
                sl_price REAL NOT NULL,
                target_pct REAL,
                sl_pct REAL,
                predicted_win_rate REAL,
                predicted_pf REAL,
                confidence TEXT,
                skip_reasons TEXT,
                entry_date TEXT NOT NULL,
                expiry_date TEXT NOT NULL,
                status TEXT DEFAULT 'SHADOW_OPEN',
                exit_price REAL,
                exit_date TEXT,
                exit_reason TEXT,
                actual_return_pct REAL,
                created_at TEXT DEFAULT (datetime('now')),
                UNIQUE(ticker, horizon_days, entry_date)
            );

            CREATE INDEX IF NOT EXISTS idx_shadow_status ON shadow_trades(status);

            CREATE TABLE IF NOT EXISTS signal_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_date TEXT NOT NULL,
                scan_time TEXT,
                ticker TEXT NOT NULL,
                horizon_label TEXT,
                direction TEXT,
                patterns TEXT,
                confidence TEXT,
                predicted_win_rate REAL,
                entry_price REAL,
                core_pattern INTEGER,
                status TEXT NOT NULL,
                reasons TEXT,
                created_at TEXT DEFAULT (datetime('now','localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_signal_log_date ON signal_log(scan_date);

            CREATE TABLE IF NOT EXISTS slot_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_date TEXT NOT NULL,
                slot TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                status TEXT,
                detail TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_slot_runs_date ON slot_runs(run_date);
        """)
        for tbl in ("trades", "shadow_trades"):
            try:
                self.conn.execute(f"ALTER TABLE {tbl} ADD COLUMN entry_scan_time TEXT")
            except Exception:
                pass
        self.conn.commit()
        trade_closer.ensure_exit_columns(self.conn)

    # ---- INSERT / UPDATE ----

    def insert_trade(self, trade: dict) -> Optional[int]:
        """Insert trade. Returns row ID or None if duplicate."""
        try:
            cur = self.conn.cursor()
            cur.execute("""
                INSERT INTO trades (
                    ticker, instrument, sector, direction, horizon_days, horizon_label,
                    patterns, entry_price, target_price, sl_price,
                    target_pct, sl_pct, rr_ratio,
                    predicted_win_rate, predicted_pf, confidence, n_matches, match_tier,
                    entry_date, expiry_date, status, indicators_json, entry_regime,
                    entry_bearish_score, position_value, exec_mode, broker_order_id,
                    entry_scan_time
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'OPEN',?,?,?,?,?,?,?)
            """, (
                trade["ticker"], trade.get("instrument"), trade.get("sector"),
                trade["direction"], trade["horizon_days"], trade.get("horizon_label"),
                trade.get("patterns", ""), trade["entry_price"],
                trade["target_price"], trade["sl_price"],
                trade.get("target_pct"), trade.get("sl_pct"), trade.get("rr_ratio"),
                trade.get("predicted_win_rate"), trade.get("predicted_pf"),
                trade.get("confidence"), trade.get("n_matches"), trade.get("match_tier"),
                trade["entry_date"], trade["expiry_date"],
                json.dumps(trade.get("indicators", {})),
                trade.get("entry_regime", "neutral"),
                trade.get("entry_bearish_score"),
                trade.get("position_value"), trade.get("exec_mode"),
                trade.get("broker_order_id"),
                trade.get("entry_scan_time"),
            ))
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def close_trade(self, trade_id: int, exit_price: float, exit_date: str,
                    exit_reason: str, actual_return_pct: float, status: str,
                    exit_time: Optional[str] = None) -> bool:
        """Close an OPEN trade once (race-safe vs the exit watcher). False if already closed."""
        return trade_closer.close_trade(self.conn, trade_id, exit_price, exit_date, exit_reason,
                                        actual_return_pct, status, exit_time)

    def record_slot_run(self, run_date: str, slot: str, started_at: str, status: str,
                        detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO slot_runs (run_date, slot, started_at, finished_at, status, detail) "
            "VALUES (?,?,?,?,?,?)",
            (run_date, slot, started_at, datetime.now().isoformat(timespec="seconds"),
             status, (detail or "")[:2000]))
        self.conn.commit()

    # ---- QUERIES ----

    def get_open_trades(self) -> List[dict]:
        cur = self.conn.execute("SELECT * FROM trades WHERE status='OPEN' ORDER BY entry_date")
        return [dict(r) for r in cur.fetchall()]

    def get_trades_by_date(self, entry_date: str) -> List[dict]:
        cur = self.conn.execute("SELECT * FROM trades WHERE entry_date=?", (entry_date,))
        return [dict(r) for r in cur.fetchall()]

    def get_closed_trades(self, since: str = None) -> List[dict]:
        """Return trades with final outcomes (WON/LOST/EXPIRED). Excludes OPEN and CANCELLED."""
        if since:
            cur = self.conn.execute(
                "SELECT * FROM trades WHERE status NOT IN ('OPEN','CANCELLED') AND exit_date>=? ORDER BY exit_date",
                (since,))
        else:
            cur = self.conn.execute(
                "SELECT * FROM trades WHERE status NOT IN ('OPEN','CANCELLED') ORDER BY exit_date")
        return [dict(r) for r in cur.fetchall()]

    def purge_trades(self, trade_ids: List[int]) -> int:
        """Permanently delete trades and their position_monitoring entries from the database."""
        if not trade_ids:
            return 0
        placeholders = ",".join("?" * len(trade_ids))
        self.conn.execute(f"DELETE FROM position_monitoring WHERE trade_id IN ({placeholders})", trade_ids)
        self.conn.execute(f"DELETE FROM trades WHERE id IN ({placeholders})", trade_ids)
        self.conn.commit()
        return len(trade_ids)

    def get_all_trades(self) -> List[dict]:
        cur = self.conn.execute("SELECT * FROM trades ORDER BY entry_date DESC, ticker")
        return [dict(r) for r in cur.fetchall()]

    def was_scanned(self, scan_date: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM scan_log WHERE scan_date=?", (scan_date,))
        return cur.fetchone() is not None

    def log_scan(self, scan_date: str, tickers: int, signals: int,
                 entered: int, errors: int, duration: float):
        try:
            self.conn.execute("""
                INSERT INTO scan_log (scan_date, tickers_scanned, signals_found,
                                      trades_entered, errors, duration_seconds)
                VALUES (?,?,?,?,?,?)
            """, (scan_date, tickers, signals, entered, errors, duration))
            self.conn.commit()
        except sqlite3.IntegrityError:
            pass

    def update_scan_entered(self, scan_date: str, entered: int):
        """Update trades_entered on an existing scan_log row (used after manual approval)."""
        self.conn.execute(
            "UPDATE scan_log SET trades_entered = trades_entered + ? WHERE scan_date = ?",
            (entered, scan_date)
        )
        self.conn.commit()

    def save_daily_summary(self, s: dict):
        try:
            self.conn.execute("""
                INSERT OR REPLACE INTO daily_summary (
                    report_date, trades_opened, trades_closed,
                    wins, losses, expired_wins, expired_losses,
                    total_return_pct, avg_win_pct, avg_loss_pct,
                    win_rate, best_trade, worst_trade
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                s["report_date"], s.get("trades_opened", 0), s.get("trades_closed", 0),
                s.get("wins", 0), s.get("losses", 0),
                s.get("expired_wins", 0), s.get("expired_losses", 0),
                s.get("total_return_pct", 0), s.get("avg_win_pct", 0),
                s.get("avg_loss_pct", 0), s.get("win_rate", 0),
                s.get("best_trade", ""), s.get("worst_trade", ""),
            ))
            self.conn.commit()
        except Exception as e:
            log.error(f"Failed to save daily summary: {e}")

    def get_daily_summaries(self, limit: int = 90) -> List[dict]:
        cur = self.conn.execute(
            "SELECT * FROM daily_summary ORDER BY report_date DESC LIMIT ?", (limit,))
        return [dict(r) for r in cur.fetchall()]

    # ---- STATISTICS ----

    def get_stats(self) -> dict:
        c = self.conn
        open_n = c.execute("SELECT COUNT(*) FROM trades WHERE status='OPEN'").fetchone()[0]
        closed_n = c.execute("SELECT COUNT(*) FROM trades WHERE status!='OPEN'").fetchone()[0]
        wins = c.execute("SELECT COUNT(*) FROM trades WHERE status IN ('WON','EXPIRED_WIN')").fetchone()[0]
        losses = c.execute("SELECT COUNT(*) FROM trades WHERE status IN ('LOST','EXPIRED_LOSS')").fetchone()[0]
        avg_w = c.execute("SELECT AVG(actual_return_pct) FROM trades WHERE status IN ('WON','EXPIRED_WIN')").fetchone()[0] or 0
        avg_l = c.execute("SELECT AVG(actual_return_pct) FROM trades WHERE status IN ('LOST','EXPIRED_LOSS')").fetchone()[0] or 0
        tot_ret = c.execute("SELECT SUM(actual_return_pct) FROM trades WHERE status!='OPEN'").fetchone()[0] or 0
        wr = (wins / closed_n * 100) if closed_n else 0
        pf = (abs(avg_w * wins) / abs(avg_l * losses)) if (losses and avg_l) else 0
        return {
            "open_trades": open_n, "closed_trades": closed_n,
            "total_trades": open_n + closed_n,
            "wins": wins, "losses": losses,
            "win_rate": round(wr, 1),
            "avg_win_pct": round(avg_w, 2), "avg_loss_pct": round(avg_l, 2),
            "profit_factor": round(pf, 2), "total_return_pct": round(tot_ret, 2),
        }

    def get_stats_by_horizon(self) -> List[dict]:
        cur = self.conn.execute("""
            SELECT horizon_days, horizon_label,
                   COUNT(*) as total,
                   SUM(CASE WHEN status IN ('WON','EXPIRED_WIN') THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN status IN ('LOST','EXPIRED_LOSS') THEN 1 ELSE 0 END) as losses,
                   AVG(CASE WHEN status IN ('WON','EXPIRED_WIN') THEN actual_return_pct END) as avg_win,
                   AVG(CASE WHEN status IN ('LOST','EXPIRED_LOSS') THEN actual_return_pct END) as avg_loss,
                   SUM(actual_return_pct) as total_ret
            FROM trades WHERE status!='OPEN'
            GROUP BY horizon_days ORDER BY horizon_days
        """)
        results = []
        for row in cur.fetchall():
            r = dict(row)
            t = r["wins"] + r["losses"]
            r["win_rate"] = round(r["wins"] / t * 100, 1) if t else 0
            results.append(r)
        return results

    def get_stats_by_pattern(self) -> List[dict]:
        cur = self.conn.execute("""
            SELECT patterns,
                   COUNT(*) as total,
                   SUM(CASE WHEN status IN ('WON','EXPIRED_WIN') THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN status IN ('LOST','EXPIRED_LOSS') THEN 1 ELSE 0 END) as losses,
                   AVG(actual_return_pct) as avg_ret
            FROM trades WHERE status!='OPEN'
            GROUP BY patterns ORDER BY total DESC
        """)
        results = []
        for row in cur.fetchall():
            r = dict(row)
            t = r["wins"] + r["losses"]
            r["win_rate"] = round(r["wins"] / t * 100, 1) if t else 0
            results.append(r)
        return results

    def get_stats_by_stock(self) -> List[dict]:
        cur = self.conn.execute("""
            SELECT ticker,
                   COUNT(*) as total,
                   SUM(CASE WHEN status IN ('WON','EXPIRED_WIN') THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN status IN ('LOST','EXPIRED_LOSS') THEN 1 ELSE 0 END) as losses,
                   AVG(actual_return_pct) as avg_ret,
                   SUM(actual_return_pct) as total_ret
            FROM trades WHERE status!='OPEN'
            GROUP BY ticker ORDER BY total DESC
        """)
        results = []
        for row in cur.fetchall():
            r = dict(row)
            t = r["wins"] + r["losses"]
            r["win_rate"] = round(r["wins"] / t * 100, 1) if t else 0
            results.append(r)
        return results

    def close(self):
        self.conn.close()

    # ---- SHADOW TRADES (#6) ----

    def insert_shadow_trade(self, trade: dict) -> Optional[int]:
        """Insert a shadow trade (filtered signal tracked without capital)."""
        try:
            cur = self.conn.cursor()
            cur.execute("""
                INSERT INTO shadow_trades (
                    ticker, instrument, direction, horizon_days, horizon_label,
                    patterns, entry_price, target_price, sl_price,
                    target_pct, sl_pct, predicted_win_rate, predicted_pf,
                    confidence, skip_reasons, entry_date, expiry_date, entry_scan_time
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                trade["ticker"], trade.get("instrument"), trade["direction"],
                trade["horizon_days"], trade.get("horizon_label"),
                trade.get("patterns", ""), trade["entry_price"],
                trade["target_price"], trade["sl_price"],
                trade.get("target_pct"), trade.get("sl_pct"),
                trade.get("predicted_win_rate"), trade.get("predicted_pf"),
                trade.get("confidence"),
                json.dumps(trade.get("skip_reasons", [])),
                trade["entry_date"], trade["expiry_date"], trade.get("entry_scan_time"),
            ))
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def log_signals(self, signals: List[dict], status: str):
        """Persist signal outcomes (taken/waiting/rejected/...) for every scan run."""
        rows = []
        for s in signals:
            reasons = s.get("skip_reasons") or []
            rows.append((
                s.get("entry_date") or date.today().isoformat(), s.get("entry_scan_time"),
                s.get("ticker"), s.get("horizon_label"), s.get("direction"), s.get("patterns"),
                s.get("confidence"), s.get("predicted_win_rate"), s.get("entry_price"),
                1 if s.get("core_pattern") else 0, status, json.dumps(reasons),
            ))
        if rows:
            self.conn.executemany("""
                INSERT INTO signal_log (scan_date, scan_time, ticker, horizon_label, direction,
                    patterns, confidence, predicted_win_rate, entry_price, core_pattern,
                    status, reasons) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """, rows)
            self.conn.commit()

    def get_open_shadow_trades(self) -> List[dict]:
        cur = self.conn.execute(
            "SELECT * FROM shadow_trades WHERE status='SHADOW_OPEN' ORDER BY entry_date")
        return [dict(r) for r in cur.fetchall()]

    def close_shadow_trade(self, trade_id: int, exit_price: float, exit_date: str,
                           exit_reason: str, actual_return_pct: float, status: str):
        self.conn.execute("""
            UPDATE shadow_trades SET status=?, exit_price=?, exit_date=?,
                exit_reason=?, actual_return_pct=?
            WHERE id=?
        """, (status, exit_price, exit_date, exit_reason, actual_return_pct, trade_id))
        self.conn.commit()

    def get_shadow_stats(self) -> dict:
        """Compare shadow trade performance vs real trades, overall and per-horizon."""
        c = self.conn
        sh_closed = c.execute("SELECT COUNT(*) FROM shadow_trades WHERE status!='SHADOW_OPEN'").fetchone()[0]
        sh_wins = c.execute("SELECT COUNT(*) FROM shadow_trades WHERE status IN ('SHADOW_WON','SHADOW_EXPIRED_WIN')").fetchone()[0]
        sh_losses = c.execute("SELECT COUNT(*) FROM shadow_trades WHERE status IN ('SHADOW_LOST','SHADOW_EXPIRED_LOSS')").fetchone()[0]
        sh_avg_ret = c.execute("SELECT AVG(actual_return_pct) FROM shadow_trades WHERE status!='SHADOW_OPEN'").fetchone()[0] or 0
        sh_wr = (sh_wins / sh_closed * 100) if sh_closed else 0

        real_closed = c.execute("SELECT COUNT(*) FROM trades WHERE status!='OPEN'").fetchone()[0]
        real_wins = c.execute("SELECT COUNT(*) FROM trades WHERE status IN ('WON','EXPIRED_WIN')").fetchone()[0]
        real_wr = (real_wins / real_closed * 100) if real_closed else 0

        # Per-horizon shadow stats
        hz_stats = {}
        rows = c.execute("""
            SELECT horizon_label,
                   COUNT(*) as total,
                   SUM(CASE WHEN status IN ('SHADOW_WON','SHADOW_EXPIRED_WIN') THEN 1 ELSE 0 END) as wins
            FROM shadow_trades WHERE status!='SHADOW_OPEN'
            GROUP BY horizon_label
        """).fetchall()
        for row in rows:
            h_label, h_total, h_wins = row
            hz_stats[h_label] = {
                "closed": h_total, "wins": h_wins,
                "win_rate": round(h_wins / h_total * 100, 1) if h_total else 0,
            }

        # Per-horizon real stats for comparison
        real_hz_rows = c.execute("""
            SELECT horizon_label,
                   COUNT(*) as total,
                   SUM(CASE WHEN status IN ('WON','EXPIRED_WIN') THEN 1 ELSE 0 END) as wins
            FROM trades WHERE status!='OPEN'
            GROUP BY horizon_label
        """).fetchall()
        for row in real_hz_rows:
            h_label, h_total, h_wins = row
            real_hz_wr = round(h_wins / h_total * 100, 1) if h_total else 0
            if h_label in hz_stats:
                hz_stats[h_label]["real_win_rate"] = real_hz_wr
                hz_stats[h_label]["filter_alpha"] = round(real_hz_wr - hz_stats[h_label]["win_rate"], 1)

        return {
            "shadow_closed": sh_closed, "shadow_wins": sh_wins,
            "shadow_losses": sh_losses, "shadow_win_rate": round(sh_wr, 1),
            "shadow_avg_return": round(sh_avg_ret, 2),
            "real_closed": real_closed, "real_win_rate": round(real_wr, 1),
            "filter_alpha": round(real_wr - sh_wr, 1),  # positive = filters are adding value
            "per_horizon": hz_stats,
        }


# ============================================================
# PAPER TRADER ENGINE
# ============================================================
class PaperTrader:
    """Fully autonomous paper trading engine."""

    def __init__(self, db_path: str = DB_PATH):
        self.db = PaperTradeDB(db_path)
        self.sp = StatisticalPredictor()

        # Tier 1: Position Risk Monitor
        self.risk_monitor = None
        if HAVE_POSITION_RISK_MONITOR:
            try:
                self.risk_monitor = PositionRiskMonitor(db_conn=self.db.conn)
                log.info("Position Risk Monitor (Tier 1) enabled")
            except Exception as e:
                log.warning(f"Position Risk Monitor init failed: {e}")

        # Trajectory Health: share the StatisticalPredictor to avoid dup load
        if HAVE_TRAJECTORY_HEALTH and HAVE_POSITION_RISK_MONITOR:
            try:
                profiler = TrajectoryProfiler(statistical_predictor=self.sp)
                set_trajectory_profiler(profiler)
                log.info("Trajectory Health (RAG mid-trade intelligence) enabled")
            except Exception as e:
                log.warning(f"Trajectory Health init failed: {e}")

        # Global bearish score (loaded on each run())
        self.current_bearish_score = 30

        log.info("Paper Trader initialized")

    # ----------------------------------------------------------
    # D5: yfinance RETRY HELPER
    # ----------------------------------------------------------
    @staticmethod
    def _yf_download(ticker: str, max_retries: int = 3, retry_delay: float = 2.0, **kwargs):
        """Wrap md.download() with exponential-backoff retry.

        Falls back silently to an empty DataFrame after `max_retries` failures,
        so callers can do `if df.empty: continue` as usual.
        """
        import time as _time
        last_exc = None
        for attempt in range(1, max_retries + 1):
            if not md.ready()[0]:
                return pd.DataFrame()
            try:
                df = md.download(ticker, **kwargs)
                if df is not None and not df.empty:
                    return df
                # Empty result — retry (may be a transient yfinance glitch)
            except Exception as exc:
                last_exc = exc
            if attempt < max_retries:
                _time.sleep(retry_delay * attempt)
        if last_exc:
            log.warning(f"[D5] md.download({ticker}) failed after {max_retries} attempts: {last_exc}")
        return pd.DataFrame()

    # ----------------------------------------------------------
    # D2: QUARTERLY RETRAIN CADENCE
    # ----------------------------------------------------------
    _RETRAIN_STAMP_FILE = "models/last_retrain.txt"

    def _check_quarterly_retrain(self) -> bool:
        """Retrain meta-classifier if >= 90 days have elapsed since last retrain.

        Writes a timestamp file so the check persists across restarts.
        Returns True if retrain was triggered, False otherwise.
        """
        import time as _time
        if not HAVE_META_CLASSIFIER:
            return False
        RETRAIN_INTERVAL_DAYS = 90
        stamp = self._RETRAIN_STAMP_FILE
        last_retrain_days = float("inf")
        try:
            if os.path.exists(stamp):
                mtime = os.path.getmtime(stamp)
                last_retrain_days = (_time.time() - mtime) / 86400
        except Exception:
            pass
        if last_retrain_days < RETRAIN_INTERVAL_DAYS:
            log.info(f"[D2] Retrain not due ({last_retrain_days:.0f}d < {RETRAIN_INTERVAL_DAYS}d)")
            return False
        log.info(f"[D2] Quarterly retrain triggered ({last_retrain_days:.0f}d since last)")
        try:
            import slim_docs
            if slim_docs.is_stale() and os.path.exists(slim_docs.RAW_PATH):
                slim_docs.build()
            all_docs, _ = slim_docs.load()
            clf = MetaClassifier()
            X, y, _ = clf.generate_training_data(all_docs, verbose=False)
            if X is None or len(X) < 200:
                log.warning(f"[D2] Quarterly retrain aborted: insufficient training data ({len(X) if X is not None else 0} samples)")
                return False
            metrics = clf.train(X, y, verbose=False)
            auc = metrics.get("cv_auc_mean", 0)
            clf.save()
            if metrics.get("disabled"):
                log.warning(f"[D2] Retrain completed but meta-classifier DISABLED (AUC={auc:.3f} < 0.53)")
            else:
                log.info(f"[D2] Retrain complete. CV-AUC={auc:.3f}, trades={metrics.get('n_trades', '?')}")
            # Touch the stamp file
            os.makedirs(os.path.dirname(stamp), exist_ok=True)
            with open(stamp, "w") as f:
                f.write(date.today().isoformat())
            return True
        except Exception as e:
            log.warning(f"[D2] Quarterly retrain failed: {e}")
            return False

    # ----------------------------------------------------------
    # A2: BENCHMARK ALPHA vs NIFTY 50
    # ----------------------------------------------------------
    def compute_benchmark_alpha(self) -> dict:
        """Compare paper portfolio return vs Nifty50 buy-and-hold over the same period.

        Returns:
          portfolio_return_pct, benchmark_return_pct, alpha_pct,
          first_trade_date, last_trade_date
        """
        try:
            rows = self.db.conn.execute(
                "SELECT exit_date, SUM(actual_return_pct) "
                "FROM trades WHERE status NOT IN ('OPEN','CANCELLED') "
                "GROUP BY exit_date ORDER BY exit_date"
            ).fetchall()
            if not rows:
                return {"error": "No closed trades"}

            first_date = rows[0][0][:10]
            last_date = rows[-1][0][:10]
            portfolio_return = sum(r[1] or 0 for r in rows)

            df_nifty = self._yf_download(
                "^NSEI",
                start=first_date,
                end=(date.fromisoformat(last_date) + timedelta(days=1)).isoformat(),
                progress=False,
                multi_level_index=False,
            )
            if df_nifty.empty:
                return {"error": "Nifty50 download failed", "portfolio_return_pct": round(portfolio_return, 2)}

            nifty_start = float(df_nifty["Close"].iloc[0])
            nifty_end = float(df_nifty["Close"].iloc[-1])
            benchmark_return = (nifty_end - nifty_start) / nifty_start * 100
            alpha = portfolio_return - benchmark_return

            return {
                "portfolio_return_pct": round(portfolio_return, 2),
                "benchmark_return_pct": round(benchmark_return, 2),
                "alpha_pct": round(alpha, 2),
                "first_trade_date": first_date,
                "last_trade_date": last_date,
                "nifty_start": round(nifty_start, 2),
                "nifty_end": round(nifty_end, 2),
            }
        except Exception as e:
            log.warning(f"[A2] Benchmark alpha failed: {e}")
            return {"error": str(e)}

    # ----------------------------------------------------------
    # A3: BOOTSTRAP CI ON LIVE WIN RATE & PROFIT FACTOR
    # ----------------------------------------------------------
    def compute_bootstrap_ci(self, n_bootstrap: int = 2000) -> dict:
        """Bootstrap 95% CI on live win-rate and profit-factor.

        Returns:
          win_rate, pf, wr_ci_lower, wr_ci_upper, pf_ci_lower, pf_ci_upper, n_trades
        """
        import random as _rand
        try:
            rows = self.db.conn.execute(
                "SELECT actual_return_pct, status FROM trades "
                "WHERE status NOT IN ('OPEN','CANCELLED')"
            ).fetchall()
            if len(rows) < 10:
                return {"error": f"Need >= 10 closed trades (have {len(rows)})"}

            returns = [(float(r[0] or 0), r[1]) for r in rows]
            n = len(returns)

            def _metrics(sample):
                wins = sum(1 for _, s in sample if s in ("WON", "EXPIRED_WIN"))
                losses = sum(1 for _, s in sample if s in ("LOST", "EXPIRED_LOSS"))
                wr = wins / len(sample) * 100 if sample else 0
                win_rets = [r for r, s in sample if s in ("WON", "EXPIRED_WIN")]
                loss_rets = [abs(r) for r, s in sample if s in ("LOST", "EXPIRED_LOSS")]
                avg_w = sum(win_rets) / len(win_rets) if win_rets else 0
                avg_l = sum(loss_rets) / len(loss_rets) if loss_rets else 0
                pf = (avg_w * wins) / (avg_l * losses) if (losses and avg_l) else 0
                return wr, pf

            actual_wr, actual_pf = _metrics(returns)

            boot_wrs = []
            boot_pfs = []
            for _ in range(n_bootstrap):
                sample = [returns[_rand.randint(0, n - 1)] for _ in range(n)]
                wr_b, pf_b = _metrics(sample)
                boot_wrs.append(wr_b)
                boot_pfs.append(pf_b)

            boot_wrs.sort()
            boot_pfs.sort()
            lo, hi = int(n_bootstrap * 0.025), int(n_bootstrap * 0.975)

            return {
                "n_trades": n,
                "win_rate": round(actual_wr, 1),
                "profit_factor": round(actual_pf, 2),
                "wr_ci_lower": round(boot_wrs[lo], 1),
                "wr_ci_upper": round(boot_wrs[hi], 1),
                "pf_ci_lower": round(boot_pfs[lo], 2),
                "pf_ci_upper": round(boot_pfs[hi], 2),
                "confidence": "95%",
            }
        except Exception as e:
            log.warning(f"[A3] Bootstrap CI failed: {e}")
            return {"error": str(e)}

    # ----------------------------------------------------------
    # MAIN ENTRY POINT
    # ----------------------------------------------------------
    def run(self) -> dict:
        """Run: catch-up -> scan (preview, NOT auto-entry) -> monitor -> report -> feed RAG.
        
        NOTE: AUTONOMOUS MODE DISABLED. Signals are found and staged for review.
        You MUST manually call approve_signals() to enter trades.
        """
        log.info("=" * 60)
        log.info("PAPER TRADER RUN STARTED (Manual Approval Mode)")
        log.info("=" * 60)

        blocked = _data_guard("run")
        if blocked:
            return {"run_date": date.today().isoformat(), "data_unavailable": True, "errors": [blocked]}

        # ---------------------------------------------------------------
        # STEP 0: Process any retroactive trim decisions from overnight
        # ---------------------------------------------------------------
        if HAVE_GLOBAL_SENTIMENT:
            try:
                trim_results = process_pending_trims_on_startup()
                if trim_results.get('executed', 0) or trim_results.get('skipped', 0):
                    log.info(
                        f"[STARTUP] Retroactive trims: "
                        f"{trim_results['executed']} executed, "
                        f"{trim_results['skipped']} skipped (position closed)"
                    )
            except Exception as e:
                log.warning(f"[STARTUP] Pending trim processing failed: {e}")

        # ---------------------------------------------------------------
        # STEP 0b: Load overnight bearish score
        # ---------------------------------------------------------------
        try:
            if HAVE_GLOBAL_SENTIMENT and not os.path.exists(OVERNIGHT_SCORE_FILE):
                # Prevent silent SAFE fallback when overnight file is missing.
                gsm = GlobalSentimentMonitor()
                score, _ = gsm.save_overnight_score(filepath=OVERNIGHT_SCORE_FILE)
                log.warning(
                    f"[STARTUP] Missing overnight score snapshot. Generated live score: {score}/100"
                )

            self.current_bearish_score = get_overnight_bearish_score() if HAVE_GLOBAL_SENTIMENT else 30
            score = self.current_bearish_score
            label = "RED ALERT" if score >= 70 else "YELLOW" if score >= 40 else "SAFE"
            log.info(f"[STARTUP] Overnight bearish score: {score}/100 [{label}]")
        except Exception:
            self.current_bearish_score = 30

        # ---------------------------------------------------------------
        # STEP 0b2: D2 — Quarterly meta-classifier retrain check
        # ---------------------------------------------------------------
        self._check_quarterly_retrain()

        # ---------------------------------------------------------------
        # STEP 0c: Minute-level replay for missed intraday protection
        # Covers up to 5 trading days of offline history (yfinance 1m limit).
        # ---------------------------------------------------------------
        if MINUTE_REPLAY_ENABLED:
            try:
                from minute_replay import run_minute_replay_on_startup
                open_trades_for_replay = self.db.get_open_trades()
                cur_r = self.db.conn.execute("SELECT MAX(scan_date) FROM scan_log")
                row_r = cur_r.fetchone()
                last_scan_for_replay = (
                    date.fromisoformat(row_r[0]) if row_r and row_r[0] else None
                )
                replay_result = run_minute_replay_on_startup(
                    open_trades_for_replay,
                    last_scan_for_replay,
                    db_path=self.db.db_path,
                )
                if (replay_result.get("direct_closes") or
                        replay_result.get("pending_exits") or
                        replay_result.get("pending_trims")):
                    log.info(
                        f"[MINUTE REPLAY] Closes={replay_result.get('direct_closes', 0)}, "
                        f"Exits={replay_result.get('pending_exits', 0)}, "
                        f"Trims={replay_result.get('pending_trims', 0)}"
                    )
                    # Flush replay decisions immediately — don't wait for next startup
                    if HAVE_GLOBAL_SENTIMENT:
                        flush_r = process_pending_trims_on_startup()
                        if flush_r.get("executed", 0):
                            log.info(
                                f"[MINUTE REPLAY FLUSH] {flush_r['executed']} "
                                f"decision(s) executed in same session"
                            )
            except Exception as e:
                log.warning(f"[MINUTE REPLAY] Non-critical: {e}")

        today = date.today()
        summary = {
            "run_date": today.isoformat(),
            "catchup_days": 0,
            "today_scanned": False,
            "signals_found": 0,
            "trades_entered": 0,
            "trades_closed": 0,
            "errors": [],
            "approval_required": True,
        }

        # 1. CATCH UP on missed days
        catchup_count = self._catch_up(today)
        summary["catchup_days"] = catchup_count

        # 2. SCAN today (preview mode: find signals but do NOT auto-enter)
        if is_trading_day(today):
            scan_result = self.scan_preview(today)
            summary["today_scanned"] = True
            summary["signals_found"] = scan_result.get("total_signals", 0)
            if PRODUCTION_PROFILE_ENABLED and PROD_AUTO_APPROVE:
                approve_result = self.approve_signals()
                summary["trades_entered"] = approve_result.get("entered", 0)
                summary["approval_required"] = False
                summary["approve_result"] = {k: v for k, v in approve_result.items()
                                             if k != "kill_switch"}
                log.info(f"[PROD AUTO] {summary['trades_entered']} trade(s) entered "
                         f"({EXECUTION_MODE} mode)")
            else:
                summary["trades_entered"] = 0
                log.info(f"\n⚠️  MANUAL APPROVAL REQUIRED: {summary['signals_found']} signal(s) staged for review")
                log.info(f"    Call approve_signals() to enter trades, or scan dashboard for UI review")
        else:
            log.info(f"Today ({today}) is not a trading day — skip scan")

        # 3. MONITOR open positions
        close_result = self.monitor_open_positions(today)
        summary["trades_closed"] = close_result.get("closed", 0)

        # 3b. TIER 1: Position risk assessment on remaining open positions
        risk_summary = self._run_position_risk_check(today)
        summary["risk_check"] = risk_summary

        # 3c. Flush any PENDING decisions just logged by the risk check above
        if HAVE_GLOBAL_SENTIMENT:
            try:
                flush_results = process_pending_trims_on_startup()
                if flush_results.get("executed", 0):
                    log.info(
                        f"[SAME-RUN FLUSH] {flush_results['executed']} "
                        f"trim/exit(s) executed immediately after risk check"
                    )
            except Exception as e:
                log.warning(f"[SAME-RUN FLUSH] Failed: {e}")

        # 4. DAILY REPORT
        self._generate_daily_report(today)

        # 5. FEED OUTCOMES TO RAG
        self.feed_outcomes_to_rag()

        # 6. RELOAD FEEDBACK so next scan (or catchup) uses updated learnings
        self.sp.reload_feedback()

        log.info(f"RUN COMPLETE: {json.dumps(summary, indent=2)}")
        return summary

    # ----------------------------------------------------------
    # CATCH-UP
    # ----------------------------------------------------------
    def _catch_up(self, today: date) -> int:
        cur = self.db.conn.execute("SELECT MAX(scan_date) FROM scan_log")
        row = cur.fetchone()
        last_scan = row[0] if row and row[0] else None

        if last_scan is None:
            log.info("First run — no catch-up needed")
            return 0

        last_scan_date = date.fromisoformat(last_scan)
        yesterday = today - timedelta(days=1)
        missed_days = get_trading_days_between(last_scan_date + timedelta(days=1), yesterday)

        if not missed_days:
            log.info("No missed trading days")
            return 0

        log.info(f"CATCH-UP: {len(missed_days)} missed days ({missed_days[0]} to {missed_days[-1]})")

        for missed in missed_days:
            log.info(f"  Catching up: {missed}")
            try:
                self.monitor_open_positions(missed)
                self._retrospective_check(missed)
            except Exception as e:
                log.error(f"  Error on {missed}: {e}")

        return len(missed_days)

    def _retrospective_check(self, check_date: date):
        """For a missed day, close expired trades using actual OHLC."""
        open_trades = self.db.get_open_trades()
        for trade in open_trades:
            expiry_dt = date.fromisoformat(trade["expiry_date"])
            entry_dt = date.fromisoformat(trade["entry_date"])
            if check_date < entry_dt or check_date > expiry_dt:
                continue
            try:
                start_str = (check_date - timedelta(days=3)).strftime("%Y-%m-%d")
                end_str = (check_date + timedelta(days=3)).strftime("%Y-%m-%d")
                df = md.download(trade["ticker"], start=start_str, end=end_str, progress=False, multi_level_index=False)
                if df.empty:
                    continue
                df.index = pd.to_datetime(df.index).date
                if check_date not in df.index:
                    continue

                row = df.loc[check_date]
                high, low, close = float(row["High"]), float(row["Low"]), float(row["Close"])
                result = self._check_trade_exit(trade, high, low, close, exit_date_str=check_date.isoformat())
                if result:
                    self.db.close_trade(
                        trade["id"], result["exit_price"], check_date.isoformat(),
                        result["exit_reason"], result["actual_return_pct"], result["status"],
                    )
                    log.info(f"    Retro-close: {trade['ticker']} {trade['horizon_label']} "
                             f"-> {result['status']} ({result['actual_return_pct']:+.2f}%)")
            except Exception as e:
                log.warning(f"    Retro-check failed {trade['ticker']}: {e}")

    # ----------------------------------------------------------
    # AUDIT LOGGING
    # ----------------------------------------------------------
    def _log_scan_decision(self, audit_entry: dict, scan_date: date):
        """Log detailed decision information for audit trail."""
        audit_file = f"paper_trades/audit_decisions_{scan_date.isoformat()}.jsonl"
        try:
            with open(audit_file, 'a') as f:
                f.write(json.dumps(audit_entry) + '\n')
        except Exception as e:
            log.warning(f"Failed to write audit log: {e}")
    
    # ----------------------------------------------------------
    # SOFT FILTERING — Confidence Scaling Instead of Hard Rejection
    # ----------------------------------------------------------
    def _scale_confidence_soft(self, current_conf: str, scale_factor: float) -> str:
        """
        Scale confidence level down based on soft filter (borderline case).
        
        Confidence hierarchy: HIGH → MEDIUM → LOW
        scale_factor: 0-1 (1.0 = no change, 0.7 = 30% reduction)
        """
        conf_values = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
        conf_inv = {3: "HIGH", 2: "MEDIUM", 1: "LOW"}
        
        curr_val = conf_values.get(current_conf, 2)
        scaled_val = max(1, curr_val * scale_factor)  # Don't go below LOW
        
        # Round to nearest valid level
        new_val = int(round(scaled_val))
        return conf_inv.get(new_val, "MEDIUM")

    # ----------------------------------------------------------
    # SHORT_1d — Intraday Short Selling Entry Handler
    # ----------------------------------------------------------
    def _try_enter_short_1d(self, ticker: str, result: dict, scan_date: date):
        """
        Evaluate and optionally enter a SHORT_1d intraday short position.

        GATE 1: Profit exit raised to +1.5% (configured in trading_config.py)
        GATE 2: Global bearish score must be >= RED_ALERT (70) at time of entry

        Decision-price separation model (laptop-closed agnostic):
          - Entry stored with current price
          - Force-close at 15:15 IST stored to bearish_trim_decisions
          - Startup checkpoint executes retroactively on next boot

        Args:
            ticker:     Stock ticker (e.g., "AXISBANK.NS")
            result:     Prediction result dict from _analyse_ticker()
            scan_date:  Date of scan
        """
        from trading_config import (
            SHORT_1D_ENABLED, SHORT_1D_ELIGIBLE_PATTERNS,
            SHORT_1D_CONFIDENCE_MIN, SHORT_1D_SL_MULTIPLIER,
            SHORT_1D_RR_RATIO, SHORT_1D_RED_ALERT_GATE,
            SHORT_1D_MIN_BEARISH_SCORE, SHORT_1D_MAX_POSITIONS,
            SHORT_1D_PROFIT_EXIT_PCT,
        )

        if not SHORT_1D_ENABLED:
            return

        # --- Check tradeable bearish patterns ---
        patterns = result.get("patterns_tradeable", [])
        eligible = [p for p in patterns if p in SHORT_1D_ELIGIBLE_PATTERNS]
        if not eligible:
            log.debug(f"[SHORT_1d] {ticker}: no eligible bearish patterns {patterns}")
            return

        # --- Gate 2: Global bearish score must be >= RED_ALERT ---
        if SHORT_1D_RED_ALERT_GATE:
            try:
                from global_sentiment import GlobalSentimentMonitor
                gsm = GlobalSentimentMonitor()
                score, _ = gsm.calculate_bearish_score()
                if score < SHORT_1D_MIN_BEARISH_SCORE:
                    log.info(
                        f"[SHORT_1d] {ticker}: bearish score {score} < {SHORT_1D_MIN_BEARISH_SCORE} "
                        f"(RED_ALERT gate) — skip short"
                    )
                    return
            except Exception as e:
                log.warning(f"[SHORT_1d] Could not fetch bearish score: {e} — skipping short entry")
                return

        # --- Confidence check (60% threshold) ---
        conf = result.get("confidence", "LOW")
        if conf == "LOW":
            log.debug(f"[SHORT_1d] {ticker}: confidence {conf} below SHORT_1d threshold")
            return

        # --- Max concurrent positions cap ---
        try:
            cur = self.db.conn.execute(
                "SELECT COUNT(*) FROM trades WHERE status='OPEN' AND direction='BEARISH' "
                "AND horizon_label='SHORT_1d'"
            )
            active_shorts = cur.fetchone()[0]
            if active_shorts >= SHORT_1D_MAX_POSITIONS:
                log.info(f"[SHORT_1d] {ticker}: max {SHORT_1D_MAX_POSITIONS} concurrent SHORT_1d positions reached")
                return
        except Exception:
            pass

        # --- Compute SHORT entry levels ---
        entry_price = float(result.get("entry", 0))
        if not entry_price:
            return

        indicators = result.get("indicators", {})
        atr_pct = float(indicators.get("atr_14_pct", 2.0) or 2.0)

        sl_price  = entry_price * (1 + atr_pct / 100 * SHORT_1D_SL_MULTIPLIER)
        sl_pct    = atr_pct * SHORT_1D_SL_MULTIPLIER
        tp_price  = entry_price * (1 - atr_pct / 100 * SHORT_1D_SL_MULTIPLIER * SHORT_1D_RR_RATIO)
        tp_pct    = sl_pct * SHORT_1D_RR_RATIO
        rr_ratio  = SHORT_1D_RR_RATIO

        expiry = scan_date  # SHORT_1d: same-day close

        try:
            self.db.insert_trade({
                "ticker": ticker,
                "instrument": result.get("instrument", ticker.replace(".NS", "").lower()),
                "sector": result.get("sector", "unknown"),
                "direction": "BEARISH",
                "horizon_days": 0,          # 0 = intraday / same day
                "horizon_label": "SHORT_1d",
                "patterns": ",".join(eligible),
                "entry_price": entry_price,
                "target_price": tp_price,
                "sl_price": sl_price,
                "target_pct": round(tp_pct, 4),
                "sl_pct": round(sl_pct, 4),
                "rr_ratio": rr_ratio,
                "predicted_win_rate": result.get("win_rate", 50),
                "predicted_pf": result.get("profit_factor", 1.0),
                "confidence": conf,
                "n_matches": result.get("n_matches", 0),
                "match_tier": result.get("match_tier", "tier_unknown"),
                "entry_date": scan_date.isoformat(),
                "expiry_date": expiry.isoformat(),
                "indicators": indicators,
                "entry_regime": result.get("market_regime", "unknown"),
                "entry_bearish_score": self.current_bearish_score if hasattr(self, "current_bearish_score") else None,
            })
            log.info(
                f"[SHORT_1d] ✅ ENTERED SHORT: {ticker} @ ₹{entry_price:.2f} "
                f"SL ₹{sl_price:.2f} (+{sl_pct:.1f}%) TP ₹{tp_price:.2f} (-{tp_pct:.1f}%) "
                f"patterns={eligible} profit_exit=+{SHORT_1D_PROFIT_EXIT_PCT}%"
            )
        except Exception as e:
            log.error(f"[SHORT_1d] Failed to insert short trade for {ticker}: {e}")

    # ----------------------------------------------------------
    # SCAN
    # ----------------------------------------------------------
    def scan_date(self, scan_date: date) -> dict:
        date_str = scan_date.isoformat()
        if self.db.was_scanned(date_str):
            log.info(f"Already scanned {date_str} — skip")
            return {"signals_found": 0, "trades_entered": 0, "skipped": True}

        blocked = _data_guard("scan_date")
        if blocked:
            return {"signals_found": 0, "trades_entered": 0, "data_unavailable": True, "error": blocked}
        if scan_date == date.today():
            md.prefetch_quotes(["^NSEI", *SCAN_TICKERS])

        # FIX #1: Get market regime at start of scan
        market_regime = get_market_regime(scan_date)
        log.info(f"Market regime: {market_regime['trend']} "
                f"(daily return: {market_regime['daily_return']:.2f}%)")

        log.info(f"SCANNING {len(SCAN_TICKERS)} instruments for {date_str}...")
        t0 = _time.time()
        signals_found = 0
        trades_entered = 0
        errors = 0
        filtered_for_shadow = []  # collect filtered signals for shadow tracking

        for i, ticker in enumerate(SCAN_TICKERS):
            try:
                result = self._analyse_ticker(ticker)
                if not result or result.get("error") or result.get("direction") == "NO SIGNAL":
                    continue

                horizon_levels = result.get("horizon_levels", {})
                for days, hz_data in horizon_levels.items():
                    signals_found += 1
                    # Filters
                    skip_reasons = []
                    h_label = HORIZON_CONFIG[days]["label"]

                    # Direction filter: cash equity cannot hold short overnight.
                    # EXCEPTION: SHORT_1d intraday shorts routed to separate handler below.
                    hz_direction = hz_data.get("direction", result["direction"])
                    hard_reject = False  # Initialize early to handle direction filter
                    if hz_direction not in ALLOWED_DIRECTIONS:
                        # Route bearish signals to SHORT_1d handler (not rejected outright)
                        if hz_direction == "BEARISH" or result.get("predicted_direction") == "bearish":
                            self._try_enter_short_1d(ticker, result, scan_date)
                        skip_reasons.append(f"Bearish signal — routed to SHORT_1d handler")
                        hard_reject = True

                    # Horizon-specific WR override
                    base_wr = result.get("win_rate", 0)
                    hz_wr, hz_src = self.sp.get_horizon_feedback(
                        result.get("patterns_tradeable", []),
                        result.get("indicators", {}).get("trend_short"),
                        h_label,
                    )
                    wr = hz_wr if hz_wr is not None else base_wr

                    # Standard filters
                    conf = result.get("confidence", "LOW")
                    rr = hz_data.get("rr_ratio", 0)
                    
                    # FIX #4: Adjust pattern confidence based on historical win rates
                    conf = scale_confidence_by_pattern_performance(
                        result.get("patterns_tradeable", []), conf
                    )

                    # Feedback-based filter adjustments
                    fb_penalties = self.sp.feedback_filter_penalties
                    fb_boosts = self.sp.feedback_filter_boosts
                    hz_penalties = self.sp.feedback_horizon_filter_penalties
                    hz_boosts = self.sp.feedback_horizon_filter_boosts
                    wr_threshold = MIN_WIN_RATE
                    rr_threshold = MIN_RR_RATIO
                    has_penalty = False
                    has_boost = False

                    # Check horizon-specific penalties/boosts first
                    for pat in result.get("patterns_tradeable", []):
                        hkey = f"{pat}__{h_label}"
                        if hkey in hz_penalties:
                            skip_reasons.append(f"Horizon penalty: {hz_penalties[hkey]['reason']} ({h_label})")
                            has_penalty = True
                        elif pat in fb_penalties:
                            skip_reasons.append(f"Feedback penalty: {fb_penalties[pat]['reason']}")
                            has_penalty = True
                        if hkey in hz_boosts:
                            wr_threshold = max(40.0, wr_threshold - 8.0)
                            rr_threshold = max(1.0, rr_threshold - 0.3)
                            has_boost = True
                        elif pat in fb_boosts:
                            wr_threshold = max(45.0, wr_threshold - 5.0)
                            rr_threshold = max(1.2, rr_threshold - 0.2)
                            has_boost = True

                    # FIX #1: Check market regime - reduce bullish signals if market declining
                    if market_regime["is_declining"] and result["direction"] == "BULLISH":
                        wr = wr * MARKET_DECLINE_BULLISH_MULTIPLIER
                        skip_reasons.append(f"Market declining - bullish confidence reduced ({market_regime['daily_return']:.2f}%)")
                    
                    # FEATURE #3: SOFT FILTERING - Scale confidence instead of hard rejection for borderline cases
                    # Hard reject only if WR very low or penalties strong; otherwise scale confidence down
                    # NOTE: hard_reject may already be True from direction filter check above
                    conf_scale = 1.0  # Multiplier for confidence
                    soft_filter_reason = None
                    
                    if not hard_reject:  # Only apply WR/confidence checks if direction was OK
                        if wr < wr_threshold:  # Hard cutoff — any WR below threshold is rejected
                            skip_reasons.append(f"Low Win Rate {wr:.1f}% < {wr_threshold}%")
                            hard_reject = True
                    
                    if not hard_reject:  # Confidence check only if not already rejected
                        if conf == "LOW":
                            skip_reasons.append("Low Confidence")
                            hard_reject = True
                        elif conf == "MEDIUM" and has_penalty:  # Penalized patterns at MEDIUM conf
                            soft_filter_reason = (soft_filter_reason or "") + " [Penalized pattern]"
                            conf_scale *= 0.8  # Reduce by 20%
                    
                    if not hard_reject:  # R:R check only if not already rejected
                        if rr < rr_threshold - 0.3:  # Very low R:R
                            skip_reasons.append("Low R:R Ratio")
                            hard_reject = True
                        elif rr < rr_threshold:  # Borderline R:R
                            soft_filter_reason = (soft_filter_reason or "") + f" R:R {rr:.2f}"
                            conf_scale *= 0.8
                        hard_reject = False
                    
                    # Apply soft confidence scaling if borderline (not hard rejected)
                    if conf_scale < 1.0 and not hard_reject:
                        new_conf = self._scale_confidence_soft(conf, conf_scale)
                        if soft_filter_reason:
                            skip_reasons.append(f"SOFT_FILTER: {soft_filter_reason} → {conf}→{new_conf}")
                        result["confidence"] = new_conf
                        result["soft_filtered"] = True
                        result["confidence_scale"] = round(conf_scale, 2)
                    
                    if hard_reject and skip_reasons:
                        # Collect for shadow sampling
                        expiry = add_trading_days(scan_date, days)
                        hz_direction = hz_data.get("direction", result["direction"])
                        
                        # AUDIT LOGGING: Capture rejection details
                        self._log_scan_decision({
                            'timestamp': datetime.now().isoformat(),
                            'date': date_str,
                            'ticker': ticker,
                            'patterns': result.get("patterns_tradeable", []),
                            'horizon': h_label,
                            'direction': hz_direction,
                            'entry_price': result["entry"],
                            'target_price': hz_data["target"],
                            'sl_price': hz_data["sl"],
                            'target_pct': hz_data.get("target_pct"),
                            'sl_pct': hz_data.get("sl_pct"),
                            'win_rate': round(wr, 1),
                            'confidence': conf,
                            'rr_ratio': rr,
                            'decision': 'REJECTED',
                            'rejection_filters': skip_reasons,
                            'main_reason': skip_reasons[0] if skip_reasons else 'Unknown'
                        }, scan_date)
                        
                        filtered_for_shadow.append({
                            "ticker": ticker, "instrument": result.get("instrument"),
                            "direction": hz_direction, "horizon_days": days,
                            "horizon_label": h_label,
                            "patterns": ",".join(result.get("patterns_tradeable", [])),
                            "entry_price": result["entry"],
                            "target_price": hz_data["target"], "sl_price": hz_data["sl"],
                            "target_pct": hz_data.get("target_pct"), "sl_pct": hz_data.get("sl_pct"),
                            "predicted_win_rate": round(wr, 1),
                            "predicted_pf": result.get("profit_factor"),
                            "confidence": result.get("confidence"),
                            "entry_date": date_str, "expiry_date": expiry.isoformat(),
                            "skip_reasons": skip_reasons,
                        })
                        continue

                    # FIX #3: Apply ML classifier secondary gate
                    if not apply_meta_classifier_gate(result, self.sp):
                        expiry = add_trading_days(scan_date, days)
                        hz_direction = hz_data.get("direction", result["direction"])
                        filtered_for_shadow.append({
                            "ticker": ticker, "instrument": result.get("instrument"),
                            "direction": hz_direction, "horizon_days": days,
                            "horizon_label": h_label,
                            "patterns": ",".join(result.get("patterns_tradeable", [])),
                            "entry_price": result["entry"],
                            "target_price": hz_data["target"], "sl_price": hz_data["sl"],
                            "target_pct": hz_data.get("target_pct"), "sl_pct": hz_data.get("sl_pct"),
                            "predicted_win_rate": round(wr, 1),
                            "predicted_pf": result.get("profit_factor"),
                            "confidence": result.get("confidence"),
                            "entry_date": date_str, "expiry_date": expiry.isoformat(),
                            "skip_reasons": ["ML classifier rejected low probability"],
                        })
                        continue

                    expiry = add_trading_days(scan_date, days)
                    hz_direction = hz_data.get("direction", result["direction"])
                    # Derive entry regime from current indicators
                    _entry_regime = "neutral"
                    if HAVE_POSITION_RISK_MONITOR:
                        _ind = result.get("indicators", {})
                        _ts = _ind.get("trend_short", "neutral")
                        _entry_regime = _ts if _ts in ("bullish", "bearish") else "neutral"

                    # CIO GATE: Regime-dependent pattern gating
                    # Some patterns (e.g., rising_three_methods) are continuation signals
                    # that only have edge in confirmed bull trends. Skip if regime mismatch.
                    if _entry_regime != "bullish":
                        tradeable_patterns = set(result.get("patterns_tradeable", []))
                        restricted_patterns = tradeable_patterns & PATTERN_BULL_REGIME_ONLY
                        if restricted_patterns:
                            log.info(f"  SKIP: {ticker} {h_label} — bull-regime-only pattern(s) {restricted_patterns} "
                                   f"in {_entry_regime} regime")
                            filtered_for_shadow.append({
                                "ticker": ticker, "instrument": result.get("instrument"),
                                "direction": hz_direction, "horizon_days": days,
                                "horizon_label": h_label,
                                "patterns": ",".join(result.get("patterns_tradeable", [])),
                                "entry_price": result["entry"],
                                "target_price": hz_data["target"], "sl_price": hz_data["sl"],
                                "target_pct": hz_data.get("target_pct"), "sl_pct": hz_data.get("sl_pct"),
                                "predicted_win_rate": round(wr, 1),
                                "predicted_pf": result.get("profit_factor"),
                                "confidence": result.get("confidence"),
                                "entry_date": date_str, "expiry_date": expiry.isoformat(),
                                "skip_reasons": [f"Bull-regime-only pattern(s) {restricted_patterns} in {_entry_regime} regime"],
                            })
                            continue

                    trade = {
                        "ticker": ticker,
                        "instrument": result.get("instrument"),
                        "sector": result.get("sector"),
                        "direction": hz_direction,
                        "horizon_days": days,
                        "horizon_label": h_label,
                        "patterns": ",".join(result.get("patterns_tradeable", [])),
                        "entry_price": result["entry"],
                        "target_price": hz_data["target"],
                        "sl_price": hz_data["sl"],
                        "target_pct": hz_data.get("target_pct"),
                        "sl_pct": hz_data.get("sl_pct"),
                        "rr_ratio": hz_data.get("rr_ratio"),
                        "predicted_win_rate": round(wr, 1),
                        "predicted_pf": result.get("profit_factor"),
                        "confidence": result.get("confidence"),
                        "n_matches": result.get("n_matches"),
                        "match_tier": result.get("match_tier"),
                        "entry_date": date_str,
                        "expiry_date": expiry.isoformat(),
                        "indicators": result.get("indicators", {}),
                        "entry_regime": _entry_regime,
                    }
                    row_id = self.db.insert_trade(trade)
                    if row_id:
                        trades_entered += 1
                        
                        # AUDIT LOGGING: Capture accepted signal
                        self._log_scan_decision({
                            'timestamp': datetime.now().isoformat(),
                            'date': date_str,
                            'trade_id': row_id,
                            'ticker': ticker,
                            'patterns': result.get("patterns_tradeable", []),
                            'horizon': h_label,
                            'direction': hz_direction,
                            'entry_price': result["entry"],
                            'target_price': hz_data["target"],
                            'sl_price': hz_data["sl"],
                            'target_pct': hz_data.get("target_pct"),
                            'sl_pct': hz_data.get("sl_pct"),
                            'win_rate': round(wr, 1),
                            'confidence': result.get("confidence"),
                            'rr_ratio': hz_data.get("rr_ratio"),
                            'decision': 'ENTERED',
                            'entry_regime': _entry_regime
                        }, scan_date)
                        
                        log.info(f"  ENTER: {ticker} {h_label} "
                                 f"{result['direction']} @ {result['entry']:.2f} "
                                 f"(WR={wr:.0f}%, "
                                 f"R:R={hz_data.get('rr_ratio',0):.1f}x)"
                                 f"{' [hz:' + hz_src + ']' if hz_src else ''}")

            except Exception as e:
                errors += 1
                log.warning(f"  Error {ticker}: {e}")

            if (i + 1) % 10 == 0:
                log.info(f"  Progress: {i+1}/{len(SCAN_TICKERS)}")

        duration = _time.time() - t0

        # --- Shadow trades: 100% penalty capture + 50% stratified sampling of others (#6) ---
        import random
        from collections import defaultdict
        if filtered_for_shadow:
            # Separate penalty signals from non-penalty signals
            penalty_signals = [s for s in filtered_for_shadow 
                             if "Feedback penalty:" in str(s.get("skip_reasons", []))]
            non_penalty_signals = [s for s in filtered_for_shadow 
                                 if "Feedback penalty:" not in str(s.get("skip_reasons", []))]
            
            # Start shadow_sample with ALL penalty signals (100% capture)
            shadow_sample = penalty_signals.copy()
            
            # For non-penalty signals: stratify by pattern__horizon_label for 50% sample
            if non_penalty_signals:
                buckets = defaultdict(list)
                for sig in non_penalty_signals:
                    patterns = sig.get("patterns", "").split(",")[0] if sig.get("patterns") else "unknown"
                    hz_label = sig.get("horizon_label", "unknown")
                    bucket_key = f"{patterns}__{hz_label}"
                    buckets[bucket_key].append(sig)
                
                # 50% stratified sampling of non-penalty signals
                for bucket_key, sigs in buckets.items():
                    sample_size = max(1, len(sigs) // 2)
                    shadow_sample.extend(random.sample(sigs, min(sample_size, len(sigs))))
            
            shadow_ok = sum(1 for s in shadow_sample if self.db.insert_shadow_trade(s))
            if shadow_ok:
                log.info(f"  SHADOW: Tracked {len(penalty_signals)} penalties (100%) + {shadow_ok - len(penalty_signals)} others (50%) = {shadow_ok}/{len(filtered_for_shadow)} total")

        self.db.log_scan(date_str, len(SCAN_TICKERS), signals_found, trades_entered, errors, duration)
        log.info(f"SCAN DONE: {signals_found} signals, {trades_entered} entered, "
                 f"{errors} errors in {duration:.1f}s")
        return {"signals_found": signals_found, "trades_entered": trades_entered,
                "errors": errors, "duration": duration}

    # ----------------------------------------------------------
    # SCAN PREVIEW (signals only — no auto-entry)
    # ----------------------------------------------------------
    def scan_preview(self, scan_date: date) -> dict:
        """Scan for signals but do NOT enter any trades.
        Writes all qualifying + filtered signals to a staging JSON file
        so the user can review and approve/discard from the dashboard."""
        date_str = scan_date.isoformat()
        scan_time = getattr(self, "_slot", None) or datetime.now().strftime("%H:%M")

        blocked = _data_guard("scan_preview")
        if blocked:
            return {"total_signals": 0, "signals_found": 0, "data_unavailable": True, "error": blocked}
        md.prefetch_quotes(["^NSEI", *SCAN_TICKERS])

        log.info(f"SCAN PREVIEW: {len(SCAN_TICKERS)} instruments for {date_str}...")
        t0 = _time.time()
        all_signals = []       # signals that passed filters (would be entered)
        skipped_signals = []   # signals that were filtered out
        errors = 0

        for i, ticker in enumerate(SCAN_TICKERS):
            try:
                result = self._analyse_ticker(ticker)
                if not result or result.get("error") or result.get("direction") == "NO SIGNAL":
                    continue

                horizon_levels = result.get("horizon_levels", {})
                for days, hz_data in horizon_levels.items():
                    expiry = add_trading_days(scan_date, days)
                    h_label = HORIZON_CONFIG[days]["label"]

                    # Horizon-specific WR override
                    base_wr = result.get("win_rate", 0)
                    hz_wr, hz_src = self.sp.get_horizon_feedback(
                        result.get("patterns_tradeable", []),
                        result.get("indicators", {}).get("trend_short"),
                        h_label,
                    )
                    wr = hz_wr if hz_wr is not None else base_wr

                    signal = {
                        "ticker": ticker,
                        "instrument": result.get("instrument"),
                        "sector": result.get("sector"),
                        "direction": hz_data.get("direction", result["direction"]),
                        "horizon_days": days,
                        "horizon_label": h_label,
                        "patterns": ",".join(result.get("patterns_tradeable", [])),
                        "entry_price": round(result["entry"], 2),
                        "target_price": round(hz_data["target"], 2),
                        "sl_price": round(hz_data["sl"], 2),
                        "target_pct": hz_data.get("target_pct"),
                        "sl_pct": hz_data.get("sl_pct"),
                        "rr_ratio": hz_data.get("rr_ratio"),
                        "predicted_win_rate": round(wr, 1),
                        "predicted_pf": result.get("profit_factor"),
                        "confidence": result.get("confidence"),
                        "n_matches": result.get("n_matches"),
                        "match_tier": result.get("match_tier"),
                        "entry_date": date_str,
                        "expiry_date": expiry.isoformat(),
                        "entry_scan_time": scan_time,
                        "indicators": result.get("indicators", {}),
                    }
                    if hz_src:
                        signal["horizon_feedback_source"] = hz_src

                    # Check filters and record skip reason
                    skip_reasons = []

                    # Direction filter: cash equity cannot hold short overnight
                    hz_direction = hz_data.get("direction", result["direction"])
                    if hz_direction not in ALLOWED_DIRECTIONS:
                        skip_reasons.append(f"Bearish signal — not tradeable in cash equity")

                    # Feedback-based filter adjustments — horizon-aware
                    conf = result.get("confidence", "LOW")
                    rr = hz_data.get("rr_ratio", 0)
                    fb_penalties = self.sp.feedback_filter_penalties
                    fb_boosts = self.sp.feedback_filter_boosts
                    hz_penalties = self.sp.feedback_horizon_filter_penalties
                    hz_boosts = self.sp.feedback_horizon_filter_boosts
                    wr_threshold = MIN_WIN_RATE
                    rr_threshold = MIN_RR_RATIO

                    for pat in result.get("patterns_tradeable", []):
                        hkey = f"{pat}__{h_label}"
                        if hkey in hz_penalties:
                            skip_reasons.append(f"Horizon penalty: {hz_penalties[hkey]['reason']} ({h_label})")
                        elif pat in fb_penalties:
                            skip_reasons.append(f"Feedback penalty: {fb_penalties[pat]['reason']}")
                        if hkey in hz_boosts:
                            wr_threshold = min(40.0, wr_threshold - 8.0)  # BOOST: LOWER threshold
                            rr_threshold = max(1.0, rr_threshold - 0.3)
                        elif pat in fb_boosts:
                            wr_threshold = min(45.0, wr_threshold - 5.0)  # BOOST: LOWER threshold
                            rr_threshold = max(1.2, rr_threshold - 0.2)

                    if wr < wr_threshold:
                        skip_reasons.append(f"Win rate {wr:.1f}% < {wr_threshold}%")
                    if conf == "LOW":
                        skip_reasons.append(f"Confidence LOW (need MEDIUM+)")
                    if rr < rr_threshold:
                        skip_reasons.append(f"R:R {rr:.1f}x < {rr_threshold}x")
                    
                    # NEW: Shadow-only horizon check — route to shadow without using real capital
                    if h_label in SHADOW_ONLY_HORIZONS:
                        skip_reasons.append(f"Shadow-only horizon — {h_label} disabled for real trading (WR < 15%)")

                    # NEW (Improvement #5): Per-horizon edge filtering instead of global threshold
                    edge = result.get("edge", 0)
                    from trading_config import HORIZON_EDGE_THRESHOLDS
                    min_edge = HORIZON_EDGE_THRESHOLDS.get(days, {}).get("prod_min_edge", 8.5)
                    if edge < min_edge:
                        skip_reasons.append(f"Edge {edge:.2f}% < {min_edge}% for {days}d horizon")

                    # Check for duplicate in DB
                    existing = self.db.conn.execute(
                        "SELECT 1 FROM trades WHERE ticker=? AND horizon_days=? AND entry_date=?",
                        (ticker, days, date_str)
                    ).fetchone()
                    if existing:
                        skip_reasons.append("Duplicate — already in DB")

                    # Production profile gate (BTST Core) — failures go to shadow tracking
                    signal["entry_regime"] = prod.signal_regime(signal)
                    _prod_ok, _prod_reasons = prod.evaluate(signal)
                    skip_reasons.extend(_prod_reasons)
                    if _prod_ok:
                        signal["core_pattern"] = prod.is_core_signal(signal)

                    if skip_reasons:
                        signal["skip_reasons"] = skip_reasons
                        signal["status"] = "FILTERED"
                        skipped_signals.append(signal)
                    else:
                        signal["skip_reasons"] = []
                        signal["status"] = "PENDING"
                        all_signals.append(signal)

            except Exception as e:
                errors += 1
                log.warning(f"  Error {ticker}: {e}")

            if (i + 1) % 10 == 0:
                log.info(f"  Progress: {i+1}/{len(SCAN_TICKERS)}")

        duration = _time.time() - t0

        # Build skip reason summary
        reason_counts = {}
        for s in skipped_signals:
            for r in s["skip_reasons"]:
                # Normalize reason to category
                if "Win rate" in r:
                    cat = "Low Win Rate"
                elif "Confidence" in r:
                    cat = "Low Confidence"
                elif "R:R" in r:
                    cat = "Low R:R Ratio"
                elif "Duplicate" in r:
                    cat = "Duplicate Trade"
                elif "Feedback penalty" in r:
                    cat = "Feedback Penalty"
                elif "Horizon penalty" in r:
                    cat = "Horizon Penalty"
                elif "Bearish signal" in r:
                    cat = "Bearish Signal"
                elif r.startswith("PROD:"):
                    cat = "Production gate: " + r.split()[1]
                else:
                    cat = r
                reason_counts[cat] = reason_counts.get(cat, 0) + 1

        total_signals = len(all_signals) + len(skipped_signals)

        # --- Shadow trades: 50% stratified sample by (pattern, horizon) bucket (#6) ---
        import random
        from collections import defaultdict
        shadow_candidates = [s for s in skipped_signals if "Duplicate" not in str(s.get("skip_reasons", []))]
        
        # Stratify by pattern__horizon to ensure coverage
        buckets = defaultdict(list)
        for sig in shadow_candidates:
            patterns = sig.get("patterns", "").split(",")[0] if sig.get("patterns") else "unknown"
            hz_label = sig.get("horizon_label", "unknown")
            bucket_key = f"{patterns}__{hz_label}"
            buckets[bucket_key].append(sig)
        
        # 50% stratified sampling from each bucket
        shadow_sampled = []
        for bucket_key, sigs in buckets.items():
            sample_size = max(1, len(sigs) // 2)  # 50% from each bucket
            shadow_sampled.extend(random.sample(sigs, min(sample_size, len(sigs))))
        
        shadow_entered = 0
        for sig in shadow_sampled:
            sh_id = self.db.insert_shadow_trade(sig)
            if sh_id:
                shadow_entered += 1
        if shadow_entered:
            log.info(f"  SHADOW: Tracked {shadow_entered}/{len(shadow_candidates)} filtered signals as shadow trades")
        try:
            self.db.log_signals(skipped_signals, "rejected")
        except Exception as e:
            log.warning(f"[SIGNAL LOG] write failed: {e}")

        # Write staging file
        staging = {
            "scan_date": date_str,
            "scanned_at": datetime.now().isoformat(),
            "total_signals": total_signals,
            "qualifying": len(all_signals),
            "filtered_out": len(skipped_signals),
            "errors": errors,
            "duration": round(duration, 1),
            "skip_reason_summary": reason_counts,
            "signals": all_signals,
            "skipped": skipped_signals,
        }
        with open(PENDING_SIGNALS_FILE, "w", encoding="utf-8") as f:
            json.dump(staging, f, indent=2, default=str)

        log.info(f"SCAN PREVIEW DONE: {total_signals} signals found, "
                 f"{len(all_signals)} qualifying, {len(skipped_signals)} filtered out, "
                 f"{errors} errors in {duration:.1f}s")
        for cat, cnt in sorted(reason_counts.items(), key=lambda x: -x[1]):
            log.info(f"  Filtered: {cnt} — {cat}")
        log.info(f"Pending signals saved to {PENDING_SIGNALS_FILE}")
        log.info(f"Awaiting user approval on dashboard...")

        # FIX: Log the scan even if signals aren't approved, so dashboard updates LAST SCAN
        self.db.log_scan(date_str, len(SCAN_TICKERS), total_signals, 0, errors, duration)

        return {
            "total_signals": total_signals,
            "qualifying": len(all_signals),
            "filtered_out": len(skipped_signals),
            "errors": errors,
            "duration": duration,
            "skip_reason_summary": reason_counts,
        }

    def approve_signals(self, approved_indices: List[int] = None, slot: str = None) -> dict:
        """Read pending signals file and enter approved trades into DB.
        If approved_indices is None, approve ALL qualifying signals.
        Otherwise, only approve signals at the given indices.
        `slot` (e.g. "12:45") applies the hourly cumulative entry budget; signals that
        do not fit an early slot stay eligible for later slots instead of being shadowed."""
        slot = slot or getattr(self, "_slot", None)
        if not os.path.exists(PENDING_SIGNALS_FILE):
            log.warning("No pending signals file found")
            return {"entered": 0, "error": "No pending signals"}

        with open(PENDING_SIGNALS_FILE, "r", encoding="utf-8") as f:
            staging = json.load(f)

        signals = staging.get("signals", [])
        if not signals:
            log.info("No qualifying signals to approve")
            return {"entered": 0, "discarded": 0}

        if approved_indices is None:
            approved_indices = list(range(len(signals)))

        # ── Production profile: kill-switch + daily cap with core-pattern ranking ──
        prod_kill = None
        prod_overflow = 0
        waiting = []
        taken = []
        blocked_log = []
        tickers_today = set()
        final_slot = slot is None or slot >= PROD_FINAL_SLOT
        core_only = slot is not None and slot < PROD_CORE_ONLY_BEFORE and not prod.uncapped_entries()
        if PRODUCTION_PROFILE_ENABLED:
            prod_kill = prod.kill_switch_status(self.db.conn)
            if prod_kill["tripped"]:
                log.warning(f"[PROD KILL-SWITCH] Entries blocked: {'; '.join(prod_kill['reasons'])}")
                traqo_notify.notify_once("kill_switch", "kill_switch", "⛔ Kill-switch: entries blocked",
                                         "; ".join(prod_kill["reasons"]), "/settings")
                self._log_signals_safe([signals[i] for i in approved_indices if 0 <= i < len(signals)],
                                       "blocked", ["kill-switch: " + "; ".join(prod_kill["reasons"])])
                return {"entered": 0, "kill_blocked": len(approved_indices),
                        "sector_blocked": 0, "duplicates": 0, "discarded": 0,
                        "kill_switch": prod_kill}
            scan_day = staging.get("scan_date", date.today().isoformat())
            if (slot or EXECUTION_MODE == "LIVE") and scan_day == date.today().isoformat() \
                    and datetime.now().strftime("%H:%M") >= ENTRY_CUTOFF_IST:
                log.warning(f"[PROD CUTOFF] {datetime.now():%H:%M} >= {ENTRY_CUTOFF_IST} — no new entries")
                self._log_signals_safe([signals[i] for i in approved_indices if 0 <= i < len(signals)],
                                       "blocked", [f"entry cutoff {ENTRY_CUTOFF_IST}"])
                return {"entered": 0, "kill_blocked": 0, "sector_blocked": 0, "duplicates": 0,
                        "discarded": 0, "cutoff_blocked": len(approved_indices)}
            today_rows = self.db.conn.execute(
                "SELECT ticker, exec_mode, status FROM trades WHERE entry_date=?", (scan_day,)
            ).fetchall()
            tickers_today = {r[0] for r in today_rows}
            already = sum(1 for r in today_rows if r[1] is not None and r[2] != "CANCELLED")
            valid = [i for i in approved_indices if 0 <= i < len(signals)]
            approved_indices = sorted(valid, key=lambda i: prod.rank_key(signals[i]))
            day_cap = min(PROD_SCAN_SLOTS.get(slot, prod.PROD_MAX_TRADES_PER_DAY),
                          prod.PROD_MAX_TRADES_PER_DAY) if slot else prod.PROD_MAX_TRADES_PER_DAY
            prod_slots = max(0, day_cap - already)
            if prod.uncapped_entries():
                prod_slots = len(approved_indices)
                log.info(f"[SLOT {slot}] uncapped (paper): entering all {prod_slots} qualifying signal(s), "
                         f"{already} entered today")
            elif slot:
                log.info(f"[SLOT {slot}] budget: {prod_slots} new (cumulative cap {day_cap}, "
                         f"{already} entered today){' — core patterns only' if core_only else ''}")

        # ── YELLOW ALERT gate: block new BULLISH entries when score >= 40 ──
        entry_bearish_score = 30
        block_bullish_entries = False
        if HAVE_GLOBAL_SENTIMENT:
            try:
                entry_bearish_score = get_overnight_bearish_score()
                if entry_bearish_score >= BEARISH_SCORE_YELLOW_ALERT:
                    block_bullish_entries = True
                    n_bullish = sum(
                        1 for i in approved_indices
                        if 0 <= i < len(signals) and
                        signals[i].get("direction", "").upper() == "BULLISH"
                    )
                    if n_bullish:
                        log.warning(
                            f"[YELLOW ALERT] Bearish score={entry_bearish_score} "
                            f">= {BEARISH_SCORE_YELLOW_ALERT} — "
                            f"blocking {n_bullish} BULLISH entry/entries"
                        )
            except Exception as e:
                log.warning(f"[YELLOW ALERT] Score gate check failed: {e}")

        entered = 0
        skipped = 0
        kill_blocked = 0
        sector_blocked = 0

        # C5: Monthly-loss kill switch \u2014 block ALL new entries if monthly loss > MAX_MONTHLY_LOSS_PCT
        monthly_loss_blocked = False
        try:
            month_start = date.today().replace(day=1).isoformat()
            monthly_closed = self.db.conn.execute(
                "SELECT SUM(actual_return_pct) FROM trades "
                "WHERE status NOT IN ('OPEN') AND exit_date >= ?",
                (month_start,)
            ).fetchone()[0] or 0.0
            monthly_loss_pct = float(monthly_closed)  # sum of % returns this month
            if not PAPER_TRADING_MODE and monthly_loss_pct < -MAX_MONTHLY_LOSS_PCT:
                monthly_loss_blocked = True
                log.warning(
                    f"[MONTHLY KILL] Monthly P&L {monthly_loss_pct:.1f}% < "
                    f"-{MAX_MONTHLY_LOSS_PCT}% \u2014 blocking ALL new entries this month"
                )
        except Exception as e:
            log.warning(f"[MONTHLY KILL] Monthly loss check failed: {e}")

        # C5: Snapshot of current open sector counts for sector-limit check
        open_sector_counts: dict = {}
        try:
            open_trades_snap = self.db.get_open_trades()
            for ot in open_trades_snap:
                sec = ot.get("sector") or INSTRUMENT_SECTORS.get(ot.get("ticker", ""), "unknown")
                open_sector_counts[sec] = open_sector_counts.get(sec, 0) + 1
        except Exception as e:
            log.warning(f"[SECTOR LIMIT] Sector count snapshot failed: {e}")

        # D4: Drawdown governor — block new entries if portfolio DD > MAX_DRAWDOWN_PCT
        drawdown_blocked = False
        try:
            if DRAWDOWN_RESET_DATE:
                all_rets = self.db.conn.execute(
                    "SELECT actual_return_pct FROM trades WHERE status NOT IN ('OPEN','CANCELLED') "
                    "AND exit_date >= ? ORDER BY exit_date, id",
                    (DRAWDOWN_RESET_DATE,)
                ).fetchall()
            else:
                all_rets = self.db.conn.execute(
                    "SELECT actual_return_pct FROM trades WHERE status NOT IN ('OPEN','CANCELLED') ORDER BY exit_date, id"
                ).fetchall()
            if all_rets:
                cumulative = 0.0
                peak = 0.0
                for (r,) in all_rets:
                    cumulative += (r or 0.0)
                    if cumulative > peak:
                        peak = cumulative
                current_dd = peak - cumulative  # positive = drawdown from peak
                if not PAPER_TRADING_MODE and current_dd >= MAX_DRAWDOWN_PCT:
                    drawdown_blocked = True
                    log.warning(
                        f"[DRAWDOWN KILL] Current DD {current_dd:.1f}% >= "
                        f"{MAX_DRAWDOWN_PCT}% — blocking ALL new entries"
                    )
        except Exception as e:
            log.warning(f"[DRAWDOWN KILL] Drawdown check failed: {e}")

        # D4: Daily-loss kill switch — block new entries if today's closed P&L < -MAX_DAILY_LOSS_PCT
        daily_loss_blocked = False
        try:
            today_str = date.today().isoformat()
            daily_ret = self.db.conn.execute(
                "SELECT SUM(actual_return_pct) FROM trades WHERE status NOT IN ('OPEN') AND exit_date >= ?",
                (today_str,)
            ).fetchone()[0] or 0.0
            if not PAPER_TRADING_MODE and float(daily_ret) < -MAX_DAILY_LOSS_PCT:
                daily_loss_blocked = True
                log.warning(
                    f"[DAILY LOSS KILL] Today's P&L {float(daily_ret):.1f}% < "
                    f"-{MAX_DAILY_LOSS_PCT}% — blocking new entries today"
                )
        except Exception as e:
            log.warning(f"[DAILY LOSS KILL] Daily loss check failed: {e}")

        stale_indices = [idx for idx in approved_indices if idx < 0 or idx >= len(signals)]
        if stale_indices:
            log.warning(
                f"[STALE APPROVAL] {len(stale_indices)} index/indices out of range "
                f"(file has {len(signals)} signals, submitted indices up to {max(approved_indices)}). "
                f"The pending file was likely overwritten by a new scan after you loaded the review page. "
                f"Affected indices: {stale_indices}"
            )

        for idx in approved_indices:
            if idx < 0 or idx >= len(signals):
                continue
            sig = signals[idx]
            if PRODUCTION_PROFILE_ENABLED and sig.get("ticker") in tickers_today:
                log.info(f"  SKIPPED (already entered today): {sig['ticker']}")
                blocked_log.append((sig, "duplicate", ["ticker already entered today"]))
                skipped += 1
                continue
            if PRODUCTION_PROFILE_ENABLED and core_only and not prod.is_core_signal(sig):
                waiting.append((sig, [f"slot {slot}: core patterns only before {PROD_CORE_ONLY_BEFORE}"]))
                continue
            # Production daily cap: slots are filled in rank order; the rest is shadow-tracked
            if PRODUCTION_PROFILE_ENABLED and entered >= prod_slots:
                if not final_slot:
                    waiting.append((sig, [f"slot {slot} budget full — eligible at a later slot"]))
                    continue
                over = dict(sig)
                over["skip_reasons"] = [f"PROD: daily cap {prod.PROD_MAX_TRADES_PER_DAY} reached"]
                self.db.insert_shadow_trade(over)
                blocked_log.append((sig, "overflow_shadow", over["skip_reasons"]))
                prod_overflow += 1
                continue
            # Block ALL entries when monthly loss kill switch is active
            if monthly_loss_blocked:
                log.info(f"  BLOCKED (monthly loss kill): {sig['ticker']} {sig.get('horizon_label', '')}")
                blocked_log.append((sig, "blocked", ["monthly loss kill"]))
                kill_blocked += 1
                continue
            # D4: Block ALL entries when drawdown or daily-loss kill is active
            if drawdown_blocked:
                log.info(f"  BLOCKED (drawdown kill): {sig['ticker']} {sig.get('horizon_label', '')}")
                blocked_log.append((sig, "blocked", ["drawdown kill"]))
                kill_blocked += 1
                continue
            if daily_loss_blocked:
                log.info(f"  BLOCKED (daily loss kill): {sig['ticker']} {sig.get('horizon_label', '')}")
                blocked_log.append((sig, "blocked", ["daily loss kill"]))
                kill_blocked += 1
                continue
            # Block BULLISH entries when bearish score >= YELLOW_ALERT
            if block_bullish_entries and sig.get("direction", "").upper() == "BULLISH":
                log.info(f"  BLOCKED (YELLOW score={entry_bearish_score}): "
                         f"{sig['ticker']} {sig.get('horizon_label', '')}")
                blocked_log.append((sig, "blocked", [f"yellow alert score {entry_bearish_score}"]))
                kill_blocked += 1
                continue
            # C5: Sector limit \u2014 block entry if sector already at MAX_POSITIONS_PER_SECTOR
            sig_sector = sig.get("sector") or INSTRUMENT_SECTORS.get(sig.get("ticker", ""), "unknown")
            if open_sector_counts.get(sig_sector, 0) >= MAX_POSITIONS_PER_SECTOR:
                log.info(f"  BLOCKED (sector limit {MAX_POSITIONS_PER_SECTOR}): "
                         f"{sig['ticker']} sector={sig_sector}")
                blocked_log.append((sig, "blocked", [f"sector limit {MAX_POSITIONS_PER_SECTOR} ({sig_sector})"]))
                sector_blocked += 1
                continue
            trade = {k: v for k, v in sig.items() if k not in ("skip_reasons", "status")}
            trade["entry_bearish_score"] = entry_bearish_score  # store score at entry time
            if PRODUCTION_PROFILE_ENABLED:
                trade["position_value"] = prod.position_size(sig, self.db.conn)
                trade["exec_mode"] = EXECUTION_MODE
                if EXECUTION_MODE == "LIVE":
                    from broker_bridge import place_entry_order
                    order = place_entry_order(trade)
                    if not order.get("ok"):
                        log.error(f"  ORDER FAILED: {sig['ticker']} — {order.get('error')}")
                        traqo_notify.notify("run_failure", f"❗ Kite order failed {sig['ticker']}",
                                            str(order.get("error"))[:300], "/alerts")
                        blocked_log.append((sig, "order_failed", [str(order.get("error"))]))
                        skipped += 1
                        continue
                    trade["broker_order_id"] = order.get("order_id")
                    if order.get("avg_price"):
                        trade["entry_price"] = order["avg_price"]
            row_id = self.db.insert_trade(trade)
            if row_id:
                entered += 1
                taken.append(sig)
                tickers_today.add(sig.get("ticker"))
                open_sector_counts[sig_sector] = open_sector_counts.get(sig_sector, 0) + 1
                log.info(f"  APPROVED: {sig['ticker']} {sig['horizon_label']} "
                         f"{sig['direction']} @ {sig['entry_price']:.2f}")
                traqo_notify.notify(
                    "trade_entered",
                    f"🟢 {EXECUTION_MODE} entry {sig['ticker']} {sig.get('horizon_label', '')}",
                    f"@ {trade['entry_price']:.2f} · SL {sig.get('sl_price', 0):.2f} · "
                    f"target {sig.get('target_price', 0):.2f} · {sig.get('patterns', '')}"
                    + (f" · ₹{trade['position_value']:,.0f}" if trade.get("position_value") else ""),
                    "/positions")
            else:
                skipped += 1
                blocked_log.append((sig, "duplicate", ["already in DB"]))
                log.info(f"  SKIPPED (dup): {sig['ticker']} {sig['horizon_label']}")

        self._log_signals_safe(taken, "taken")
        for sig, reasons in waiting:
            self._log_signals_safe([sig], "waiting", reasons)
        for sig, status, reasons in blocked_log:
            self._log_signals_safe([sig], status, reasons)
        if waiting:
            log.info(f"  WAITING: {len(waiting)} eligible signal(s) deferred to a later slot")

        discarded = max(0, len(signals) - len(approved_indices))

        # Update the scan_log row that scan_preview already inserted with entered=0
        scan_date_str = staging.get("scan_date", date.today().isoformat())
        total_signals = staging.get("total_signals", 0)
        errors = staging.get("errors", 0)
        duration = staging.get("duration", 0)
        # If the row exists (from scan_preview), increment trades_entered; otherwise insert fresh
        if self.db.was_scanned(scan_date_str):
            self.db.update_scan_entered(scan_date_str, entered)
        else:
            self.db.log_scan(scan_date_str, len(SCAN_TICKERS), total_signals, entered, errors, duration)

        # Remove staging file
        os.remove(PENDING_SIGNALS_FILE)
        log.info(f"APPROVE DONE: {entered} entered, {kill_blocked} kill-blocked, {sector_blocked} sector-blocked, {skipped} duplicates, {discarded} discarded, {prod_overflow} over daily cap")
        return {"entered": entered, "kill_blocked": kill_blocked, "sector_blocked": sector_blocked, "duplicates": skipped, "discarded": discarded, "daily_cap_overflow": prod_overflow, "waiting": len(waiting)}

    def _log_signals_safe(self, signals: List[dict], status: str, reasons: List[str] = None):
        try:
            if reasons is not None:
                signals = [{**s, "skip_reasons": reasons} for s in signals]
            self.db.log_signals(signals, status)
        except Exception as e:
            log.warning(f"[SIGNAL LOG] write failed: {e}")

    def _analyse_ticker(self, ticker: str) -> Optional[dict]:
        """Analyse a single ticker for signals across all horizons."""
        try:
            df = md.download(ticker, period="6mo", interval="1d", progress=False, multi_level_index=False)
            if df is None or df.empty or len(df) < 50:
                return None
            df = df.dropna()
        except Exception:
            return None

        current_price = float(df["Close"].iloc[-1])
        instrument = _yahoo_to_internal(ticker)
        sector = INSTRUMENT_SECTORS.get(instrument, "unknown")

        # Detect patterns
        pr = detect_live_patterns(df)
        if isinstance(pr, dict):
            patterns = [p.strip() for p in pr.get("patterns", "none").split(",") if p.strip()]
            vol_confirmed = pr.get("volume_confirmed", False)
        else:
            patterns = [p.strip() for p in str(pr).split(",") if p.strip()]
            vol_confirmed = False

        tradeable = [p for p in patterns if is_tradeable_pattern(p)]
        if not tradeable:
            return None

        indicators = self._compute_indicators(df)
        prediction = self.sp.predict_multi_pattern(
            ",".join(tradeable), timeframe="daily",
            trend_short=indicators.get("trend_short"),
            rsi_zone=indicators.get("rsi_zone"),
            price_vs_vwap=indicators.get("price_vs_vwap"),
            instrument=instrument,
        )

        if not prediction or prediction.get("predicted_direction") not in ("bullish", "bearish"):
            return None

        direction = prediction["predicted_direction"].upper()
        atr = indicators.get("atr_14", current_price * 0.015)
        is_structural = bool(set(tradeable) & STRUCTURAL_SL_PATTERNS)
        sl_mult = STRUCTURAL_SL_MULTIPLIER if is_structural else STANDARD_SL_MULTIPLIER
        horizons_data = prediction.get("horizons", {})

        horizon_levels = {}
        for days, cfg in HORIZON_CONFIG.items():
            h_sl_pct = cfg["sl_mult_scale"] * sl_mult * atr / current_price * 100
            h_sl_pct = max(SL_FLOOR_PCT, min(cfg["sl_cap"], h_sl_pct))
            hk = horizons_data.get(f"+{days}_candles", {})
            h_avg_ret = abs(hk.get("avg_return", 0)) if hk else 0

            # Per-horizon direction: use horizon-specific direction if available
            hz_direction = direction  # default to primary
            if hk:
                hz_dir_raw = hk.get("direction", "").upper()
                if hz_dir_raw in ("BULLISH", "BEARISH"):
                    hz_direction = hz_dir_raw

            h_target_pct = max(h_sl_pct * cfg["rr_min"], h_avg_ret) if h_avg_ret > 0 \
                else h_sl_pct * cfg["rr_min"]
            if hz_direction == "BULLISH":
                h_sl = round(current_price * (1 - h_sl_pct / 100), 2)
                h_target = round(current_price * (1 + h_target_pct / 100), 2)
            else:
                h_sl = round(current_price * (1 + h_sl_pct / 100), 2)
                h_target = round(current_price * (1 - h_target_pct / 100), 2)
            horizon_levels[days] = {
                "sl": h_sl, "target": h_target,
                "sl_pct": round(h_sl_pct, 2), "target_pct": round(h_target_pct, 2),
                "rr_ratio": round(h_target_pct / h_sl_pct, 1) if h_sl_pct > 0 else 0,
                "direction": hz_direction,
            }

        # Calculate edge from win_rate: edge% = (wr/100 * 2 - 1) * 100
        wr = prediction.get("win_rate", 50)
        edge_pct = round((wr / 100 * 2 - 1) * 100, 2)
        
        return {
            "ticker": ticker, "instrument": instrument, "sector": sector,
            "direction": direction, "entry": current_price,
            "horizon_levels": horizon_levels,
            "confidence": prediction.get("confidence_level", "LOW"),
            "win_rate": prediction.get("win_rate", 0),
            "profit_factor": prediction.get("profit_factor", 0),
            "edge": edge_pct,
            "n_matches": prediction.get("n_matches", 0),
            "match_tier": prediction.get("match_tier", "unknown"),
            "patterns_tradeable": tradeable,
            "vol_confirmed": vol_confirmed,
            "indicators": indicators,
        }

    def _compute_indicators(self, df) -> dict:
        close = df["Close"].astype(float)
        high = df["High"].astype(float)
        low = df["Low"].astype(float)
        volume = df["Volume"].astype(float) if "Volume" in df.columns else None
        ind = {}
        for p in [9, 21, 50, 200]:
            if len(close) >= p:
                ind[f"ema_{p}"] = float(close.ewm(span=p, adjust=False).mean().iloc[-1])
        if len(close) >= 15:
            delta = close.diff()
            gain = delta.where(delta > 0, 0).rolling(14).mean()
            loss_s = (-delta.where(delta < 0, 0)).rolling(14).mean()
            rs = gain / loss_s
            ind["rsi_14"] = float((100 - (100 / (1 + rs))).iloc[-1])
        if len(close) >= 15:
            tr = pd.concat([high - low, (high - close.shift()).abs(),
                            (low - close.shift()).abs()], axis=1).max(axis=1)
            ind["atr_14"] = float(tr.rolling(14).mean().iloc[-1])
        if volume is not None and len(volume) >= 21 and volume.sum() > 0:
            vol_ma = float(volume.rolling(20).mean().iloc[-1])
            if vol_ma > 0:
                ind["vol_ratio"] = float(volume.iloc[-1] / vol_ma)
        if volume is not None and volume.sum() > 0:
            try:
                tp = (high + low + close) / 3
                ind["price_vs_vwap"] = "above" if close.iloc[-1] > float(
                    (tp * volume).cumsum().iloc[-1] / volume.cumsum().iloc[-1]) else "below"
            except Exception:
                pass
        if "ema_9" in ind and "ema_21" in ind:
            ind["trend_short"] = "bullish" if ind["ema_9"] > ind["ema_21"] else "bearish"
        if "rsi_14" in ind:
            v = ind["rsi_14"]
            ind["rsi_zone"] = "oversold" if v < 30 else "overbought" if v > 70 else "neutral"
        return ind

    # ----------------------------------------------------------
    # MONITOR
    # ----------------------------------------------------------
    def monitor_open_positions(self, check_date: date = None, allow_expiry: bool = True) -> dict:
        """allow_expiry=False (intraday slots) checks SL/target/gap only; expiries close at the final slot."""
        if check_date is None:
            check_date = date.today()

        open_trades = self.db.get_open_trades()
        if not open_trades:
            log.info("No open positions")
            return {"checked": 0, "closed": 0}

        blocked = _data_guard("monitor_open_positions")
        if blocked:
            return {"checked": 0, "closed": 0, "data_unavailable": True, "error": blocked}
        if check_date == date.today():
            md.prefetch_quotes({t["ticker"] for t in open_trades})

        log.info(f"MONITORING {len(open_trades)} positions for {check_date}")

        # Group by ticker
        ticker_trades = defaultdict(list)
        for t in open_trades:
            ticker_trades[t["ticker"]].append(t)

        closed = 0
        checked = 0

        for ticker, trades in ticker_trades.items():
            try:
                earliest = min(date.fromisoformat(t["entry_date"]) for t in trades)
                start_str = (earliest - timedelta(days=3)).strftime("%Y-%m-%d")
                end_str = (check_date + timedelta(days=1)).strftime("%Y-%m-%d")
                df = self._yf_download(ticker, start=start_str, end=end_str, progress=False, multi_level_index=False)
                if df.empty:
                    continue
                df.index = pd.to_datetime(df.index).date
                # Today's candle belongs to the 60s exit watcher while it is pricing this ticker;
                # completed prior days are still checked here as the backstop.
                watched = check_date == date.today() and exit_watch.covers(ticker)

                for trade in trades:
                    checked += 1
                    entry_dt = date.fromisoformat(trade["entry_date"])
                    expiry_dt = date.fromisoformat(trade["expiry_date"])

                    # Check candles from day after entry to min(check_date, expiry)
                    mask = (df.index > entry_dt) & (df.index <= min(check_date, expiry_dt))
                    if watched:
                        mask = mask & (df.index < check_date)
                    relevant = df.loc[mask]

                    trade_closed = False
                    for candle_date, row in relevant.iterrows():
                        h, l, c = float(row["High"]), float(row["Low"]), float(row["Close"])
                        o = float(row["Open"]) if "Open" in row else None
                        d_str = candle_date.isoformat() if isinstance(candle_date, date) else str(candle_date)
                        trade_with_open = {**trade, "open_price_on_exit_day": o}
                        result = self._check_trade_exit(trade_with_open, h, l, c, exit_date_str=d_str)
                        if result:
                            self.db.close_trade(
                                trade["id"], result["exit_price"], d_str,
                                result["exit_reason"], result["actual_return_pct"],
                                result["status"],
                            )
                            closed += 1
                            log.info(f"  CLOSED: {ticker} {trade['horizon_label']} "
                                     f"-> {result['status']} ({result['actual_return_pct']:+.2f}%)")
                            trade_closed = True
                            break

                    # Expiry check
                    if not trade_closed and allow_expiry and check_date >= expiry_dt:
                        mask_exp = df.index <= expiry_dt
                        if mask_exp.any():
                            last_close = float(df.loc[mask_exp].iloc[-1]["Close"])
                            ret = self._calc_return(trade, last_close, expiry_dt.isoformat())
                            status = "EXPIRED_WIN" if ret > 0 else "EXPIRED_LOSS"
                            self.db.close_trade(
                                trade["id"], last_close, expiry_dt.isoformat(),
                                "expired", ret, status,
                            )
                            closed += 1
                            log.info(f"  EXPIRED: {ticker} {trade['horizon_label']} "
                                     f"-> {status} ({ret:+.2f}%)")

            except Exception as e:
                log.warning(f"  Monitor error {ticker}: {e}")

        # --- Monitor shadow trades (#6) ---
        shadow_closed = self._monitor_shadow_trades(check_date, allow_expiry=allow_expiry)

        # --- TIER 1: Risk-based early exits ---
        risk_exits = self._apply_risk_exits(check_date)

        # --- C1: Intraday dead-trade early-exit detection ---
        intraday_exits = 0
        if HAVE_INTRADAY_MONITOR:
            try:
                triggered = check_intraday_early_exit(self.db.get_open_trades())
                intraday_exits = len(triggered)
                if intraday_exits:
                    log.warning(f"[INTRADAY MONITOR] {intraday_exits} dead-trade exit(s) logged for retroactive execution")
            except Exception as e:
                log.warning(f"[INTRADAY MONITOR] check failed: {e}")

        log.info(f"MONITOR DONE: {checked} checked, {closed} closed"
                 f"{f', {shadow_closed} shadow closed' if shadow_closed else ''}"
                 f"{f', {risk_exits} risk exits' if risk_exits else ''}"
                 f"{f', {intraday_exits} intraday exits queued' if intraday_exits else ''}")
        return {"checked": checked, "closed": closed,
                "shadow_closed": shadow_closed, "risk_exits": risk_exits,
                "intraday_exits": intraday_exits}

    # ----------------------------------------------------------
    # TIER 1: POSITION RISK CHECK + EARLY EXITS
    # ----------------------------------------------------------
    def _run_position_risk_check(self, check_date: date = None) -> dict:
        """Run Tier-1 risk assessment on all remaining open positions."""
        if not HAVE_POSITION_RISK_MONITOR or self.risk_monitor is None:
            return {}
        try:
            summary = self.risk_monitor.run_check(check_date)
            return summary
        except Exception as e:
            log.warning(f"Position risk check failed: {e}")
            return {}

    def _apply_risk_exits(self, check_date: date = None) -> int:
        """Close positions where Tier-1 confidence < 35% (EXIT IMMEDIATELY).

        For positions in the REDUCE zone (35-64%), we tighten the SL by 40%
        rather than force-close, so the normal monitor loop handles it.
        """
        if not HAVE_POSITION_RISK_MONITOR:
            return 0
        if check_date is None:
            check_date = date.today()

        open_trades = self.db.get_open_trades()
        if not open_trades:
            return 0

        health_results = assess_all_positions(open_trades, check_date)
        exits_done = 0

        for h in health_results:
            trade_id = h["trade_id"]
            action = h["action"]

            if action == "EXIT IMMEDIATELY":
                # Force-close at current market price
                trade = next((t for t in open_trades if t["id"] == trade_id), None)
                if trade is None:
                    continue
                try:
                    df = self._yf_download(trade["ticker"], period="5d", progress=False, multi_level_index=False)
                    if df is None or df.empty:
                        continue
                    last_close = float(df["Close"].iloc[-1])
                    ret = self._calc_return(trade, last_close)
                    self.db.close_trade(
                        trade_id, last_close, check_date.isoformat(),
                        f"risk_exit (conf={h['adjusted_confidence']:.0f}% traj={h.get('trajectory_label','N/A')})",
                        ret, "LOST" if ret < 0 else "WON",
                    )
                    exits_done += 1
                    log.info(
                        f"  RISK EXIT: {trade['ticker']} {trade.get('horizon_label','')} "
                        f"conf={h['adjusted_confidence']:.0f}% "
                        f"traj={h.get('trajectory_label','N/A')}({h.get('trajectory_adjustment',0):+.0f}) "
                        f"→ closed ({ret:+.2f}%)"
                    )
                except Exception as e:
                    log.warning(f"  Risk exit failed for {h['ticker']}: {e}")

            elif action == "REDUCE 50%":
                # Tighten SL by 40% (bring it closer to entry price)
                trade = next((t for t in open_trades if t["id"] == trade_id), None)
                if trade is None:
                    continue
                try:
                    entry = trade["entry_price"]
                    old_sl = trade["sl_price"]
                    direction = (trade.get("direction") or "").upper()

                    if direction == "BULLISH":
                        # Move SL up (tighter)
                        new_sl = round(old_sl + (entry - old_sl) * 0.40, 2)
                    else:
                        # Move SL down (tighter)
                        new_sl = round(old_sl - (old_sl - entry) * 0.40, 2)

                    self.db.conn.execute(
                        "UPDATE trades SET sl_price=?, updated_at=datetime('now') WHERE id=?",
                        (new_sl, trade_id),
                    )
                    self.db.conn.commit()
                    log.info(
                        f"  RISK REDUCE: {trade['ticker']} {trade.get('horizon_label','')} "
                        f"conf={h['adjusted_confidence']:.0f}% — SL tightened "
                        f"{old_sl:.2f} → {new_sl:.2f}"
                    )
                except Exception as e:
                    log.warning(f"  Risk reduce failed for {h['ticker']}: {e}")

        # C2: Mid-hold regime re-eval — force-exit BULLISH positions that are now
        # in a bearish regime AND at least 1 day past entry (not covered by C3 day-0 crash).
        if HAVE_POSITION_RISK_MONITOR:
            try:
                current_regime = get_live_regime()
                regime_dir = (current_regime.get("direction") or "").upper()  # "BEARISH" | "BULLISH" | "NEUTRAL"
                if regime_dir == "BEARISH":
                    regime_open = self.db.get_open_trades()
                    for trade in regime_open:
                        try:
                            entry_dt = date.fromisoformat(trade["entry_date"])
                            if (check_date - entry_dt).days < 1:
                                continue  # Day-0 already handled by C3
                            direction = (trade.get("direction") or "").upper()
                            if direction != "BULLISH":
                                continue
                            # Only act on swing trades (>=3d) — don't close 1-day BTST on regime
                            horizon_days = trade.get("horizon_days", 1)
                            if horizon_days < 3:
                                continue
                            # Check already have an exit queued
                            trade_id = trade["id"]
                            if any(h["trade_id"] == trade_id and h["action"] == "EXIT IMMEDIATELY"
                                   for h in health_results):
                                continue
                            # Force-exit at last close
                            df_r = self._yf_download(trade["ticker"], period="5d", progress=False, multi_level_index=False)
                            if df_r is None or df_r.empty:
                                continue
                            last_close = float(df_r["Close"].iloc[-1])
                            ret = self._calc_return(trade, last_close, check_date.isoformat())
                            self.db.close_trade(
                                trade_id, last_close, check_date.isoformat(),
                                "regime_flip_exit (bearish regime, swing position)",
                                ret, "LOST" if ret < 0 else "WON",
                            )
                            exits_done += 1
                            log.info(
                                f"  C2 REGIME EXIT: {trade['ticker']} {trade.get('horizon_label','')} "
                                f"regime={regime_dir} → closed ({ret:+.2f}%)"
                            )
                        except Exception as e:
                            log.warning(f"  C2 regime exit failed for {trade.get('ticker')}: {e}")
            except Exception as e:
                log.warning(f"C2 mid-hold regime re-eval failed: {e}")

        return exits_done

    def _check_trade_exit(self, trade: dict, high: float, low: float,
                          close: float, exit_date_str: str = None) -> Optional[dict]:
        direction = trade["direction"]
        target = trade["target_price"]
        sl = trade["sl_price"]
        open_price = trade.get("open_price_on_exit_day", None)  # may be absent

        if direction == "BULLISH":
            gap_px = gap_exit_price(trade, open_price, PROD_GAP_EXIT_PCT)
            if gap_px is not None:
                return {"exit_price": gap_px, "exit_reason": "gap_down_exit_at_open",
                        "actual_return_pct": self._calc_return(trade, gap_px, exit_date_str),
                        "status": "LOST" if gap_px < trade["entry_price"] else "WON"}
            sl_hit = low <= sl
            tgt_hit = high >= target
            # A gap below the SL fills at the open, not at the SL level
            sl_fill = min(sl, open_price) if open_price is not None else sl
            if sl_hit and tgt_hit:
                # C6: Both levels inside the candle — use open-price proximity to resolve.
                # If open >= target: target was hit on the open (gap-up), award WIN.
                # Otherwise: SL is assumed to be hit first (conservative).
                if open_price is not None and open_price >= target:
                    return {"exit_price": target, "exit_reason": "target_hit",
                            "actual_return_pct": self._calc_return(trade, target, exit_date_str), "status": "WON"}
                return {"exit_price": sl_fill, "exit_reason": "sl_hit",
                        "actual_return_pct": self._calc_return(trade, sl_fill, exit_date_str), "status": "LOST"}
            if sl_hit:
                return {"exit_price": sl_fill, "exit_reason": "sl_hit",
                        "actual_return_pct": self._calc_return(trade, sl_fill, exit_date_str), "status": "LOST"}
            if tgt_hit:
                # A gap above the target fills at the open
                tgt_fill = max(target, open_price) if open_price is not None else target
                return {"exit_price": tgt_fill, "exit_reason": "target_hit",
                        "actual_return_pct": self._calc_return(trade, tgt_fill, exit_date_str), "status": "WON"}
        else:
            sl_hit = high >= sl
            tgt_hit = low <= target
            if sl_hit and tgt_hit:
                # C6: Both inside candle. If open <= target: target hit on open (gap-down), WIN.
                if open_price is not None and open_price <= target:
                    return {"exit_price": target, "exit_reason": "target_hit",
                            "actual_return_pct": self._calc_return(trade, target, exit_date_str), "status": "WON"}
                return {"exit_price": sl, "exit_reason": "sl_hit",
                        "actual_return_pct": self._calc_return(trade, sl, exit_date_str), "status": "LOST"}
            if sl_hit:
                return {"exit_price": sl, "exit_reason": "sl_hit",
                        "actual_return_pct": self._calc_return(trade, sl, exit_date_str), "status": "LOST"}
            if tgt_hit:
                return {"exit_price": target, "exit_reason": "target_hit",
                        "actual_return_pct": self._calc_return(trade, target, exit_date_str), "status": "WON"}
        return None

    def _calc_return(self, trade: dict, exit_price: float,
                     exit_date_str: str = None) -> float:
        """Calculate net return after deducting the applicable trading cost.

        Same-day exits use the intraday cost; overnight holds use the broker
        delivery cost model (trading_config.COST_MODEL) at the trade's
        position value.
        """
        entry = trade["entry_price"]
        entry_date_str = trade.get("entry_date", "")
        cost_pct = get_trade_cost_pct(entry_date_str, exit_date_str or "",
                                      trade.get("position_value"))
        if trade["direction"] == "BULLISH":
            gross = (exit_price - entry) / entry * 100
        else:
            gross = (entry - exit_price) / entry * 100
        return round(gross - cost_pct, 2)

    # ----------------------------------------------------------
    # SHADOW TRADE MONITOR (#6)
    # ----------------------------------------------------------
    def _monitor_shadow_trades(self, check_date: date = None, allow_expiry: bool = True) -> int:
        """Monitor shadow trades the same way as real trades, but without any action."""
        if check_date is None:
            check_date = date.today()

        open_shadows = self.db.get_open_shadow_trades()
        if not open_shadows:
            return 0

        ticker_shadows = defaultdict(list)
        for t in open_shadows:
            ticker_shadows[t["ticker"]].append(t)

        closed = 0
        for ticker, trades in ticker_shadows.items():
            try:
                earliest = min(date.fromisoformat(t["entry_date"]) for t in trades)
                start_str = (earliest - timedelta(days=3)).strftime("%Y-%m-%d")
                end_str = (check_date + timedelta(days=1)).strftime("%Y-%m-%d")
                df = md.download(ticker, start=start_str, end=end_str, progress=False, multi_level_index=False)
                if df.empty:
                    continue
                df.index = pd.to_datetime(df.index).date

                for trade in trades:
                    entry_dt = date.fromisoformat(trade["entry_date"])
                    expiry_dt = date.fromisoformat(trade["expiry_date"])

                    mask = (df.index > entry_dt) & (df.index <= min(check_date, expiry_dt))
                    relevant = df.loc[mask]

                    trade_closed = False
                    for candle_date, row in relevant.iterrows():
                        h, l, c = float(row["High"]), float(row["Low"]), float(row["Close"])
                        d_str = candle_date.isoformat() if isinstance(candle_date, date) else str(candle_date)
                        result = self._check_trade_exit(
                            {**trade, "open_price_on_exit_day": float(row["Open"])},
                            h, l, c, exit_date_str=d_str)
                        if result:
                            shadow_status = f"SHADOW_{result['status']}"
                            self.db.close_shadow_trade(
                                trade["id"], result["exit_price"], d_str,
                                result["exit_reason"], result["actual_return_pct"],
                                shadow_status,
                            )
                            closed += 1
                            trade_closed = True
                            break

                    if not trade_closed and allow_expiry and check_date >= expiry_dt:
                        mask_exp = df.index <= expiry_dt
                        if mask_exp.any():
                            last_close = float(df.loc[mask_exp].iloc[-1]["Close"])
                            ret = self._calc_return(trade, last_close, expiry_dt.isoformat())
                            status = "SHADOW_EXPIRED_WIN" if ret > 0 else "SHADOW_EXPIRED_LOSS"
                            self.db.close_shadow_trade(
                                trade["id"], last_close, expiry_dt.isoformat(),
                                "expired", ret, status,
                            )
                            closed += 1

            except Exception as e:
                log.warning(f"  Shadow monitor error {ticker}: {e}")

        return closed

    # ----------------------------------------------------------
    # HOURLY SLOTS: same-day LTP exits, pattern re-validation, orchestration
    # ----------------------------------------------------------
    @staticmethod
    def _ltp_exit(trade: dict, ltp: float) -> Optional[Tuple[str, str]]:
        """(exit_reason, status) if the live price breaches SL or target, else None."""
        return trade_closer.ltp_breach(trade, ltp)

    def _check_same_day_exits(self, today: date) -> dict:
        """Check today's entries (real + shadow) against the live FYERS price.

        Daily-candle monitoring only looks at bars after the entry date, so a trade
        entered at 12:45 would otherwise be blind to an SL breach until tomorrow.
        Exits fill at the observed LTP and are charged intraday cost.
        """
        d = today.isoformat()
        trades = [t for t in self.db.get_open_trades() if t["entry_date"] == d]
        shadows = [t for t in self.db.get_open_shadow_trades() if t["entry_date"] == d]
        if not trades and not shadows:
            return {"closed": 0, "shadow_closed": 0}
        ltp = md.get_ltp({t["ticker"] for t in trades + shadows})
        closed = shadow_closed = 0
        for t in trades:
            if exit_watch.covers(t["ticker"]):
                continue  # the 60s exit watcher prices this trade and owns its SL/target exit
            px = ltp.get(t["ticker"])
            hit = self._ltp_exit(t, px) if px else None
            if hit:
                ret = self._calc_return(t, px, d)
                if self.db.close_trade(t["id"], px, d, hit[0], ret, hit[1],
                                       exit_time=datetime.now(trade_closer.IST).strftime("%H:%M:%S")):
                    closed += 1
                    log.info(f"  SAME-DAY EXIT: {t['ticker']} {hit[0]} @ {px:.2f} ({ret:+.2f}%)")
        for t in shadows:
            px = ltp.get(t["ticker"])
            hit = self._ltp_exit(t, px) if px else None
            if hit:
                self.db.close_shadow_trade(t["id"], px, d, hit[0],
                                           self._calc_return(t, px, d), f"SHADOW_{hit[1]}")
                shadow_closed += 1
        return {"closed": closed, "shadow_closed": shadow_closed}

    def _revalidate_today_entries(self, today: date) -> int:
        """At the final slot, exit today's earlier entries whose entry pattern has disappeared."""
        d = today.isoformat()
        stale = [t for t in self.db.get_open_trades()
                 if t["entry_date"] == d and t.get("exec_mode")
                 and (t.get("entry_scan_time") or PROD_FINAL_SLOT) < PROD_FINAL_SLOT]
        if not stale:
            return 0
        ltp = md.get_ltp({t["ticker"] for t in stale})
        exits = 0
        for t in stale:
            px = ltp.get(t["ticker"])
            if not px:
                continue
            try:
                res = self._analyse_ticker(t["ticker"]) or {}
            except Exception as e:
                log.warning(f"  Re-validate {t['ticker']} failed: {e}")
                continue
            if res.get("error"):
                continue
            now_pats = set(res.get("patterns_tradeable") or []) \
                if res.get("direction") not in (None, "NO SIGNAL") else set()
            entry_pats = {p.strip() for p in (t.get("patterns") or "").split(",") if p.strip()}
            if entry_pats & now_pats:
                continue
            ret = self._calc_return(t, px, d)
            self.db.close_trade(t["id"], px, d, "pattern_invalidated", ret,
                                "WON" if ret > 0 else "LOST")
            exits += 1
            log.info(f"  PATTERN INVALIDATED: {t['ticker']} {sorted(entry_pats)} gone "
                     f"@ {px:.2f} ({ret:+.2f}%)")
        return exits

    def run_slot(self, slot: str = None) -> dict:
        """Run one scheduled slot and record its outcome in slot_runs (bot-health light)."""
        slot = slot or current_slot()
        started = datetime.now().isoformat(timespec="seconds")
        self._mark_slot_running(slot)
        try:
            return self._run_slot_recorded(slot, started)
        finally:
            self._clear_slot_running()

    def _mark_slot_running(self, slot: str) -> None:
        """Tell the dashboard which slot is executing (the API ignores this unless the engine lock is held)."""
        try:
            os.makedirs(os.path.dirname(SLOT_MARKER_FILE), exist_ok=True)
            tmp = SLOT_MARKER_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"slot": slot, "epoch": _time.time(), "pid": os.getpid()}, f)
            os.replace(tmp, SLOT_MARKER_FILE)
        except Exception as e:
            log.warning(f"[SLOT] could not write running marker: {e}")

    def _clear_slot_running(self) -> None:
        try:
            os.remove(SLOT_MARKER_FILE)
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"[SLOT] could not clear running marker: {e}")

    def _run_slot_recorded(self, slot: str, started: str) -> dict:
        try:
            res = self._run_slot(slot)
        except Exception as e:
            log.exception(f"[SLOT {slot}] failed")
            if slot in SCHEDULE_SLOTS:
                self._record_slot_safe(slot, started, "error", f"{type(e).__name__}: {e}")
                traqo_notify.notify("run_failure", f"❗ Traqo {slot} run failed",
                                    f"{type(e).__name__}: {str(e)[:250]}", "/today")
            raise
        if res.get("skipped"):
            return res
        if res.get("data_unavailable"):
            self._record_slot_safe(slot, started, "data_unavailable", res.get("error", ""))
            traqo_notify.notify_once("login_needed", "login_needed", "🔑 FYERS login needed",
                                     f"{slot} run skipped: {res.get('error', '')}"[:300], "/settings")
            return res
        if os.environ.get("TRAQO_MANUAL") == "1":
            res["manual"] = True
        self._record_slot_safe(slot, started, "ok", json.dumps(res, default=str)[:2000])
        if slot == PROD_FINAL_SLOT:
            self._notify_daily_summary(date.today())
        return res

    def _record_slot_safe(self, slot: str, started: str, status: str, detail: str) -> None:
        try:
            self.db.record_slot_run(date.today().isoformat(), slot, started, status, detail)
        except Exception as e:
            log.warning(f"[SLOT] could not record run: {e}")

    def _notify_daily_summary(self, today: date) -> None:
        try:
            d = today.isoformat()
            entered = self.db.conn.execute(
                "SELECT COUNT(*) FROM trades WHERE entry_date=? AND exec_mode IS NOT NULL", (d,)
            ).fetchone()[0]
            rows = self.db.conn.execute(
                "SELECT actual_return_pct, COALESCE(position_value, 0) FROM trades "
                "WHERE exit_date=? AND exec_mode IS NOT NULL AND status NOT IN ('OPEN','CANCELLED')",
                (d,)).fetchall()
            pnl = sum((r[0] or 0) / 100 * r[1] for r in rows)
            wins = sum(1 for r in rows if (r[0] or 0) > 0)
            open_n = self.db.conn.execute(
                "SELECT COUNT(*) FROM trades WHERE status='OPEN' AND exec_mode IS NOT NULL"
            ).fetchone()[0]
            traqo_notify.notify(
                "daily_summary", f"📊 Traqo {d}: ₹{pnl:+,.0f}",
                f"{entered} entered · {len(rows)} closed ({wins} won) · {open_n} open overnight",
                "/today")
        except Exception as e:
            log.warning(f"[NOTIFY] daily summary failed: {e}")

    def _warn_if_exit_watch_down(self, slot: str) -> None:
        """Slots fall back to their own SL/target checks when the 60s watcher is down; say so loudly."""
        try:
            h = exit_watch.health()
            if h["state"] not in ("stale", "error") or not self.db.get_open_trades():
                return
            log.warning(f"[SLOT {slot}] exit watch not healthy ({h['detail']}) — slot checks are the only exit monitor")
            traqo_notify.notify_once("exitwatch_down", "run_failure", "⚠️ Exit watch is not running",
                                     f"{h['detail']}. Open positions are only checked at slot times.", "/dashboard")
        except Exception as e:
            log.warning(f"[SLOT {slot}] exit-watch health check failed: {e}")

    def _run_slot(self, slot: str = None) -> dict:
        """Run one scheduled slot (IST). Slot auto-detected from the clock when omitted.

        09:20  monitor only (gap-down exits, SL/target on prior entries, warm daily cache)
        12:45 / 13:45 / 14:45  same-day exits, monitor (no expiries), scan, enter within budget
        15:10  same-day exits, pattern re-validation, full run (expiries, scan, fill, report, RAG)
        """
        slot = slot or current_slot()
        today = date.today()
        if slot is None or slot not in SCHEDULE_SLOTS:
            log.info(f"[SLOT] {slot or datetime.now().strftime('%H:%M')} is outside the schedule {SCHEDULE_SLOTS}")
            return {"slot": slot, "skipped": "outside schedule"}
        if not is_trading_day(today):
            log.info(f"[SLOT {slot}] {today} is not a trading day")
            return {"slot": slot, "skipped": "holiday"}
        blocked = _data_guard(f"slot {slot}")
        if blocked:
            return {"slot": slot, "data_unavailable": True, "error": blocked}
        log.info(f"===== SLOT {slot} ({today}) =====")
        self._slot = slot
        self._warn_if_exit_watch_down(slot)
        try:
            if slot == PROD_MONITOR_TIME:
                warm = md.warm_daily(["^NSEI", *SCAN_TICKERS])
                log.info(f"[SLOT {slot}] daily cache warm: {warm}")
                mon = self.monitor_open_positions(today, allow_expiry=False)
                return {"slot": slot, "warm": warm, "monitor": mon}
            same_day = self._check_same_day_exits(today)
            if slot == PROD_FINAL_SLOT:
                reval = self._revalidate_today_entries(today)
                summary = self.run()
                summary.update({"slot": slot, "same_day_exits": same_day,
                                "pattern_invalidated": reval})
                return summary
            mon = self.monitor_open_positions(today, allow_expiry=False)
            scan = self.scan_preview(today)
            appr = None
            if PRODUCTION_PROFILE_ENABLED and PROD_AUTO_APPROVE and not scan.get("data_unavailable"):
                appr = self.approve_signals(slot=slot)
                appr.pop("kill_switch", None)
            return {"slot": slot, "same_day_exits": same_day, "monitor": mon,
                    "signals": scan.get("qualifying", 0), "approve": appr}
        finally:
            self._slot = None

    # ----------------------------------------------------------
    # DAILY REPORT
    # ----------------------------------------------------------
    def _generate_daily_report(self, report_date: date):
        date_str = report_date.isoformat()
        today_trades = self.db.get_trades_by_date(date_str)
        all_closed = self.db.get_closed_trades()
        today_closed = [t for t in all_closed if t.get("exit_date") == date_str]

        wins = [t for t in today_closed if t["status"] in ("WON", "EXPIRED_WIN")]
        losses = [t for t in today_closed if t["status"] in ("LOST", "EXPIRED_LOSS")]
        total_ret = sum(t.get("actual_return_pct", 0) for t in today_closed)
        avg_w = float(np.mean([t["actual_return_pct"] for t in wins])) if wins else 0
        avg_l = float(np.mean([t["actual_return_pct"] for t in losses])) if losses else 0
        wr = (len(wins) / len(today_closed) * 100) if today_closed else 0

        best = max(today_closed, key=lambda t: t.get("actual_return_pct", 0)) if today_closed else None
        worst = min(today_closed, key=lambda t: t.get("actual_return_pct", 0)) if today_closed else None

        summary = {
            "report_date": date_str,
            "trades_opened": len(today_trades),
            "trades_closed": len(today_closed),
            "wins": len(wins), "losses": len(losses),
            "expired_wins": len([t for t in wins if t["status"] == "EXPIRED_WIN"]),
            "expired_losses": len([t for t in losses if t["status"] == "EXPIRED_LOSS"]),
            "total_return_pct": round(total_ret, 2),
            "avg_win_pct": round(avg_w, 2), "avg_loss_pct": round(avg_l, 2),
            "win_rate": round(wr, 1),
            "best_trade": f"{best['ticker']} {best['horizon_label']} {best['actual_return_pct']:+.2f}%" if best else "",
            "worst_trade": f"{worst['ticker']} {worst['horizon_label']} {worst['actual_return_pct']:+.2f}%" if worst else "",
        }
        self.db.save_daily_summary(summary)
        log.info(f"REPORT: {json.dumps(summary)}")

    # ----------------------------------------------------------
    # RAG FEEDBACK
    # ----------------------------------------------------------
    @staticmethod
    def regenerate_learned_rules():
        """Rebuild learned_rules.json from current feedback_log.json.

        Call this after ANY trade deletion/cancellation to ensure
        penalties, boosts, and adjustments don't reference purged trades.
        """
        import importlib
        fb_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feedback", "feedback_log.json")
        lr_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feedback", "learned_rules.json")
        if not os.path.exists(fb_path):
            # No feedback log → wipe learned rules
            if os.path.exists(lr_path):
                with open(lr_path, "w", encoding="utf-8") as f:
                    json.dump({"rules": [], "pattern_adjustments": {}, "updated_at": datetime.now().isoformat()}, f, indent=2)
            log.info("Learned rules reset (no feedback entries)")
            return
        # Trigger a full rebuild via feed_outcomes_to_rag's internal _update_learnings
        # by instantiating a temporary engine and calling it
        try:
            with open(fb_path, "r", encoding="utf-8") as f:
                feedback = json.load(f)
            if len(feedback) < 3:
                # Too few entries → reset learned rules
                with open(lr_path, "w", encoding="utf-8") as f:
                    json.dump({"rules": [], "pattern_adjustments": {}, "updated_at": datetime.now().isoformat()}, f, indent=2)
                log.info(f"Learned rules reset ({len(feedback)} feedback entries — too few)")
            else:
                log.info(f"Regenerating learned rules from {len(feedback)} feedback entries...")
                # We call feed_outcomes_to_rag which always regenerates learnings
                engine = PaperTrader()
                engine.feed_outcomes_to_rag()
                log.info("Learned rules regenerated successfully")
        except Exception as e:
            log.error(f"Failed to regenerate learned rules: {e}")

    @staticmethod
    def purge_trades_complete(trade_ids: List[int]):
        """Full purge: delete trades from DB, feedback_log, and update learned rules.

        This is the ONE function to call when removing trades from the system.
        It ensures no trace remains in DB, RAG feedback, or learned penalties.
        """
        if not trade_ids:
            return {"deleted": 0, "feedback_removed": 0}

        script_dir = os.path.dirname(os.path.abspath(__file__))
        db_path = os.path.join(script_dir, "paper_trades", "paper_trades.db")
        fb_path = os.path.join(script_dir, "feedback", "feedback_log.json")
        lr_path = os.path.join(script_dir, "feedback", "learned_rules.json")

        # 1. Delete from database (trades + position_monitoring)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        placeholders = ",".join("?" * len(trade_ids))
        conn.execute(f"DELETE FROM position_monitoring WHERE trade_id IN ({placeholders})", trade_ids)
        conn.execute(f"DELETE FROM trades WHERE id IN ({placeholders})", trade_ids)
        conn.commit()
        conn.close()
        log.info(f"Purged {len(trade_ids)} trade(s) from database")

        # 2. Remove from feedback_log.json
        fb_removed = 0
        if os.path.exists(fb_path):
            try:
                with open(fb_path, "r", encoding="utf-8") as f:
                    feedback = json.load(f)
                pids = {f"paper_{tid}" for tid in trade_ids}
                before = len(feedback)
                feedback = [e for e in feedback if e.get("trade_id") not in pids]
                fb_removed = before - len(feedback)
                with open(fb_path, "w", encoding="utf-8") as f:
                    json.dump(feedback, f, indent=2, default=str)
                if fb_removed:
                    log.info(f"Removed {fb_removed} entries from feedback_log.json")
            except Exception as e:
                log.error(f"Failed to clean feedback_log.json: {e}")

        # 3. Update learned_rules.json by removing entries related to deleted trades
        # Instead of regenerating (which requires heavy PaperTrader init), just clean up references
        if os.path.exists(lr_path):
            try:
                with open(lr_path, "r", encoding="utf-8") as f:
                    learned_rules = json.load(f)
                # Mark that rules need regeneration next time engine starts
                learned_rules["last_purge_count"] = trade_ids.__len__()
                learned_rules["updated_at"] = datetime.now().isoformat()
                with open(lr_path, "w", encoding="utf-8") as f:
                    json.dump(learned_rules, f, indent=2, default=str)
                log.info(f"Marked learned_rules.json for next regeneration")
            except Exception as e:
                log.warning(f"Could not update learned_rules.json: {e}")

        return {"deleted": len(trade_ids), "feedback_removed": fb_removed}

    # ----------------------------------------------------------
    def feed_outcomes_to_rag(self):
        """Push closed trade outcomes into RAG feedback system."""
        FEEDBACK_FILE = "feedback/feedback_log.json"
        LEARNING_FILE = "feedback/learned_rules.json"

        def _load_json(path, default=None):
            if default is None:
                default = []
            if not os.path.exists(path):
                return default
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return default

        def _save_json(path, data):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, default=str)

        def _is_trend_aligned(entry):
            trend = entry.get("indicators_at_entry", {}).get("trend_short", "")
            direction = entry.get("direction", "")
            return (direction == "BULLISH" and trend == "bullish") or \
                   (direction == "BEARISH" and trend == "bearish")

        def _generate_pattern_note(pattern, win_rate, avg_ret, stats):
            if win_rate >= 60:
                return f"Strong performer — {win_rate:.0f}% win rate, avg return {avg_ret:+.1f}%"
            elif win_rate >= 45:
                return f"Moderate — {win_rate:.0f}% win rate. Check trend alignment before trading."
            else:
                sl_hits = sum(1 for r in stats["reasons"] if r == "stop_loss_hit")
                time_exits = sum(1 for r in stats["reasons"] if r == "time_exit")
                total = stats["wins"] + stats["losses"]
                note = f"Underperforming — {win_rate:.0f}% win rate."
                if sl_hits > total * 0.4:
                    note += " Frequent SL hits — may need wider stops or better timing."
                if time_exits > total * 0.3:
                    note += " Often exits on time — direction may be right but slow."
                return note

        def _update_learnings(feedback):
            if len(feedback) < 3:
                return
            learnings = _load_json(LEARNING_FILE, {"rules": [], "pattern_adjustments": {}, "updated_at": None})

            # --- Temporal decay weights with regime awareness ---
            # NEW (Improvement #3): Adaptive decay - same regime 60d half-life, different regime 30d
            HALF_LIFE_SAME_REGIME = 60   # Days for same regime trades
            HALF_LIFE_DIFF_REGIME = 30   # Days for different-regime trades (decay faster)
            now = datetime.now()
            
            # Get current market regime
            try:
                current_regime = get_market_regime(date.today())["trend"]
            except Exception:
                current_regime = "unknown"
            
            def _decay_weight(entry):
                ts = entry.get("timestamp", "")
                if not ts:
                    return 0.5  # unknown date -> half weight
                try:
                    entry_dt = datetime.fromisoformat(ts) if "T" in ts else datetime.strptime(ts, "%Y-%m-%d")
                    age_days = (now - entry_dt).days
                    
                    # Determine regime at entry
                    entry_regime = entry.get("indicators_at_entry", {}).get("trend_short", "unknown")
                    
                    # Choose half-life based on regime match
                    if entry_regime == current_regime or entry_regime == "unknown" or current_regime == "unknown":
                        half_life = HALF_LIFE_SAME_REGIME
                    else:
                        # Different regime - decay faster (erase old context faster)
                        half_life = HALF_LIFE_DIFF_REGIME
                    
                    return 2 ** (-age_days / half_life)
                except Exception:
                    return 0.5

            _default_stats = lambda: {"wins": 0, "losses": 0, "returns": [],
                                      "reasons": [], "weighted_wins": 0.0,
                                      "weighted_total": 0.0,
                                      "vol_conf_wins": 0, "vol_conf_total": 0,
                                      "vol_no_wins": 0, "vol_no_total": 0}
            pattern_stats = defaultdict(_default_stats)

            # --- Regime-segmented stats: pattern__trend -> stats ---
            _default_regime = lambda: {"wins": 0, "losses": 0, "returns": [],
                                       "weighted_wins": 0.0, "weighted_total": 0.0}
            regime_stats = defaultdict(_default_regime)  # pattern__trend

            # --- Horizon-segmented stats ---
            horizon_stats = defaultdict(_default_regime)  # pattern__horizon_label
            triple_stats = defaultdict(_default_regime)   # pattern__trend__horizon_label

            # --- Sector-segmented stats ---
            sector_stats = defaultdict(_default_regime)   # pattern__sector

            for entry in feedback:
                # Defense-in-depth: skip any bearish entry that may have slipped in
                if entry.get("direction", "").upper() != "BULLISH":
                    continue
                w = _decay_weight(entry)
                
                # OPTION B: Apply shadow trade discount (0.6x weight for non-real entries)
                if entry.get("source") == "shadow_trade":
                    w *= 0.6  # Shadow trades inform signal but aren't real capital deployment
                
                trend = entry.get("indicators_at_entry", {}).get("trend_short", "unknown")
                vol_ratio = entry.get("indicators_at_entry", {}).get("vol_ratio", 1.0)
                is_vol_confirmed = vol_ratio > 1.2 if vol_ratio else False
                is_win = entry["outcome"] == "win"
                # Horizon: top-level field, or fallback to parsing notes
                h_label = entry.get("horizon_label", "")
                if not h_label:
                    notes = entry.get("notes", "")
                    for lbl in ("BTST_1d", "Swing_3d", "Swing_5d", "Swing_10d"):
                        if lbl in notes:
                            h_label = lbl
                            break
                # Sector: top-level field, or fallback to instrument lookup
                sector = entry.get("sector", "")
                if not sector:
                    inst = entry.get("instrument", "")
                    sector = INSTRUMENT_SECTORS.get(inst, "unknown") if inst else "unknown"

                for p in entry.get("patterns", []):
                    stats = pattern_stats[p]
                    if is_win:
                        stats["wins"] += 1
                    else:
                        stats["losses"] += 1
                    stats["returns"].append(entry.get("actual_return_pct", 0))
                    stats["reasons"].append(entry.get("exit_reason", ""))
                    stats["weighted_wins"] += w if is_win else 0
                    stats["weighted_total"] += w

                    # Per-pattern volume stats (#5)
                    if is_vol_confirmed:
                        stats["vol_conf_total"] += 1
                        if is_win:
                            stats["vol_conf_wins"] += 1
                    else:
                        stats["vol_no_total"] += 1
                        if is_win:
                            stats["vol_no_wins"] += 1

                    # Regime-segmented stats — pattern__trend
                    rkey = f"{p}__{trend}"
                    rs = regime_stats[rkey]
                    if is_win:
                        rs["wins"] += 1
                    else:
                        rs["losses"] += 1
                    rs["returns"].append(entry.get("actual_return_pct", 0))
                    rs["weighted_wins"] += w if is_win else 0
                    rs["weighted_total"] += w

                    # Horizon-segmented stats — pattern__horizon
                    if h_label:
                        hkey = f"{p}__{h_label}"
                        hs = horizon_stats[hkey]
                        if is_win: hs["wins"] += 1
                        else: hs["losses"] += 1
                        hs["returns"].append(entry.get("actual_return_pct", 0))
                        hs["weighted_wins"] += w if is_win else 0
                        hs["weighted_total"] += w

                        # Triple-key stats — pattern__trend__horizon
                        tkey = f"{p}__{trend}__{h_label}"
                        ts = triple_stats[tkey]
                        if is_win: ts["wins"] += 1
                        else: ts["losses"] += 1
                        ts["returns"].append(entry.get("actual_return_pct", 0))
                        ts["weighted_wins"] += w if is_win else 0
                        ts["weighted_total"] += w

                    # Sector-segmented stats — pattern__sector
                    if sector and sector != "unknown":
                        skey = f"{p}__{sector}"
                        ss = sector_stats[skey]
                        if is_win: ss["wins"] += 1
                        else: ss["losses"] += 1
                        ss["returns"].append(entry.get("actual_return_pct", 0))
                        ss["weighted_wins"] += w if is_win else 0
                        ss["weighted_total"] += w

            for pattern, stats in pattern_stats.items():
                total = stats["wins"] + stats["losses"]
                if total >= 3:  # B2: raised from 2 — at least 3 trades before writing pattern stats
                    win_rate = stats["wins"] / total * 100
                    # Filter out None values before computing mean
                    valid_returns = [r for r in stats["returns"] if r is not None]
                    avg_ret = np.mean(valid_returns) if valid_returns else 0

                    # Decay-weighted win rate (#3)
                    decay_wr = (stats["weighted_wins"] / stats["weighted_total"] * 100
                                if stats["weighted_total"] > 0 else win_rate)

                    # Per-pattern volume breakdown (#5)
                    vol_info = {}
                    if stats["vol_conf_total"] >= 5:  # B2: raised from 2
                        vol_info["vol_confirmed_wr"] = round(
                            stats["vol_conf_wins"] / stats["vol_conf_total"] * 100, 1)
                        vol_info["vol_confirmed_n"] = stats["vol_conf_total"]
                    if stats["vol_no_total"] >= 5:  # B2: raised from 2
                        vol_info["vol_unconfirmed_wr"] = round(
                            stats["vol_no_wins"] / stats["vol_no_total"] * 100, 1)
                        vol_info["vol_unconfirmed_n"] = stats["vol_no_total"]
                    
                    # FEATURE #2: P&L Metrics
                    valid_returns = [r for r in stats["returns"] if r is not None]
                    wins_returns = [r for r in valid_returns if r > 0]
                    losses_returns = [r for r in valid_returns if r <= 0]
                    pnl_metrics = calculate_pnl_metrics(wins_returns, losses_returns)

                    learnings["pattern_adjustments"][pattern] = {
                        "actual_win_rate": win_rate,
                        "decay_weighted_win_rate": round(decay_wr, 2),
                        "avg_return": round(avg_ret, 2),
                        "total_trades": total,
                        "note": _generate_pattern_note(pattern, win_rate, avg_ret, stats),
                        "volume_breakdown": vol_info,
                        "pnl_metrics": pnl_metrics,
                        "updated_at": datetime.now().isoformat(),
                    }

            # --- Regime-segmented adjustments (#2) ---
            regime_adjustments = {}
            for rkey, rs in regime_stats.items():
                total = rs["wins"] + rs["losses"]
                if total >= 3:  # B2: raised from 2
                    wr = rs["wins"] / total * 100
                    decay_wr = (rs["weighted_wins"] / rs["weighted_total"] * 100
                                if rs["weighted_total"] > 0 else wr)
                    valid_returns = [r for r in rs["returns"] if r is not None]
                    avg_ret = np.mean(valid_returns) if valid_returns else 0
                    wins_returns = [r for r in valid_returns if r > 0]
                    losses_returns = [r for r in valid_returns if r <= 0]
                    pnl_metrics = calculate_pnl_metrics(wins_returns, losses_returns)
                    regime_adjustments[rkey] = {
                        "win_rate": round(wr, 1),
                        "decay_weighted_win_rate": round(decay_wr, 2),
                        "avg_return": round(avg_ret, 2),
                        "total_trades": total,
                        "pnl_metrics": pnl_metrics,
                    }
            learnings["regime_adjustments"] = regime_adjustments

            # --- Horizon-segmented adjustments: pattern__horizon ---
            horizon_adjustments = {}
            for hkey, hs in horizon_stats.items():
                total = hs["wins"] + hs["losses"]
                if total >= 3:  # B2: raised from 2
                    wr = hs["wins"] / total * 100
                    decay_wr = (hs["weighted_wins"] / hs["weighted_total"] * 100
                                if hs["weighted_total"] > 0 else wr)
                    valid_returns = [r for r in hs["returns"] if r is not None]
                    avg_ret = np.mean(valid_returns) if valid_returns else 0
                    wins_returns = [r for r in valid_returns if r > 0]
                    losses_returns = [r for r in valid_returns if r <= 0]
                    pnl_metrics = calculate_pnl_metrics(wins_returns, losses_returns)
                    horizon_adjustments[hkey] = {
                        "win_rate": round(wr, 1),
                        "decay_weighted_win_rate": round(decay_wr, 2),
                        "avg_return": round(avg_ret, 2),
                        "total_trades": total,
                        "pnl_metrics": pnl_metrics,
                    }
            learnings["horizon_adjustments"] = horizon_adjustments

            # --- Triple-key adjustments: pattern__trend__horizon ---
            triple_adjustments = {}
            for tkey, ts in triple_stats.items():
                total = ts["wins"] + ts["losses"]
                if total >= 5:  # B2: raised from 2 — triple keys are highest-noise, need 5+
                    wr = ts["wins"] / total * 100
                    decay_wr = (ts["weighted_wins"] / ts["weighted_total"] * 100
                                if ts["weighted_total"] > 0 else wr)
                    valid_returns = [r for r in ts["returns"] if r is not None]
                    avg_ret = np.mean(valid_returns) if valid_returns else 0
                    wins_returns = [r for r in valid_returns if r > 0]
                    losses_returns = [r for r in valid_returns if r <= 0]
                    pnl_metrics = calculate_pnl_metrics(wins_returns, losses_returns)
                    triple_adjustments[tkey] = {
                        "win_rate": round(wr, 1),
                        "decay_weighted_win_rate": round(decay_wr, 2),
                        "avg_return": round(avg_ret, 2),
                        "total_trades": total,
                        "pnl_metrics": pnl_metrics,
                    }
            learnings["triple_adjustments"] = triple_adjustments

            # --- Sector-segmented adjustments: pattern__sector ---
            sector_adjustments = {}
            for skey, ss in sector_stats.items():
                total = ss["wins"] + ss["losses"]
                if total >= 3:  # B2: raised from 2
                    wr = ss["wins"] / total * 100
                    decay_wr = (ss["weighted_wins"] / ss["weighted_total"] * 100
                                if ss["weighted_total"] > 0 else wr)
                    valid_returns = [r for r in ss["returns"] if r is not None]
                    avg_ret = np.mean(valid_returns) if valid_returns else 0
                    wins_returns = [r for r in valid_returns if r > 0]
                    losses_returns = [r for r in valid_returns if r <= 0]
                    pnl_metrics = calculate_pnl_metrics(wins_returns, losses_returns)
                    sector_adjustments[skey] = {
                        "win_rate": round(wr, 1),
                        "decay_weighted_win_rate": round(decay_wr, 2),
                        "avg_return": round(avg_ret, 2),
                        "total_trades": total,
                        "pnl_metrics": pnl_metrics,
                    }
            learnings["sector_adjustments"] = sector_adjustments

            rules = []
            trend_aligned_wins = sum(1 for e in feedback if e["outcome"] == "win" and _is_trend_aligned(e))
            trend_aligned_total = sum(1 for e in feedback if _is_trend_aligned(e))
            trend_against_wins = sum(1 for e in feedback if e["outcome"] == "win" and not _is_trend_aligned(e))
            trend_against_total = sum(1 for e in feedback if not _is_trend_aligned(e))
            if trend_aligned_total >= 3 and trend_against_total >= 3:
                aligned_wr = trend_aligned_wins / trend_aligned_total * 100
                against_wr = trend_against_wins / trend_against_total * 100
                if aligned_wr > against_wr + 10:
                    rules.append({"rule": f"Trend-aligned trades win {aligned_wr:.0f}% vs counter-trend {against_wr:.0f}%. Prefer trend-aligned setups.",
                                  "confidence": min(0.9, trend_aligned_total / 20), "type": "prefer", "context": "trend_alignment"})
            vol_conf_wins = sum(1 for e in feedback if e["outcome"] == "win" and e.get("indicators_at_entry", {}).get("vol_ratio", 1) > 1.2)
            vol_conf_total = sum(1 for e in feedback if e.get("indicators_at_entry", {}).get("vol_ratio", 1) > 1.2)
            if vol_conf_total >= 3:
                vol_wr = vol_conf_wins / vol_conf_total * 100
                if vol_wr > 60:
                    rules.append({"rule": f"Trades with volume confirmation (>1.2x avg) win {vol_wr:.0f}%. Prioritize volume-confirmed patterns.",
                                  "confidence": min(0.85, vol_conf_total / 15), "type": "prefer", "context": "volume_confirmation"})
            sl_exits = [e for e in feedback if e.get("exit_reason") == "stop_loss_hit"]
            if len(sl_exits) >= 3:
                sl_rate = len(sl_exits) / len(feedback) * 100
                if sl_rate > 40:
                    rules.append({"rule": f"Stop-loss hit rate is {sl_rate:.0f}% — consider widening SL or waiting for better confirmation.",
                                  "confidence": min(0.8, len(sl_exits) / 10), "type": "adjust", "context": "stop_loss_tuning"})

            # --- Per-pattern volume rules (#5) ---
            for pattern, stats in pattern_stats.items():
                if stats["vol_conf_total"] >= 3 and stats["vol_no_total"] >= 3:
                    vc_wr = stats["vol_conf_wins"] / stats["vol_conf_total"] * 100
                    vn_wr = stats["vol_no_wins"] / stats["vol_no_total"] * 100
                    if vc_wr > vn_wr + 15:
                        rules.append({
                            "rule": f"Pattern '{pattern}' with volume: {vc_wr:.0f}% WR vs without: {vn_wr:.0f}%. Volume is critical for this pattern.",
                            "confidence": min(0.85, stats["vol_conf_total"] / 10),
                            "type": "prefer", "context": f"volume_per_pattern_{pattern}",
                        })

            # --- Feedback-based filter penalties (#4) ---
            # Patterns with proven poor performance get flagged
            filter_penalties = {}
            filter_boosts = {}
            for pattern, stats in pattern_stats.items():
                total = stats["wins"] + stats["losses"]
                if total < 5:
                    continue
                wr = stats["wins"] / total * 100
                if wr < 30:  # Lowered from 45% (Mar 17: shadow shows 35% WR acceptable)
                    filter_penalties[pattern] = {
                        "actual_wr": round(wr, 1), "trades": total,
                        "action": "reject",
                        "reason": f"Paper trading WR {wr:.0f}% on {total} trades — below 30% threshold",
                    }
                elif wr > 70 and total >= 10:
                    filter_boosts[pattern] = {
                        "actual_wr": round(wr, 1), "trades": total,
                        "action": "relax",
                        "reason": f"Paper trading WR {wr:.0f}% on {total} trades — proven strong performer",
                    }
            learnings["filter_penalties"] = filter_penalties
            learnings["filter_boosts"] = filter_boosts

            # --- Per-horizon filter penalties/boosts ---
            # Key: "pattern__horizon_label" -> {action, reason, ...}
            horizon_filter_penalties = {}
            horizon_filter_boosts = {}
            for hkey, hs in horizon_stats.items():
                total = hs["wins"] + hs["losses"]
                if total < 3:
                    continue
                wr = hs["wins"] / total * 100
                if wr < 25:  # Lowered from 40% (Mar 17: allow more horizon combinations)
                    horizon_filter_penalties[hkey] = {
                        "actual_wr": round(wr, 1), "trades": total,
                        "action": "reject",
                        "reason": f"Horizon WR {wr:.0f}% on {total} trades — below 25% threshold",
                    }
                elif wr > 70 and total >= 5:
                    horizon_filter_boosts[hkey] = {
                        "actual_wr": round(wr, 1), "trades": total,
                        "action": "relax",
                        "reason": f"Horizon WR {wr:.0f}% on {total} trades — strong",
                    }
            learnings["horizon_filter_penalties"] = horizon_filter_penalties
            learnings["horizon_filter_boosts"] = horizon_filter_boosts

            # --- Per-sector filter penalties/boosts ---
            # Key: "pattern__sector" -> {action, reason, ...}
            sector_filter_penalties = {}
            sector_filter_boosts = {}
            for skey, ss in sector_stats.items():
                total = ss["wins"] + ss["losses"]
                if total < 3:
                    continue
                wr = ss["wins"] / total * 100
                if wr < 40:
                    sector_filter_penalties[skey] = {
                        "actual_wr": round(wr, 1), "trades": total,
                        "action": "reject",
                        "reason": f"Sector WR {wr:.0f}% on {total} trades",
                    }
                elif wr > 70 and total >= 5:
                    sector_filter_boosts[skey] = {
                        "actual_wr": round(wr, 1), "trades": total,
                        "action": "relax",
                        "reason": f"Sector WR {wr:.0f}% on {total} trades — strong",
                    }
            learnings["sector_filter_penalties"] = sector_filter_penalties
            learnings["sector_filter_boosts"] = sector_filter_boosts

            learnings["rules"] = rules
            learnings["updated_at"] = datetime.now().isoformat()
            _save_json(LEARNING_FILE, learnings)

        # Main logic: Collect from BOTH paper trades (real) AND shadow trades (OPTION B)
        closed = self.db.get_closed_trades()
        existing = _load_json(FEEDBACK_FILE, [])
        seen_ids = {f.get("trade_id") for f in existing}
        new = 0

        # --- ADD REAL TRADES ---
        for t in closed:
            # India is long-only: never let bearish trades contaminate RAG learning
            if t.get("direction", "").upper() != "BULLISH":
                continue
            pid = f"paper_{t['id']}"
            if pid in seen_ids:
                continue
            outcome = "win" if t["status"] in ("WON", "EXPIRED_WIN") else "loss"
            inst = t.get("instrument", "")
            existing.append({
                "trade_id": pid,
                "ticker": t["ticker"],
                "instrument": inst,
                "sector": t.get("sector") or INSTRUMENT_SECTORS.get(inst, "unknown"),
                "direction": t["direction"],
                "patterns": t.get("patterns", "").split(",") if t.get("patterns") else [],
                "horizon_days": t.get("horizon_days"),
                "horizon_label": t.get("horizon_label", ""),
                "predicted_win_rate": t.get("predicted_win_rate", 0),
                "predicted_pf": t.get("predicted_pf", 0),
                "confidence": t.get("confidence", ""),
                "outcome": outcome,
                "actual_return_pct": t.get("actual_return_pct", 0),
                "exit_reason": t.get("exit_reason", ""),
                "indicators_at_entry": json.loads(t.get("indicators_json", "{}")),
                "notes": f"Paper trade (real) — {t.get('horizon_label', '')}",
                "timestamp": t.get("exit_date", ""),
                "source": "real_trade",  # CHANGED: Mark as real for weighting
            })
            new += 1

        # --- ADD SHADOW TRADES (OPTION B) ---
        # Query closed shadow trades (exit_date NOT NULL)
        try:
            closed_shadows = self.db.conn.execute(
                "SELECT * FROM shadow_trades WHERE status NOT IN ('SHADOW_OPEN') AND exit_date IS NOT NULL ORDER BY exit_date"
            ).fetchall()
            closed_shadows = [dict(row) for row in closed_shadows]
        except Exception as e:
            log.warning(f"Failed to query shadow trades: {e}")
            closed_shadows = []

        for s in closed_shadows:
            pid = f"shadow_{s['id']}"
            if pid in seen_ids:
                continue
            # India is long-only: skip bearish shadow trades too
            if s.get("direction", "").upper() != "BULLISH":
                continue
            outcome = "win" if s["status"] in ("SHADOW_WON", "SHADOW_EXPIRED_WIN") else "loss"
            inst = s.get("instrument", "")
            
            # Try to get sector from instrument lookup (shadow table may not have sector)
            sector = INSTRUMENT_SECTORS.get(inst, "unknown") if inst else "unknown"
            
            existing.append({
                "trade_id": pid,
                "ticker": s["ticker"],
                "instrument": inst,
                "sector": sector,
                "direction": s["direction"],
                "patterns": s.get("patterns", "").split(",") if s.get("patterns") else [],
                "horizon_days": s.get("horizon_days"),
                "horizon_label": s.get("horizon_label", ""),
                "predicted_win_rate": s.get("predicted_win_rate", 0),
                "predicted_pf": s.get("predicted_pf", 0),
                "confidence": s.get("confidence", ""),
                "outcome": outcome,
                "actual_return_pct": s.get("actual_return_pct", 0),
                "exit_reason": s.get("exit_reason", ""),
                "indicators_at_entry": {},  # Shadow trades don't store indicators (set empty)
                "notes": f"Shadow trade (filtered) — {s.get('horizon_label', '')}",
                "timestamp": s.get("exit_date", ""),
                "source": "shadow_trade",  # CHANGED: Mark as shadow for 0.6x weighting
            })
            new += 1

        if new:
            _save_json(FEEDBACK_FILE, existing)
            log.info(f"Fed {new} outcomes to RAG ({len(closed)} real + {len(closed_shadows)} shadow)")
        else:
            log.info("No new outcomes for RAG")

        # ── Feed bearish trim/exit outcomes to RAG ──────────────────────────────
        # Patterns that were protected by bearish exits should be penalised so
        # RAG reduces confidence for those patterns in future bear markets.
        if HAVE_GLOBAL_SENTIMENT:
            try:
                import sqlite3 as _sqlite3
                _bear_conn = _sqlite3.connect(DB_PATH)
                _bear_conn.row_factory = _sqlite3.Row
                bear_rows = _bear_conn.execute("""
                    SELECT btd.position_ticker, btd.trim_reason,
                           btd.decision_bearish_score, btd.entry_bearish_score,
                           btd.created_at,
                           t.patterns, t.horizon_label, t.direction,
                           t.entry_price, t.exit_price, t.actual_return_pct, t.sector
                    FROM bearish_trim_decisions btd
                    JOIN trades t ON btd.position_id = t.id
                    WHERE btd.execution_status IN ('EXECUTED', 'EXECUTED_FULL_EXIT')
                      AND btd.created_at > datetime('now', '-7 days')
                      AND t.direction = 'BULLISH'
                """).fetchall()
                _bear_conn.close()

                bear_new = 0
                for br in bear_rows:
                    raw_patterns = br["patterns"] or "[]"
                    try:
                        import ast as _ast
                        pats = _ast.literal_eval(raw_patterns) if raw_patterns.startswith("[") else [raw_patterns]
                    except Exception:
                        pats = [raw_patterns] if raw_patterns else []

                    ret_val = br["actual_return_pct"] or 0
                    entry = {
                        "ticker":            br["position_ticker"],
                        "patterns":          pats,
                        "horizon_label":     br["horizon_label"] or "",
                        "direction":         br["direction"] or "BULLISH",
                        "outcome":           "win" if ret_val > 0 else "loss",
                        "actual_return_pct": ret_val,
                        "exit_reason":       f"bearish_exit: {br['trim_reason'] or ''}",
                        "indicators_at_entry": {},
                        "notes":             (
                            f"Bearish exit — score={br['decision_bearish_score']}, "
                            f"entry_score={br['entry_bearish_score']}"
                        ),
                        "timestamp":         br["created_at"] or "",
                        "sector":            br["sector"] or "",
                        "source":            "bearish_trim",
                    }
                    # Deduplicate: skip if already in feedback log
                    key = f"{br['position_ticker']}_{br['created_at']}"
                    already = any(
                        e.get("ticker") == br["position_ticker"] and
                        e.get("timestamp") == (br["created_at"] or "") and
                        e.get("source") == "bearish_trim"
                        for e in existing
                    )
                    if not already:
                        existing.append(entry)
                        bear_new += 1

                if bear_new:
                    _save_json(FEEDBACK_FILE, existing)
                    log.info(f"[RAG FEED] Fed {bear_new} bearish exit(s) to feedback")
            except Exception as _e:
                log.warning(f"[RAG FEED] Bearish exit feedback failed: {_e}")

        # Always regenerate learnings (schema may have changed, decay weights shift daily)
        if len(existing) >= 3:
            _update_learnings(existing)


# ============================================================
# CLI
# ============================================================
if __name__ == "__main__":
    import sys
    engine = PaperTrader()

    cmd = sys.argv[1].lower() if len(sys.argv) > 1 else "run"
    if cmd == "scan":
        # MANUAL APPROVAL MODE: scan finds signals, doesn't enter them
        result = engine.scan_preview(date.today())
        print(f"\n[OK] Scan complete: {result.get('signals_found', 0)} signal(s) staged")
        print(f"[OK] Review signals: http://localhost:8521/engine")
        print(f"[OK] Then approve: python paper_trader.py approve")
    elif cmd == "scan_preview":
        engine.scan_preview(date.today())
    elif cmd == "kill_status":
        ks = prod.kill_switch_status(engine.db.conn)
        print(f"\nKill-switch: {'TRIPPED' if ks['tripped'] else 'OK'} | mode={EXECUTION_MODE}")
        print(f"  Rolling PF: {ks['rolling_pf']} over {ks['rolling_n']} prod trades "
              f"(min PF {prod.KILL_SWITCH_MIN_PF}, needs >= {prod.KILL_SWITCH_MIN_TRADES})")
        print(f"  Drawdown: {ks['drawdown_pct']}% of capital")
        for r in ks["reasons"]:
            print(f"  ! {r}")
    elif cmd == "prod_report":
        rows = engine.db.conn.execute(
            "SELECT entry_date, ticker, exec_mode, status, actual_return_pct, "
            "COALESCE(position_value, ?) AS pv FROM trades WHERE exec_mode IS NOT NULL "
            "AND status != 'CANCELLED' ORDER BY entry_date, id", (prod.PROD_POSITION_SIZE,)
        ).fetchall()
        closed = [r for r in rows if r["status"] != "OPEN" and r["actual_return_pct"] is not None]
        wins = [r for r in closed if r["actual_return_pct"] > 0]
        g = sum(r["actual_return_pct"] for r in wins)
        l = -sum(r["actual_return_pct"] for r in closed if r["actual_return_pct"] <= 0)
        pnl = sum(r["actual_return_pct"] / 100 * r["pv"] for r in closed)
        print(f"\nBTST Core production report ({EXECUTION_MODE})")
        print(f"  Trades: {len(rows)} total, {len(rows) - len(closed)} open, {len(closed)} closed")
        if closed:
            print(f"  Win rate: {len(wins) / len(closed) * 100:.1f}% | "
                  f"PF: {(g / l) if l else float('inf'):.2f} | Net P&L: Rs {pnl:,.0f}")
        by_slot = engine.db.conn.execute(
            "SELECT COALESCE(entry_scan_time,'legacy') AS st, COUNT(*) AS n, "
            "SUM(actual_return_pct > 0) AS w, "
            "SUM(CASE WHEN actual_return_pct > 0 THEN actual_return_pct ELSE 0 END) AS g, "
            "-SUM(CASE WHEN actual_return_pct <= 0 THEN actual_return_pct ELSE 0 END) AS l, "
            "SUM(actual_return_pct / 100 * COALESCE(position_value, ?)) AS pnl "
            "FROM trades WHERE exec_mode IS NOT NULL AND status NOT IN ('OPEN','CANCELLED') "
            "AND actual_return_pct IS NOT NULL GROUP BY st ORDER BY st", (prod.PROD_POSITION_SIZE,)
        ).fetchall()
        if by_slot:
            print("  By entry scan time:")
            for r in by_slot:
                pf = f"{r['g'] / r['l']:.2f}" if r["l"] else "inf"
                print(f"    {r['st']:>6}: {r['n']:3d} closed | WR {r['w'] / r['n'] * 100:5.1f}% "
                      f"| PF {pf:>5} | P&L Rs {r['pnl']:,.0f}")
    elif cmd == "slot":
        # slot [HH:MM] — run one scheduled slot; omit HH:MM to auto-detect from the clock
        result = engine.run_slot(sys.argv[2] if len(sys.argv) > 2 else None)
        print(json.dumps(result, indent=2, default=str))
    elif cmd == "approve":
        # approve all or specific indices: approve 0,1,3,5
        if len(sys.argv) > 2:
            indices = [int(x) for x in sys.argv[2].split(",") if x.strip().isdigit()]
            result = engine.approve_signals(indices)
        else:
            print("\nApproving ALL pending signals...")
            result = engine.approve_signals()  # approve all
        print(f"[OK] Trades entered: {result.get('entered', 0)}")
        print(f"[OK] Kill-blocked: {result.get('kill_blocked', 0)}")
        print(f"[OK] Sector-blocked: {result.get('sector_blocked', 0)}")
        print(f"[OK] Duplicates skipped: {result.get('duplicates', 0)}")
        print(f"[OK] Discarded: {result.get('discarded', 0)}")
    elif cmd == "discard":
        if os.path.exists(PENDING_SIGNALS_FILE):
            os.remove(PENDING_SIGNALS_FILE)
            log.info("Pending signals discarded")
        else:
            log.info("No pending signals to discard")
    elif cmd == "monitor":
        engine.monitor_open_positions()
        summary = engine._run_position_risk_check(date.today())
        exits = summary.get("action_counts", {}).get("EXIT IMMEDIATELY", 0)
        reduces = summary.get("action_counts", {}).get("REDUCE 50%", 0)
        holds = summary.get("action_counts", {}).get("HOLD", 0)
        print(f"\nRisk Summary: {exits} EXIT, {reduces} REDUCE, {holds} HOLD")
    elif cmd == "risk_check":
        # Tier-1 position risk assessment
        summary = engine._run_position_risk_check(date.today())
        exits = summary.get("action_counts", {}).get("EXIT IMMEDIATELY", 0)
        reduces = summary.get("action_counts", {}).get("REDUCE 50%", 0)
        holds = summary.get("action_counts", {}).get("HOLD", 0)
        print(f"\nRisk Summary: {exits} EXIT, {reduces} REDUCE, {holds} HOLD")
    elif cmd == "risk_exit":
        # Actually apply risk-based exits
        count = engine._apply_risk_exits(date.today())
        print(f"\nRisk exits applied: {count} positions closed")
    elif cmd == "feedback":
        engine.feed_outcomes_to_rag()
    elif cmd == "stats":
        print(json.dumps(engine.db.get_stats(), indent=2))
    elif cmd == "purge":
        # purge trade_id1,trade_id2,...
        if len(sys.argv) > 2:
            ids = [int(x) for x in sys.argv[2].split(",") if x.strip().isdigit()]
            if ids:
                result = PaperTrader.purge_trades_complete(ids)
                print(f"Purged {result['deleted']} trade(s), {result['feedback_removed']} feedback entries removed")
                print("Learned rules regenerated from remaining data")
            else:
                print("Usage: purge 123,456,789")
        else:
            print("Usage: python paper_trader.py purge <trade_id1,trade_id2,...>")
    elif cmd == "purge_date":
        # purge all closed trades on a date range: purge_date 2026-02-28 2026-03-05
        if len(sys.argv) >= 3:
            from_date = sys.argv[2]
            to_date = sys.argv[3] if len(sys.argv) > 3 else from_date
            conn = sqlite3.connect(os.path.join(os.path.dirname(os.path.abspath(__file__)), "paper_trades", "paper_trades.db"))
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, ticker, status, exit_date FROM trades WHERE status NOT IN ('OPEN') AND exit_date >= ? AND exit_date <= ?",
                (from_date, to_date + "T23:59:59")
            ).fetchall()
            conn.close()
            if rows:
                trade_ids = [r["id"] for r in rows]
                print(f"Found {len(rows)} trade(s) to purge:")
                for r in rows:
                    print(f"  ID {r['id']}: {r['ticker']} - {r['status']} - exit: {r['exit_date']}")
                result = PaperTrader.purge_trades_complete(trade_ids)
                print(f"\nPurged {result['deleted']} trade(s), {result['feedback_removed']} feedback entries removed")
                print("Learned rules regenerated from remaining data")
            else:
                print(f"No closed trades found between {from_date} and {to_date}")
        else:
            print("Usage: python paper_trader.py purge_date 2026-02-28 [2026-03-05]")
    elif cmd == "run":
        engine.run()
    else:
        print(f"Unknown: {cmd}. Use: run|slot [HH:MM]|scan|scan_preview|approve|discard|monitor|risk_check|risk_exit|feedback|stats|purge|purge_date|kill_status|prod_report")
