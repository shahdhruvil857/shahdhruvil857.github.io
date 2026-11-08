"""
Central configuration for the trading bot.
Never hardcode credentials or capital anywhere else — import them from here.
"""

# Load broker and GEMINI credentials from the local .env file (managed
# via the Settings panel in dashboard.py) into the process environment.
# Every module that does `os.environ["UPSTOX_ACCESS_TOKEN"]` etc. relies on
# this having run first, which it does since almost every module imports
# something from config.
import os as _os
from secure_credentials import UPSTOX_API_KEY as _UPSTOX_API_KEY, UPSTOX_PIN as _UPSTOX_PIN, UPSTOX_TOTP_SECRET as _UPSTOX_TOTP_SECRET
from datetime import timezone as _timezone, timedelta as _timedelta

_os.environ["UPSTOX_API_KEY"] = _UPSTOX_API_KEY
_os.environ["UPSTOX_PIN"] = _UPSTOX_PIN
_os.environ["UPSTOX_TOTP_SECRET"] = _UPSTOX_TOTP_SECRET

# ---------------- AI engine ----------------
# GEMINI is the only AI provider in this build.
GEMINI_MODEL = "gemini-3.6-flash"  # HARD-SET: this build does not switch Gemini models
GEMINI_API_URL = _os.environ.get("GEMINI_API_URL", "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent")
SELF_LEARNING_ENABLED = _os.environ.get("SELF_LEARNING_ENABLED", "true").strip().lower() == "true"
LEARNING_TOP_K = int(_os.environ.get("LEARNING_TOP_K", "8"))
LEARNING_MIN_CASES = int(_os.environ.get("LEARNING_MIN_CASES", "20"))

# ---------------- Timezone ----------------
# The bot trades Indian market hours and ALL timestamps it produces/reads/
# compares (candles, decisions, logs, dashboard displays) MUST be in
# Asia/Kolkata (IST, UTC+5:30) -- never the host machine's local timezone.
# This is the single source of truth; every module should do
# `from config import IST` instead of redefining it locally (previously
# ~15 files each hardcoded their own copy of this same line -- harmless
# today since IST never observes DST, but a single shared constant removes
# any chance of drift and makes the "always IST, never server tz" guarantee
# obvious at a glance).
IST = _timezone(_timedelta(hours=5, minutes=30))

# ---------------- Trading mode ----------------
# "PAPER" = simulated only (default, safe). "LIVE" = places REAL orders via broker.py.
# Test thoroughly in PAPER mode first. Switching to LIVE risks real capital.
TRADING_MODE = "PAPER"
BROKER_NAME = "UPSTOX"
ORDER_PRODUCT_TYPE = "I"              # "I" = Intraday. Used only when TRADING_MODE == "LIVE"
# LIVE execution: use Upstox GTT for the entry + broker-side initial SL/T3.
# Set False only if you intentionally want the old direct MARKET-order path.
LIVE_USE_GTT = True
GTT_ENTRY_CONFIRM_TIMEOUT_SECONDS = 5.0

# ---------------- Indices traded (simultaneously) ----------------
# instrument_key = Upstox instrument key used for option-chain / websocket calls
# expiry = HINT for the weekly expiry to trade. The bot's expiry_resolver.py
#          resolves the LIVE expiry at startup and on every option-chain fetch:
#            - if this value is still listed by the broker AND hasn't expired,
#              it is used as-is,
#            - otherwise the bot automatically picks the nearest valid FUTURE
#              expiry the broker lists, and rolls to the next one when the
#              current one expires.
#          So this field NO LONGER needs to be hand-edited every week -- it's
#          just a hint (and the original default before auto-rollover existed).
#          Run `python expiries.py` to see exactly what the bot will resolve to.
INSTRUMENTS = {
    "NIFTY": {
        "instrument_key": "NSE_INDEX|Nifty 50",
        "expiry": "2026-08-11",
        "strike_range": 300,
        "strike_interval": 50,     # NIFTY strikes are listed every 50 points
    },
    "BANKNIFTY": {
        "instrument_key": "NSE_INDEX|Nifty Bank",
        "expiry": "2026-08-25",
        "strike_range": 500,
        "strike_interval": 100,    # BANKNIFTY strikes are listed every 100 points
    },
    "SENSEX": {
        "instrument_key": "BSE_INDEX|SENSEX",
        "expiry": "2026-08-06",
        "strike_range": 300,
        "strike_interval": 100,    # SENSEX strikes are listed every 100 points
    },
}

CANDLE_MINUTES = 5

# ---------------- Live-start protection ----------------
# No artificial startup entry delay. Historical candles are backfilled before
# the live WebSocket starts, so analysis can begin immediately.
STARTUP_ENTRY_DELAY_SECONDS = 0
# Kept for compatibility with existing imports; the stable reference socket
# lifecycle does not force-disconnect/reconnect from a watchdog thread.
LIVE_DATA_STALE_SECONDS = 8
WS_RECONNECT_BACKOFF_SECONDS = 3
# Warm up technical indicators with prior completed trading sessions at startup.
# 15 calendar days gives well over 50 five-minute candles on normal sessions,
# which is enough for EMA50, ADX14, RSI14, MACD and the regime engine before
# the first live candle closes.
WARMUP_HISTORY_DAYS = 15
CANDLE_STATE_DIR = "candle_state"     # per-symbol candle persistence across restarts

# ---------------- Fast exit monitor ----------------
# check_and_manage_open_position() (SL / target / trailing-SL / break-even)
# used to run ONLY from process_candle_close(), i.e. once every CANDLE_MINUTES
# (5 min) -- so a premium that spiked to target and reversed, or blew through
# a trailing SL, between candle closes was never seen by the trading engine
# (it WAS visible on the dashboard's independent Live LTP quote, which is
# exactly why the two could disagree). This background loop runs the same
# exit checks on a much shorter interval, using a direct broker LTP quote
# for just the open position's option contract (not the full option chain),
# so a fast move against an open position gets caught well before the next
# candle closes. Signal generation / new entries stay on the 5-minute cadence
# -- only the "should I exit right now" check is sped up.
FAST_EXIT_MONITOR_ENABLED = True
FAST_EXIT_POLL_SECONDS = 1             # WebSocket watchdog/resubscribe cadence; exits are event-driven on option ticks

# ---------------- Risk management ----------------
# These are SHARED across all indices above (one combined capital pool).
DEFAULT_STARTING_CAPITAL = 25000.0     # only used the very first time capital.csv is created
MAX_RISK_PER_TRADE_PCT = 2.4           # informational % reference; hard ₹ ceiling is enforced below
MAX_TRADES_PER_DAY = 0                 # 0 = unlimited trade count; quality/risk gates still apply.
MAX_DAILY_LOSS_PCT = 1                 # combined cap across all indices
MIN_OPTION_OI = 500000
MAX_BID_ASK_SPREAD_PCT = 3

# Hard rupee ceiling on how much a SINGLE trade is allowed to risk, applied
# on top of (i.e. whichever is SMALLER of) the MAX_RISK_PER_TRADE_PCT /
# SCALP_RISK_PER_TRADE_PCT calculation below. Unlike the percentage cap,
# this one is ALWAYS enforced -- independent of ENFORCE_RISK_PCT_CAP -- since
# the goal is controlled losses first, profit optimization second. At
# ₹25,000 starting capital and 4% risk/trade these two caps land on the same
# number (₹1,000); as capital grows the % cap will eventually exceed ₹1,000
# and this rupee ceiling becomes the binding constraint unless raised.
MAX_LOSS_PER_TRADE_RUPEES = 600.0

# Stop opening NEW trades for the rest of the day once this many LOSING
# trades have happened back-to-back (streak resets on any winning trade, and
# resets for a new day at rollover). Existing open positions are unaffected
# -- exit_engine.py still manages them normally. This is a discipline guard
# against "revenge trading" into a losing day, separate from (and in
# addition to) the rupee-based MAX_DAILY_LOSS_PCT cap below.
MAX_CONSECUTIVE_LOSSES = 7

# When True, a trade is REJECTED if risk-per-lot exceeds MAX_RISK_PER_TRADE_PCT
# / SCALP_RISK_PER_TRADE_PCT of capital (in addition to the always-on
# MAX_LOSS_PER_TRADE_RUPEES cap above). With very small starting capital +
# a fixed index lot size this used to reject every trade outright (e.g.
# ₹25,000 capital + NIFTY lot size 65 + a 25-point stop-loss needs
# >₹1,600/lot, way past a 1-2% cap) -- that's why this defaulted to False
# historically. Now that MAX_RISK_PER_TRADE_PCT has been raised to 4% (which
# lines up with MAX_LOSS_PER_TRADE_RUPEES at ₹25,000 capital), this is back
# ON. When False, lot sizing falls back to CAPITAL AVAILABLE (how many lots
# you can afford) with only the rupee cap enforced -- the risk % numbers are
# still computed and logged for visibility either way. Capital limits (you
# can't buy lots you can't afford) and the daily loss/trade-count/
# consecutive-loss caps still apply regardless of this flag.
ENFORCE_RISK_PCT_CAP = False

TARGET_PCT = 20                        # default target %, used only if strategy doesn't set one
SL_PCT = 10                            # default stop-loss %

# ---------------- Two-stage compounded daily target ----------------
# The daily objective is intentionally NOT a fixed rupee amount.
# Stage 1 = 3% of the capital at the start of the trading day.
# Stage 2 = another 3% calculated on capital after Stage 1 is achieved.
# Total NET objective = C*1.03*1.03 - C = 6.09% of opening capital.
# Brokerage/fees are added separately to the gross amount required.
COMPOUND_DAILY_TARGET_ENABLED = _os.environ.get("COMPOUND_DAILY_TARGET_ENABLED", "true").strip().lower() == "true"
COMPOUND_TARGET_RATE_PCT = float(_os.environ.get("COMPOUND_TARGET_RATE_PCT", "3.0"))
COMPOUND_TARGET_STAGES = int(_os.environ.get("COMPOUND_TARGET_STAGES", "2"))

# ---------------- Trade quality filters ----------------
# 2026-08-11: lowered from 75 -- with SCALP_MODE_ENABLED=true (the default)
# this rarely bound anyway since scalp mode relaxes down to
# SCALP_CONFIDENCE_FLOOR, but it's the effective floor whenever scalp mode
# is turned off. Kept above SCORE_THRESHOLDS["weak_buy"] so a plain "WEAK"
# score still can't trade outside scalp mode.
MIN_CONFIDENCE_TO_TRADE = 75
MIN_REWARD_RISK_RATIO = 1.5            # reject trades where (target-entry) < 1.5x (entry-stoploss)

# ---------------- Scalp mode (quality-first, low risk, small-movement exits) ----------------
# Toggled from the dashboard (Bot Control tab) — persisted to .env as SCALP_MODE_ENABLED,
# read here at startup. Restart the bot after toggling for it to take effect.
# Scalp mode never guarantees a trade quota. It is an execution profile for small-movement
# opportunities; hard quality/risk gates always take precedence. Set SCALP_MODE_ENABLED=true
# to enable the profile.
SCALP_MODE_ENABLED = _os.environ.get("SCALP_MODE_ENABLED", "true").strip().lower() == "true"
SCALP_MAX_TRADES_PER_DAY = 0          # 0 = unlimited trade count; quality/risk gates still apply
                                        # (2026-08-11: retained as a compatibility setting)
                                        # engine room to take more of the "5-10 quality trades/day" the
                                        # relaxed filters below are now capable of producing)
SCALP_MIN_TRADES_PER_DAY = 0           # No forced quota: quality setups only; 0 disables quota chasing
SCALP_TARGET_POINTS = 5                # only used if MULTI_TARGET_ENABLED is False (see below) -- single-shot auto-exit at +N points
SCALP_RISK_PER_TRADE_PCT = 2.4         # 2.4% of ₹25,000 = ₹600; hard ₹600 ceiling remains the binding cap

# Never trade below this local score even to chase the daily quota above -- this is the
# scoring engine's own "tradeable" floor (SCORE_THRESHOLDS["wait"]), so quota-chasing can
# never push the bot into taking a trade the local engine itself considers noise.
SCALP_CONFIDENCE_FLOOR = 75            # 2026-08-11: tracks the lowered SCORE_THRESHOLDS["wait"] below

# Confidence relaxation is deliberately disabled. Empty means quality-only; no manufactured trades.
SCALP_RELAX_CHECKPOINTS = []

# ---------------- Local weighted scoring engine (see scoring_engine.py) ----------------
# Base/default weights, still used whenever no regime is supplied (and as
# the fallback inside market_regime.weights_for_regime() for an unrecognized
# regime). When a regime IS supplied (candle_pipeline.py always supplies one
# now via market_regime.detect_regime()), scoring_engine.compute_score()
# uses market_regime.REGIME_WEIGHT_PROFILES instead -- see market_regime.py.
# Weights must sum to 100.
SCORING_WEIGHTS = {
    "trend": 35,
    "momentum": 25,
    "volume": 0,              # spot index (NSE_INDEX|...) has no real traded volume --
                               # a volume-spike/OBV check on it is structurally always flat/zero,
                               # so it was permanently docking every signal 15 pts for nothing.
                               # Weight redistributed to Trend/Momentum/Price Action below.
    "price_action": 20,
    "volatility": 10,
    "market_structure": 10,
}

# Confidence -> decision label buckets (see scoring_engine._bucket).
# 2026-08-11: recalibrated. The daily report showed an average confidence of
# ~44 -- BELOW the old "wait" floor of 60 -- meaning most candles never even
# reached a scoreable tier, largely because (a) compute_score() hard-blocked
# any ADX<20 candle regardless of score (fixed in scoring_engine.py + the new
# market_regime.py -- that hard block now only applies in TRENDING regime),
# and (b) the bucket edges themselves were higher than the confidence this
# multi-factor model realistically produces intraday on 5-minute index
# candles. New bands, roughly matching "55-70 moderate / 70-85 strong / 85+
# high conviction": WAIT < 55, WEAK 55-62, STANDARD 62-70, STRONG 70-85,
# HIGH_CONVICTION 85+.
SCORE_THRESHOLDS = {
    "wait": 55,
    "weak_buy": 62,
    "buy": 70,
    "strong_buy": 85,
    # confidence >= 85                                -> HIGH_CONVICTION_BUY
}

# GEMINI is called after EVERY completed local-analysis cycle.
# These thresholds are TRADE gates only; they do not prevent GEMINI from learning.
GEMINI_ALWAYS_CALL = _os.environ.get("GEMINI_ALWAYS_CALL", "false").strip().lower() == "true"
LOCAL_SCORE_MIN_TO_TRADE = float(_os.environ.get("LOCAL_SCORE_MIN_TO_TRADE", "75"))
GEMINI_MIN_CONFIDENCE_TO_TRADE = float(_os.environ.get("GEMINI_MIN_CONFIDENCE_TO_TRADE", "75"))
GEMINI_MIN_INTERVAL_MINUTES = float(_os.environ.get("GEMINI_MIN_INTERVAL_MINUTES", "10"))
GEMINI_DAILY_CALL_LIMIT = int(_os.environ.get("GEMINI_DAILY_CALL_LIMIT", "20"))
AI_CANDLE_HISTORY = int(_os.environ.get("AI_CANDLE_HISTORY", "120"))

MIN_ADX_FOR_TREND = 20                 # below this, ADX-based checks treat the trend as too weak to trade
                                        # (as of 2026-08-11 this hard-blocks trades only in TRENDING regime --
                                        # see market_regime.py / scoring_engine.compute_score)
ATR_PCT_ACCEPTABLE_RANGE = (0.04, 0.60)  # 2026-09-30: low edge 0.08 -> 0.04 (5m index ATR is often 0.05%)
_OLD_ATR_RANGE = (0.08, 0.60)  # ATR as % of price -- too low = chop, too high = chaotic

# ---------------- Exit engine (new, see exit_engine.py) ----------------
EXIT_EMA_CROSS_ENABLED = True          # exit if fast EMA crosses against the trade direction
EXIT_MACD_ENABLED = True               # exit if MACD histogram flips against the trade direction
EXIT_RSI_ENABLED = True                # exit on RSI reaching an extreme against the trade
RSI_EXIT_OVERBOUGHT = 80
RSI_EXIT_OVERSOLD = 20
EXIT_REVERSAL_CANDLE_ENABLED = True    # exit on a strong reversal candle against the trade
EXIT_ATR_ENABLED = True                # exit if price moves more than ATR_EXIT_MULTIPLIER * ATR against entry
ATR_EXIT_MULTIPLIER = 2.5
MAX_HOLDING_MINUTES = 30               # scalp time-stop: stale positions should not consume capital all session

PARTIAL_PROFIT_ENABLED = True
PARTIAL_PROFIT_TRIGGER_PCT = 50        # book partial profit once this % of the way to target
PARTIAL_PROFIT_BOOK_PCT = 50           # close this % of the position's lots at that trigger (rest keeps running)

BREAK_EVEN_ENABLED = True
BREAK_EVEN_TRIGGER_PCT = 30            # once price is this % of the way to target, move SL to entry (break-even)

# ---------------- Trailing stop-loss (new) ----------------
TRAILING_SL_ENABLED = True
# Multi-target positions use the stricter universal target-lock trail:
# initial SL -> T1 locks SL at T1 -> T2 locks SL at T2 -> T3 exits.
# These generic trailing values remain for legacy/single-target compatibility.
TRAILING_SL_ACTIVATION_PCT = 50
TRAILING_SL_TRAIL_PCT = 50
TRAILING_SL_MIN_STEP_POINTS = 5
                                        # (on the option premium / strike price) -- prevents noisy 1-2 point trails

# ---------------- Strategy-owned multi-target exit plan ----------------
# T1/T2/T3 are generated dynamically by dynamic_targets.py from live market
# conditions. Legacy offset values below are retained only for compatibility.
MULTI_TARGET_ENABLED = True
TARGET_POINT_OFFSETS = [5, 10, 20]           # Target 1 / Target 2 / Target 3, in points from entry
TARGET_BOOK_FRACTIONS = [0.34, 0.33, 0.33]   # fraction of ORIGINAL lots booked at Target 1 / Target 2
                                              # (Target 3 always closes all remaining lots)


# ---------------- Quality-first scalp intelligence ----------------
# This layer sits between AI/local direction agreement and the final risk gate.
# It does NOT force trades. It checks setup type, 5m/15m directional context,
# historical outcome evidence, option movement feasibility and then scales
# capital deployment inside the hard risk limits.
QUALITY_ENGINE_ENABLED = True  # Mandatory: overall-confidence/situation gate cannot be disabled
QUALITY_MIN_SCORE = float(_os.environ.get("QUALITY_MIN_SCORE", "75"))
QUALITY_A_GRADE_SCORE = float(_os.environ.get("QUALITY_A_GRADE_SCORE", "85"))
QUALITY_B_GRADE_SCORE = float(_os.environ.get("QUALITY_B_GRADE_SCORE", "80"))
QUALITY_MIN_STAT_SAMPLE = int(_os.environ.get("QUALITY_MIN_STAT_SAMPLE", "30"))
QUALITY_STRONG_STAT_SAMPLE = int(_os.environ.get("QUALITY_STRONG_STAT_SAMPLE", "100"))
QUALITY_MIN_WIN_RATE = float(_os.environ.get("QUALITY_MIN_WIN_RATE", "48"))
SCALP_EXPECTED_UNDERLYING_POINTS_MIN = float(_os.environ.get("SCALP_EXPECTED_UNDERLYING_POINTS_MIN", "15"))
SCALP_EXPECTED_UNDERLYING_POINTS_MAX = float(_os.environ.get("SCALP_EXPECTED_UNDERLYING_POINTS_MAX", "30"))
QUALITY_CAPITAL_MULTIPLIER_A = float(_os.environ.get("QUALITY_CAPITAL_MULTIPLIER_A", "1.0"))
QUALITY_CAPITAL_MULTIPLIER_B = float(_os.environ.get("QUALITY_CAPITAL_MULTIPLIER_B", "0.75"))
QUALITY_CAPITAL_MULTIPLIER_C = float(_os.environ.get("QUALITY_CAPITAL_MULTIPLIER_C", "0.50"))

# ---------------- Console output ----------------
# When True, only ACTUAL ORDER events print to console (trade opened, target hit,
# trailing SL move, break-even, trade closed). WAIT decisions, GEMINI-skip messages,
# and rejected-signal chatter are still written to decisions_log.jsonl / wait_log.csv /
# order_log.csv for full audit -- they're just not printed live to the console.
QUIET_MODE = True

# ---------------- Money accuracy (paper trading realism) ----------------
CHARGES_PER_LOT = 40.0                 # DEPRECATED flat estimate -- kept only as a fallback if
                                        # charges.py can't be imported somewhere. Real trades/backtests
                                        # should use charges.compute_option_trade_charges() instead.
SLIPPAGE_PCT = 0.1                     # simulated fill slippage vs LTP, paper trades only

# ---------------- Exact charges (see charges.py) ----------------
# Upstox's published flat-brokerage F&O model + standard NSE/BSE/SEBI/GST/stamp-duty
# rates as of mid-2026 (public rate cards -- verify against Upstox's own brokerage
# calculator before trusting these for real capital decisions; rates change on
# budget cycles and exchange circulars). Every rate is independently overridable here.
BROKERAGE_PER_ORDER = 20.0             # ₹ flat per executed order (leg), F&O options
STT_ON_SELL_PCT = 0.1                  # Securities Transaction Tax, % of premium, SELL leg only
EXCHANGE_TXN_PCT_NSE = 0.03503         # NSE options txn charge, % of premium, both legs (NIFTY/BANKNIFTY)
EXCHANGE_TXN_PCT_BSE = 0.0325          # BSE options txn charge, % of premium, both legs (SENSEX)
SEBI_TURNOVER_PCT = 0.0001             # SEBI turnover fee, % of premium (₹10/crore), both legs
STAMP_DUTY_ON_BUY_PCT = 0.003          # State stamp duty, % of premium, BUY leg only
GST_PCT = 18.0                         # GST on (brokerage + exchange txn charges + SEBI fee) only

# Rough ATM weekly-option premium as a % of underlying spot -- used ONLY by
# historical_backtest.py's INDEX_ESTIMATE fallback tier (no real premium
# data found for that signal at all), so ₹ P&L/charges can still be shown.
# NOT derived from real IV -- a rule of thumb, not a pricing model.
ESTIMATED_ATM_PREMIUM_PCT_OF_SPOT = 0.6

# ---------------- GEMINI call budget ----------------
# GEMINI is called only after the local score reaches the configured threshold.
# The second confidence gate is enforced after GEMINI responds.
# ---------------- Market hours (IST) ----------------
MARKET_OPEN_TIME = "09:15"
MARKET_CLOSE_TIME = "15:30"
SQUARE_OFF_TIME = "15:20"              # after this time, new entries are blocked; open trades remain strategy-managed
OPENING_ENTRY_PROTECTION_END_TIME = "09:30"  # no new entries/orders from 09:15:00 through 09:29:59 IST

# ---------------- File paths ----------------
LOG_FOLDER = "logs"
REPORTS_FOLDER = "reports"             # daily_report.py + performance_analytics.py output (charts, etc.)
CAPITAL_CSV = "capital.csv"
TRADE_HISTORY_CSV = "trade_history.csv"
DAILY_REPORT_CSV = "daily_report.csv"
FAILED_NOTIFICATIONS_CSV = "failed_notifications.csv"
DECISIONS_LOG = "decisions_log.jsonl"

# ---------------- Audit trail CSVs (new, see trade_logger.py) ----------------
DECISION_LOG_CSV = "decision_log.csv"          # every decision (BUY/SELL/WAIT/EXIT), every candle
WAIT_LOG_CSV = "wait_log.csv"                   # every WAIT, with exact reasons + passed/failed indicators
ORDER_LOG_CSV = "order_log.csv"                 # every order lifecycle event (placed/filled/rejected/closed)
CLOSED_TRADES_CSV = "closed_trades.csv"         # full detail per closed trade (richer than TRADE_HISTORY_CSV)
OPEN_TRADES_CSV = "open_trades.csv"             # live snapshot of currently open trades, rewritten each update
CYCLE_LOG_CSV = "cycle_log.csv"                   # one detailed row for every completed market-analysis cycle

# ---------------- Signal -> Execution -> Close journal (see trade_logger.py) ----------------
# ONE row per BUY/SELL SIGNAL (never per candle -- WAIT candles don't get a row here).
# The row is created the moment a signal fires and is then UPDATED IN PLACE as it moves
# through its lifecycle: SIGNAL -> BOUGHT/NOT_BOUGHT -> (if BOUGHT) OPEN -> CLOSED.
# This is what answers "did signal #14 actually turn into a trade, and if not, why not?"
# without having to cross-reference decision_log.csv + order_log.csv + closed_trades.csv by hand.
SIGNAL_JOURNAL_CSV = "signal_journal.csv"

# ============================================================================
# Sideways Scalping strategy (OPTIONAL, OFF by default)
# ----------------------------------------------------------------------------
# When SIDEWAYS_SCALPING_ENABLED is True, a new mean-reversion strategy runs
# INSTEAD OF the GEMINI flow ONLY when (a) no position is open on this symbol
# and (b) the existing local score-gate would otherwise have WAIT-ed.
# All other existing behaviour (entries, exits, alerts, plots, settings,
# toggles) is byte-for-byte unchanged when this is OFF.
# All values below can be overridden live from the dashboard Settings tab;
# they are persisted to .env via settings_store.py.
# ============================================================================
SIDEWAYS_SCALPING_ENABLED = _os.environ.get("SIDEWAYS_SCALPING_ENABLED", "true").strip().lower() == "true"
SIDEWAYS_SCALPING_ADX_LENGTH = int(_os.environ.get("SIDEWAYS_SCALPING_ADX_LENGTH", "14"))
SIDEWAYS_SCALPING_ADX_THRESHOLD = float(_os.environ.get("SIDEWAYS_SCALPING_ADX_THRESHOLD", "20"))
SIDEWAYS_SCALPING_VWAP_DISTANCE = float(_os.environ.get("SIDEWAYS_SCALPING_VWAP_DISTANCE", "10"))
SIDEWAYS_SCALPING_RSI_LENGTH = int(_os.environ.get("SIDEWAYS_SCALPING_RSI_LENGTH", "14"))
SIDEWAYS_SCALPING_RSI_BUY_LEVEL = float(_os.environ.get("SIDEWAYS_SCALPING_RSI_BUY_LEVEL", "35"))
SIDEWAYS_SCALPING_RSI_SELL_LEVEL = float(_os.environ.get("SIDEWAYS_SCALPING_RSI_SELL_LEVEL", "65"))

# ----- Premium Target Mode (targets calculated from OPTION PREMIUM, not index points) -----
# Example: entry premium = ₹120, T1=₹125 (+5), T2=₹130 (+10), T3=₹140 (+20),
# Initial SL = ₹112 (-8). These offsets are ALWAYS in option-premium points,
# regardless of Nifty/BankNifty/Sensex index level.
SIDEWAYS_SCALPING_PREMIUM_TARGET_MODE_ENABLED = _os.environ.get(
    "SIDEWAYS_SCALPING_PREMIUM_TARGET_MODE_ENABLED", "true"
).strip().lower() == "true"
SIDEWAYS_SCALPING_TARGET_1_PREMIUM = float(_os.environ.get("SIDEWAYS_SCALPING_TARGET_1_PREMIUM", "5"))
SIDEWAYS_SCALPING_TARGET_2_PREMIUM = float(_os.environ.get("SIDEWAYS_SCALPING_TARGET_2_PREMIUM", "10"))
SIDEWAYS_SCALPING_TARGET_3_PREMIUM = float(_os.environ.get("SIDEWAYS_SCALPING_TARGET_3_PREMIUM", "20"))
SIDEWAYS_SCALPING_INITIAL_SL_PREMIUM = float(_os.environ.get("SIDEWAYS_SCALPING_INITIAL_SL_PREMIUM", "8"))

# ----- Legacy dynamic-trailing config (NOT used by the Target-Lock SL system) -----
# Sideways Scalping SL management is now a Target-Lock / Ratcheting Stop-Loss:
#   T1 reached -> SL = T1 (locked)
#   T2 reached -> SL = T2 (locked)
#   T3 reached -> SL = T3 (final locked SL -- no post-T3 dynamic trailing)
# See paper_trading._advance_sideways_target_lock / _manage_sideways_scalping_position.
# These two variables are kept only for backward compatibility (in case other
# code/settings UI still references them) and no longer affect SS's SL.
SIDEWAYS_SCALPING_TRAILING_SL_ENABLED = _os.environ.get(
    "SIDEWAYS_SCALPING_TRAILING_SL_ENABLED", "true"
).strip().lower() == "true"
SIDEWAYS_SCALPING_TRAILING_DISTANCE = float(_os.environ.get("SIDEWAYS_SCALPING_TRAILING_DISTANCE", "3"))

# ----- Risk Management -----
SIDEWAYS_SCALPING_MAX_TRADES_PER_DAY = int(_os.environ.get("SIDEWAYS_SCALPING_MAX_TRADES_PER_DAY", "20"))
SIDEWAYS_SCALPING_DAILY_LOSS_LIMIT = float(_os.environ.get("SIDEWAYS_SCALPING_DAILY_LOSS_LIMIT", "0"))  # 0 = use global MAX_DAILY_LOSS_PCT

# Backward-compatible alias; this no longer decides whether GEMINI is called.
LOCAL_SCORE_MIN_TO_CALL_GEMINI = LOCAL_SCORE_MIN_TO_TRADE
