"""
Multi-instrument candle pipeline. Runs NIFTY, BANKNIFTY, and SENSEX
simultaneously off a single Upstox WebSocket connection, each with its own
candle series, option-chain fetch, gated GEMINI decision loop, and trade
position -- sharing one capital pool, one daily risk budget, and one daily
GEMINI call budget (see risk_management.py / gemini_gate.py).

TRADING_MODE in config.py controls PAPER (default, safe) vs LIVE execution.
"""

import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone, timedelta, time as dt_time
from types import SimpleNamespace

# Windows' console defaults to the legacy cp1252 encoding, which can't print
# emoji (⚠️, etc.) used in status messages below -- this crashes the whole
# script with UnicodeEncodeError instead of just printing a warning. Force
# UTF-8 output so those prints (and any from imported modules) never crash.
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

import requests
import upstox_client

import broker
import trade_logger
import bot_process_manager
from token_manager import ensure_token, TokenExpiredError, start_daily_token_refresh_scheduler
from indicators import ema, rsi, atr, adx, supertrend
from gemini_engine import get_trade_decision as get_gemini_trade_decision
from learning_memory import get_learning_context, record_candidate, attach_trade
from risk_management import evaluate_trade_proposal, risk_state, check_daily_target_or_loss_hit
from capital_manager import get_current_capital
from profit_recovery import current_recovery_profit
from dynamic_targets import calculate_dynamic_levels, calculate_capital_target_ladder
from paper_trading import (
    log_decision, open_trade_position, notify_order_skipped,
    check_and_manage_open_position, reconcile_open_positions, get_open_position,
    close_trade_position,
)
from ntfy_notifier import notify_trading_halt
from lot_size_fetcher import get_lot_size
from gemini_gate import should_call_gemini, record_gemini_call
from logging_setup import setup_logging
from scoring_engine import compute_score
from quality_engine import evaluate_trade_quality
from sideways_scalping import evaluate as evaluate_sideways_scalping
from config import QUALITY_ENGINE_ENABLED
from market_regime import detect_regime
from expiry_resolver import ExpiryResolver
from entry_diagnostic import (
    format_diagnostic, build_local_score_gate, build_gemini_gate,
    build_option_chain_gate, build_risk_gate,
    format_full_diagnostic, derive_blocker,
)
from config import (
    INSTRUMENTS, CANDLE_MINUTES, CANDLE_STATE_DIR, SQUARE_OFF_TIME, TRADING_MODE,
    SELF_LEARNING_ENABLED, LEARNING_TOP_K, LEARNING_MIN_CASES,
    LOCAL_SCORE_MIN_TO_TRADE, GEMINI_MIN_CONFIDENCE_TO_TRADE, AI_CANDLE_HISTORY, MULTI_TARGET_ENABLED, QUIET_MODE,
    QUALITY_MIN_SCORE,
    SIDEWAYS_SCALPING_ENABLED,
    MIN_ADX_FOR_TREND,
    FAST_EXIT_MONITOR_ENABLED, FAST_EXIT_POLL_SECONDS,
    STARTUP_ENTRY_DELAY_SECONDS, LIVE_DATA_STALE_SECONDS, WS_RECONNECT_BACKOFF_SECONDS,
    IST, WARMUP_HISTORY_DAYS, OPENING_ENTRY_PROTECTION_END_TIME,
)

def _opening_entry_protection_active() -> bool:
    """Hard block for NEW entries during the first 15 minutes of the IST session.

    09:15:00 through 09:29:59 => no new order/open position.
    At 09:30:00 exactly, normal entry processing may resume.
    Existing positions are still managed by the exit engine during this window.
    """
    now = datetime.now(IST).time()
    start = dt_time(9, 15, 0)
    end_h, end_m = (int(x) for x in OPENING_ENTRY_PROTECTION_END_TIME.split(":"))
    end = dt_time(end_h, end_m, 0)
    return start <= now < end


def _meets_local_gate(score_result) -> bool:
    """Compares confidence STRENGTH only (WAIT/WEAK/STANDARD/STRONG/HIGH_CONVICTION),
    not the BUY/SELL-suffixed display label -- a BEARISH (SELL/PUT) signal must
    clear the gate exactly the same as an equally-confident BULLISH (BUY/CALL)
    one. See scoring_engine.TIER_ORDER / ScoreResult.confidence_tier.

    Also respects score_result.tradeable -- if the scoring engine flagged a
    hard-block (e.g. ADX below MIN_ADX_FOR_TREND), the gate fails even if the
    confidence_tier is high. Previously this ignored `tradeable`, so an ADX<20
    candle could clear the local gate and waste a GEMINI call on a setup the
    scoring engine itself considered non-tradeable.
    """
    if score_result is None:
        return False
    if not getattr(score_result, "tradeable", True):
        return False
    try:
        return float(score_result.confidence) >= float(LOCAL_SCORE_MIN_TO_TRADE)
    except (TypeError, ValueError):
        return False


def _score_to_wait_decision(symbol, score_result):
    """Builds a lightweight, TradeDecision-shaped object out of a WAIT-bucket
    local score, purely so it can flow through paper_trading.log_decision
    (which logs to decisions_log.jsonl, decision_log.csv, and wait_log.csv)
    without needing to spend a GEMINI call for a setup that's clearly not there yet."""
    return SimpleNamespace(
        decision="WAIT",
        confidence_score=score_result.confidence,
        market_regime=score_result.direction,
        strategy_used="Local multi-factor scoring (pre-filter)",
        reasons=score_result.reasons or ["Confidence below tradeable threshold"],
        selected_strike=None,
        option_type=None,
        entry_price=None,
        stop_loss=None,
        target_price=None,
        risk_reward_ratio=None,
    )


# ============================================================================
# FULL PER-CANDLE DIAGNOSTIC BUILDER
# ----------------------------------------------------------------------------
# Builds the data dict consumed by entry_diagnostic.format_full_diagnostic().
# Called on EVERY candle close (regardless of QUIET_MODE) so the user can see
# exactly which gate blocked each trade. This is pure data gathering -- no
# side effects, no logging, no API calls. The caller prints the result.
#
# The diagnostic reflects the state AFTER process_candle_close has finished
# its work (so GEMINI decision, risk result, etc. are all known). For early
# returns (square-off, local-score WAIT, GEMINI skip), the diagnostic is
# still built and printed with the values known up to that point.
# ============================================================================

def _build_diagnostic_data(symbol, candles, indicators, score_result, option_chain,
                            gemini_decision=None, gemini_confidence=None, gemini_reason=None,
                            risk_result=None, final_decision="WAIT",
                            ss_path=False, ss_values=None, regime=None, regime_reason=None):
    """Gather all per-candle values into a dict for format_full_diagnostic().

    Parameters
    ----------
    ss_path : bool
        True if this is the Sideways Scalping path (different ADX/VWAP/RSI
        semantics: ADX pass = sideways, VWAP/RSI use SS thresholds).
    ss_values : dict | None
        For the SS path, the per-gate PASS/FAIL + values from
        sideways_scalping.evaluate's diagnostic list.
    """
    import indicators as ind
    from config import (
        SIDEWAYS_SCALPING_ADX_THRESHOLD, SIDEWAYS_SCALPING_VWAP_DISTANCE,
        SIDEWAYS_SCALPING_RSI_BUY_LEVEL, SIDEWAYS_SCALPING_RSI_SELL_LEVEL,
        SIDEWAYS_SCALPING_RSI_LENGTH,
    )

    data = {}
    data["regime"] = regime
    data["regime_reason"] = regime_reason

    # ---- ADX ----
    adx_val = ind.adx(candles, 14) if candles else None
    data["adx_value"] = adx_val
    if ss_path:
        # SS: ADX pass = sideways (ADX < threshold)
        data["adx_pass"] = (adx_val is not None and adx_val < SIDEWAYS_SCALPING_ADX_THRESHOLD)
        data["adx_threshold_note"] = f"SS needs ADX < {SIDEWAYS_SCALPING_ADX_THRESHOLD} (sideways)"
    else:
        # GEMINI path: ADX pass = trending (ADX >= MIN_ADX_FOR_TREND, no hard-block)
        data["adx_pass"] = (adx_val is None) or (adx_val >= MIN_ADX_FOR_TREND)
        data["adx_threshold_note"] = f"needs ADX >= {MIN_ADX_FOR_TREND} (trending)"

    # ---- VWAP ----
    # Use session_price_reference (the same proxy SS uses) so VWAP distance
    # is always computable even on index candles (which carry no volume).
    vwap_val = ind.vwap(candles) if candles else None
    used_proxy = False
    if vwap_val is None and candles:
        vwap_val = ind.session_price_reference(candles)
        used_proxy = True
    last_close = candles[-1]["close"] if candles else None
    vwap_distance = (last_close - vwap_val) if (last_close is not None and vwap_val is not None) else None
    data["vwap_distance"] = vwap_distance
    if ss_path:
        # SS: VWAP pass = |distance| >= SIDEWAYS_SCALPING_VWAP_DISTANCE
        data["vwap_pass"] = (vwap_distance is not None and
                              abs(vwap_distance) >= SIDEWAYS_SCALPING_VWAP_DISTANCE)
    else:
        # GEMINI path: VWAP isn't a hard gate; treat as PASS (informational).
        # The GEMINI score already factors VWAP into the Volume sub-score.
        data["vwap_pass"] = True if vwap_distance is not None else None

    # ---- RSI ----
    rsi_val = ind.rsi(candles, 14) if candles else None
    data["rsi_value"] = rsi_val
    if ss_path:
        # SS: RSI pass = extreme (< buy_level OR > sell_level)
        data["rsi_pass"] = (rsi_val is not None and
                             (rsi_val < SIDEWAYS_SCALPING_RSI_BUY_LEVEL or
                              rsi_val > SIDEWAYS_SCALPING_RSI_SELL_LEVEL))
    else:
        # GEMINI path: RSI pass = in healthy range (not extreme against direction)
        # Use the same logic as scoring_engine._score_momentum.
        if score_result and rsi_val is not None:
            direction = score_result.direction
            if direction == "BULLISH":
                data["rsi_pass"] = 45 <= rsi_val <= 70
            else:
                data["rsi_pass"] = 30 <= rsi_val <= 55
        else:
            data["rsi_pass"] = None

    # ---- EMA ----
    ema20 = ind.ema(candles, 20) if candles else None
    ema50 = ind.ema(candles, 50) if candles else None
    if score_result and ema20 is not None and ema50 is not None:
        direction = score_result.direction
        if direction == "BULLISH":
            ema_pass = ema20 > ema50
            data["ema_detail"] = f"EMA20={_fmt_diag(ema20)} > EMA50={_fmt_diag(ema50)} (bullish)"
        else:
            ema_pass = ema20 < ema50
            data["ema_detail"] = f"EMA20={_fmt_diag(ema20)} < EMA50={_fmt_diag(ema50)} (bearish)"
        data["ema_pass"] = ema_pass
    else:
        data["ema_pass"] = None
        data["ema_detail"] = "EMA20/EMA50 not computable yet"

    # ---- Per-factor scores (from score_result) ----
    factors_dict = {}
    if score_result and score_result.factors:
        for f in score_result.factors:
            if hasattr(f, "name"):
                factor_name = f.name
                score_pct = getattr(f, "score_pct", 0)
                weight = getattr(f, "weight", 0)
                contribution = getattr(f, "contribution", 0)
            elif isinstance(f, dict):
                factor_name = f.get("name")
                score_pct = f.get("score_pct", 0)
                weight = f.get("weight", 0)
                contribution = f.get("contribution", 0)
            else:
                continue
            if not factor_name:
                continue
            factors_dict[factor_name] = {
                "score_pct": score_pct,
                "weight": weight,
                "contribution": contribution,
            }
    data["factors"] = factors_dict

    # ---- Local confidence summary ----
    if score_result:
        data["local_confidence"] = score_result.confidence
        data["local_confidence_tier"] = score_result.confidence_tier
        data["local_direction"] = score_result.direction
    else:
        data["local_confidence"] = None
        data["local_confidence_tier"] = "—"
        data["local_direction"] = "—"

    # ---- GEMINI ----
    data["gemini_decision"] = gemini_decision  # "WAIT"/"BUY"/"SELL"/"SKIP"/"N/A"/"ERROR"/None
    data["gemini_confidence"] = gemini_confidence
    data["gemini_reason"] = gemini_reason or ""

    # ---- Option chain ----
    if not option_chain:
        data["option_chain_pass"] = False
        data["option_chain_detail"] = "no data returned"
    elif option_chain.get("error"):
        data["option_chain_pass"] = False
        data["option_chain_detail"] = f"error: {option_chain['error']}"
    else:
        strikes = option_chain.get("strikes") or []
        spot = option_chain.get("spot_price")
        if not strikes or spot is None:
            data["option_chain_pass"] = False
            data["option_chain_detail"] = "spot or strikes missing"
        else:
            data["option_chain_pass"] = True
            data["option_chain_detail"] = f"spot={spot}, {len(strikes)} strikes near ATM, expiry={option_chain.get('expiry', '—')}"

    # ---- Final risk result ----
    if risk_result:
        if risk_result.get("approved"):
            data["risk_reject_reason"] = None
        else:
            data["risk_reject_reason"] = risk_result.get("reason", "rejected")
    else:
        data["risk_reject_reason"] = None

    # ---- SS-specific: reversal candle ----
    if ss_path and ss_values:
        # ss_values is the diagnostic list returned by sideways_scalping.evaluate
        # Find the Reversal gate's status
        for gate in ss_values:
            if gate.get("name") == "Reversal":
                data["reversal_pass"] = (gate.get("status") == "PASS")
                break
        else:
            data["reversal_pass"] = None
    else:
        data["reversal_pass"] = None

    # ---- Final decision ----
    data["final_decision"] = final_decision

    # ---- Derive blocker ----
    data["blocked_by"] = derive_blocker(data)

    return data


def _fmt_diag(v, prec=2):
    """Small helper for EMA detail formatting."""
    if v is None:
        return "—"
    try:
        return f"{float(v):.{prec}f}"
    except Exception:
        return str(v)


def _print_full_diagnostic(symbol, candles, data):
    """Print the full per-candle diagnostic block to the Live Console.

    ALWAYS prints, regardless of QUIET_MODE -- the user explicitly asked for
    this so they can see exactly why each of the 95 rejected trades was
    blocked. The candle close timestamp comes from the last candle's start
    time + CANDLE_MINUTES (or 'now' if no candles yet).
    """
    if candles:
        last = candles[-1]
        start = last.get("start")
        if start is not None:
            try:
                # start may be a datetime or an isoformat string
                from datetime import datetime as _dt
                if isinstance(start, _dt):
                    candle_time = start.strftime("%H:%M")
                else:
                    candle_time = str(start)[-8:-3]  # crude extraction if string
            except Exception:
                candle_time = "?"
        else:
            candle_time = "?"
    else:
        candle_time = "?"

    try:
        block = format_full_diagnostic(symbol, candle_time, data)
        print("\n" + "=" * 60)
        print(block)
        print("=" * 60)
    except Exception as e:
        # Never let a diagnostic-printing failure kill the candle loop.
        print(f"[{symbol}] (diagnostic print failed: {e})")


setup_logging()
logger = logging.getLogger(__name__)


BOT_PROCESS_STARTED_AT = time.monotonic()


def startup_entry_blocked():
    """Compatibility helper; startup entry blocking is disabled."""
    elapsed = time.monotonic() - BOT_PROCESS_STARTED_AT
    remaining = max(0.0, STARTUP_ENTRY_DELAY_SECONDS - elapsed)
    return remaining > 0, remaining


class InstrumentPipeline:
    """Holds all per-instrument state (previously module-level globals)."""

    def __init__(self, symbol: str, instrument_key: str, expiry: str, strike_range: int):
        self.symbol = symbol
        self.instrument_key = instrument_key
        # `expiry` is the CONFIGURED value from config.py -- kept here for
        # reference / debugging, but the LIVE value used for every option
        # chain request is resolved dynamically by self._expiry_resolver
        # (see expiry_resolver.py). The configured value is treated only as
        # a HINT -- if the broker no longer lists it, the resolver picks
        # the nearest valid future expiry automatically.
        self._configured_expiry = expiry
        self._expiry_resolver = ExpiryResolver(symbol, instrument_key, configured_expiry=expiry)
        self.strike_range = strike_range
        self.candles = []
        self.current_candle = None
        self._load_persisted_candles()
        # Guards every call into check_and_manage_open_position for this
        # symbol -- both the 5-minute candle-close path (below) and the
        # fast exit monitor (run_fast_exit_monitor, on its own thread) can
        # trigger one, and they must never run concurrently for the same
        # symbol (e.g. the fast monitor closing a position while a candle
        # close is mid-way through evaluating it).
        self._exit_lock = threading.Lock()
        # Resolved option contract cache for the fast exit monitor, keyed by
        # (strike, option_type, expiry) -- the instrument_key for a given
        # option contract never changes intraday, so this is safe to reuse
        # for as long as a position stays open on that strike.
        self._contract_cache = {}
        # Exact option LTPs are fed by the same Upstox V3 WebSocket used for
        # the index candles. This removes the old REST quote round-trip from
        # the critical SL/target exit path.
        self._last_option_ltp = None
        self._last_option_ltt = None

    @property
    def expiry(self) -> str:
        """Dynamically resolved active expiry for this instrument.

        Delegates to ExpiryResolver, which:
          - prefers the configured expiry if it's still valid/listed,
          - otherwise picks the nearest valid future expiry from the
            broker's live list,
          - caches the result, rolls automatically when one expires,
          - and falls back to the last known good value if the broker
            is temporarily unreachable (never raises).
        """
        resolved = self._expiry_resolver.get_active_expiry()
        return resolved if resolved else self._configured_expiry

    # ---------- candle persistence across restarts ----------
    def _state_path(self):
        os.makedirs(CANDLE_STATE_DIR, exist_ok=True)
        return os.path.join(CANDLE_STATE_DIR, f"{self.symbol}.json")

    def _load_persisted_candles(self):
        path = self._state_path()
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            self.candles = [
                {**c, "start": datetime.fromisoformat(c["start"])} for c in raw
            ]
            logger.info("[%s] Loaded %d persisted candles from disk.", self.symbol, len(self.candles))
        except Exception as e:
            logger.warning("[%s] Failed to load persisted candles: %s", self.symbol, e)

    def _persist_candles(self):
        try:
            serializable = [{**c, "start": c["start"].isoformat()} for c in self.candles]
            with open(self._state_path(), "w", encoding="utf-8") as f:
                json.dump(serializable, f)
        except Exception as e:
            logger.warning("[%s] Failed to persist candles: %s", self.symbol, e)

    # ---------- indicators ----------
    def compute_indicators(self):
        if len(self.candles) < 15:
            return None
        trend, st_value = supertrend(self.candles, 10, 3)
        return {
            "ema9": round(ema(self.candles, 9), 2) if ema(self.candles, 9) else None,
            "ema20": round(ema(self.candles, 20), 2) if ema(self.candles, 20) else None,
            "rsi14": round(rsi(self.candles, 14), 2) if rsi(self.candles, 14) else None,
            "atr14": round(atr(self.candles, 14), 2) if atr(self.candles, 14) else None,
            "adx14": round(adx(self.candles, 14), 2) if adx(self.candles, 14) else None,
            "supertrend_direction": trend,
            "supertrend_value": round(st_value, 2) if st_value else None,
        }

    # ---------- option chain ----------
    def fetch_option_chain_summary(self):
        access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
        configuration = upstox_client.Configuration()
        configuration.access_token = access_token
        api_instance = upstox_client.OptionsApi(upstox_client.ApiClient(configuration))

        # `self.expiry` is now a PROPERTY that resolves dynamically via
        # ExpiryResolver -- it returns the configured expiry if still valid,
        # otherwise the nearest valid future expiry the broker lists.
        # Capture it once per call so the log/response stay consistent even
        # if the resolver's cache TTL crossed mid-call.
        current_expiry = self.expiry

        try:
            response = api_instance.get_put_call_option_chain(self.instrument_key, current_expiry)
        except upstox_client.rest.ApiException as e:
            if e.status == 401:
                # Token died mid-session (this is EXACTLY what happened on
                # 2026-08-11 ~10:57 IST -- see token_manager.py). Unlike
                # broker.py's calls, this fetch previously had NO retry here,
                # so once the token expired, every candle's option-chain
                # fetch failed forever, current_ltp went permanently None,
                # and open positions were skipped by check_and_manage_open_
                # position ("skipping check") no matter how far price moved --
                # they never got a chance to hit their target/stop-loss exit.
                logger.warning("[%s] Option chain fetch got 401 -- refreshing token and retrying once.", self.symbol)
                try:
                    ensure_token(force=True)
                    access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
                    configuration.access_token = access_token
                    response = api_instance.get_put_call_option_chain(self.instrument_key, current_expiry)
                except TokenExpiredError as te:
                    logger.error("[%s] Option chain fetch: token refresh failed after 401: %s", self.symbol, te)
                    print(f"   [{self.symbol}] ⚠️ OPTION CHAIN FETCH FAILED -- Upstox token expired and could not "
                          f"be refreshed automatically. Any open position is now flying blind (no exit checks) "
                          f"until you paste a fresh token in Settings. Details: {te}")
                    return {"error": f"token expired: {te}"}
                except Exception as e2:
                    logger.error("[%s] Option chain retry after token refresh FAILED: %s", self.symbol, e2)
                    print(f"   [{self.symbol}] ⚠️ OPTION CHAIN FETCH FAILED after token refresh: {e2}")
                    return {"error": str(e2)}
            else:
                logger.error("[%s] Option chain fetch FAILED (expiry=%s): %s", self.symbol, current_expiry, e)
                print(f"   [{self.symbol}] ⚠️ OPTION CHAIN FETCH FAILED (expiry={current_expiry}): {e}")
                return {"error": str(e)}
        except Exception as e:
            logger.error("[%s] Option chain fetch FAILED (expiry=%s): %s", self.symbol, current_expiry, e)
            print(f"   [{self.symbol}] ⚠️ OPTION CHAIN FETCH FAILED (expiry={current_expiry}): {e}")
            return {"error": str(e)}

        if not response.data:
            # The most likely cause at this point is that the cached expiry
            # just expired mid-session (broker stopped returning chain data
            # for it) -- force the resolver to re-fetch the broker's live
            # list and roll to the next valid future expiry, then retry
            # ONCE. This is what makes the bot auto-roll without a restart
            # when a weekly expiry lapses.
            logger.error("[%s] Option chain returned NO DATA for expiry=%s -- forcing expiry re-resolve.",
                         self.symbol, current_expiry)
            self._expiry_resolver.invalidate()
            new_expiry = self._expiry_resolver.get_active_expiry(force_refresh=True)
            if new_expiry and new_expiry != current_expiry:
                print(f"   [{self.symbol}] ⚠️ Expiry {current_expiry} no longer returned data -- "
                      f"rolled to {new_expiry}.")
                current_expiry = new_expiry
                try:
                    response = api_instance.get_put_call_option_chain(self.instrument_key, current_expiry)
                except Exception as e2:
                    logger.error("[%s] Option chain retry FAILED (expiry=%s): %s",
                                 self.symbol, current_expiry, e2)
                    print(f"   [{self.symbol}] ⚠️ Option chain retry failed for expiry={current_expiry}: {e2}")
                    return {"error": str(e2)}
            if not response or not response.data:
                print(f"   [{self.symbol}] ⚠️ Option chain returned no data for expiry '{current_expiry}'. "
                      f"Broker may be temporarily unavailable -- will retry next candle.")
                return {"error": "No option chain data returned"}

        spot = response.data[0].underlying_spot_price
        near_atm = [d for d in response.data if abs(d.strike_price - spot) <= self.strike_range]

        strikes = []
        total_call_oi, total_put_oi = 0, 0

        for d in near_atm:
            call = d.call_options.market_data
            put = d.put_options.market_data
            call_greeks = d.call_options.option_greeks
            put_greeks = d.put_options.option_greeks

            total_call_oi += call.oi or 0
            total_put_oi += put.oi or 0

            strikes.append({
                "strike": d.strike_price,
                "call": {
                    "ltp": call.ltp, "oi": call.oi, "volume": call.volume,
                    "bid": call.bid_price, "ask": call.ask_price,
                    "iv": call_greeks.iv, "delta": call_greeks.delta,
                    "theta": call_greeks.theta, "vega": call_greeks.vega,
                },
                "put": {
                    "ltp": put.ltp, "oi": put.oi, "volume": put.volume,
                    "bid": put.bid_price, "ask": put.ask_price,
                    "iv": put_greeks.iv, "delta": put_greeks.delta,
                    "theta": put_greeks.theta, "vega": put_greeks.vega,
                },
            })

        pcr = round(total_put_oi / total_call_oi, 3) if total_call_oi else None

        # Use the actually-resolved current_expiry (not self.expiry again,
        # which could differ if the cache rolled in the meantime) so the
        # logged/traded expiry is always the one this response was fetched
        # against.
        return {"spot_price": spot, "expiry": current_expiry, "pcr": pcr, "strikes": strikes}

    def build_market_summary(self):
        last_candle = self.candles[-1] if self.candles else None
        return {
            "timestamp": datetime.now(IST).isoformat(),
            "instrument": self.symbol,
            "instrument_key": self.instrument_key,
            "candle_timeframe_minutes": CANDLE_MINUTES,
            "last_candle": {
                "start": last_candle["start"].isoformat() if last_candle else None,
                "open": last_candle["open"] if last_candle else None,
                "high": last_candle["high"] if last_candle else None,
                "low": last_candle["low"] if last_candle else None,
                "close": last_candle["close"] if last_candle else None,
            } if last_candle else None,
            "indicators": self.compute_indicators(),
            "option_chain": self.fetch_option_chain_summary(),
        }

    @staticmethod
    def find_strike_data(option_chain, strike, option_type):
        if not option_chain or "strikes" not in option_chain:
            return None
        for s in option_chain["strikes"]:
            if s["strike"] == strike:
                return s["call"] if option_type == "CALL" else s["put"]
        return None

    def is_near_square_off(self):
        now = datetime.now(IST).strftime("%H:%M")
        return now >= SQUARE_OFF_TIME

    # ---------- fast exit monitor (runs between candle closes) ----------
    def _resolve_open_position_contract(self, position):
        """Resolve the instrument_key for the currently open position's
        exact option contract, caching the result -- it doesn't change for
        as long as the position stays open on that strike/expiry. Returns
        the instrument_key string, or None if it couldn't be resolved
        (logged once, not on every poll)."""
        cache_key = (position.get("strike"), position.get("option_type"), position.get("expiry"))
        if cache_key in self._contract_cache:
            return self._contract_cache[cache_key]

        try:
            contract = broker.find_option_instrument_key(
                position.get("underlying_instrument_key"),
                position.get("expiry"),
                position.get("strike"),
                position.get("option_type"),
            )
        except Exception as e:
            logger.warning("[%s] fast exit monitor: contract resolution failed: %s", self.symbol, e)
            return None

        instrument_key = contract.get("instrument_key") if contract else None
        if instrument_key:
            self._contract_cache[cache_key] = instrument_key
        return instrument_key

    def on_option_tick(self, instrument_key, ltp, ltt=None):
        """Handle a real-time tick for this position's exact option contract.

        Exit management is event-driven: every WebSocket option tick is
        eligible for an immediate SL/T1/T2/T3 check. No Upstox REST quote call
        is made on this hot path.
        """
        if ltp is None or float(ltp) <= 0:
            return

        position = get_open_position(self.symbol)
        if position is None:
            return

        expected_key = self._resolve_open_position_contract(position)
        if expected_key != instrument_key:
            return

        self._last_option_ltp = float(ltp)
        self._last_option_ltt = ltt

        # ---- Priority 1 (highest): daily settings Target/Max-Loss override.
        # Checked FIRST, using this tick's just-updated live price -- if
        # today's TOTAL live P&L (realized + unrealized, all instruments)
        # has crossed Today's Targeted Amount / Today's Max Loss Amount, that
        # overrides everything below: EVERY open position (this one
        # included) gets force-closed and the bot stops, regardless of what
        # this trade's own T1/T2/T3 ladder or base SL (priorities 2/3, see
        # paper_trading._manage_universal_target_lock) would otherwise do.
        # No need to also run the normal per-trade exit check further down
        # in that case -- the force-close already handles this position.
        try:
            if check_total_pnl_and_maybe_shutdown():
                return
        except Exception:
            logger.exception("[%s] Daily target/max-loss pre-check failed (on_option_tick).", self.symbol)

        # ---- Priorities 2/3: this trade's own T1/T2/T3 ladder + base SL --
        # Do not let a slow LIVE broker exit call block the WebSocket callback
        # or create a pile of concurrent exit workers. The next tick will be
        # picked up after the current manager releases the lock.
        if not self._exit_lock.acquire(blocking=False):
            return
        try:
            if get_open_position(self.symbol) is None:
                return
            still_open = check_and_manage_open_position(
                self.symbol, candles=self.candles, override_ltp=float(ltp),
            )
            if not still_open:
                # Keep the contract cached for this session, but the position
                # file is gone so no further ticks can trigger an exit.
                logger.info("[%s] WebSocket exit completed at LTP=%s.", self.symbol, ltp)
        except Exception:
            logger.exception("[%s] WebSocket option-tick exit check failed.", self.symbol)
        finally:
            self._exit_lock.release()

        # Safety net: that trade close (if any) may itself have just pushed
        # realized P&L past the threshold -- paper_trading.close_trade_position
        # already checks this post-close, but a second check here is cheap
        # and catches anything in between.
        try:
            check_total_pnl_and_maybe_shutdown()
        except Exception:
            logger.exception("[%s] check_total_pnl_and_maybe_shutdown raised (on_option_tick).", self.symbol)

    def subscribe_open_position(self, streamer_obj):
        """Resolve and subscribe the currently-open option in low-latency LTPC
        mode. LTPC is enough for SL/target decisions and is much lighter than
        the full option-chain REST request."""
        position = get_open_position(self.symbol)
        if position is None:
            return None
        key = self._resolve_open_position_contract(position)
        if not key:
            return None
        try:
            with _option_subscription_lock:
                if key in subscribed_option_keys:
                    option_key_to_pipeline[key] = self
                    return key
                streamer_obj.subscribe([key], "ltpc")
                subscribed_option_keys.add(key)
                option_key_to_pipeline[key] = self
            logger.info("[%s] Subscribed exact option %s in LTPC mode.", self.symbol, key)
            return key
        except Exception as exc:
            logger.warning("[%s] Exact option subscription failed for %s: %s", self.symbol, key, exc)
            return None

    def fast_exit_check(self):
        """Safety/resubscription watchdog.

        The primary exit path is the WebSocket option tick handler above.
        This watchdog intentionally does NOT call broker.get_live_ltp() anymore;
        that REST request was the source of avoidable latency in the exit path.
        It only makes sure an open option is subscribed and, if a cached tick
        exists, re-runs the local exit manager with that latest value.
        """
        position = get_open_position(self.symbol)
        if position is None:
            return

        try:
            global streamer
            if streamer is not None:
                key = self.subscribe_open_position(streamer)
                if key:
                    _subscribe_option_key(key, self)
        except Exception:
            pass

        if self._last_option_ltp is None:
            return

        with self._exit_lock:
            if get_open_position(self.symbol) is None:
                return
            check_and_manage_open_position(
                self.symbol, candles=self.candles,
                override_ltp=self._last_option_ltp,
            )

    def process_candle_close(self, summary):
        cycle_started = time.monotonic()
        """
        Runs on every candle close. Local position management (SL/target/time
        exit) ALWAYS runs -- it costs nothing. GEMINI is only called if the
        gate allows it (see gemini_gate.py), to stay within free-tier quota.

        DIAGNOSTIC POLICY (added 2026-08-10)
        ------------------------------------
        EVERY candle close prints the full per-candle diagnostic block in
        the user-requested format, regardless of QUIET_MODE:

            NIFTY 13:30

            ADX:              PASS
            ADX value:        17.46

            VWAP:
            distance:         +32.38
            condition:        PASS/FAIL

            RSI:
            value:            XX
            condition:        PASS/FAIL

            EMA:
            condition:        PASS/FAIL

            Trend score:      XX/35
            Momentum score:   XX/25
            Volume score:     XX/0
            Price action:     PASS/FAIL

            GEMINI:
            decision:         WAIT
            confidence:       XX%

            Option chain:     PASS

            FINAL:
            ❌ NO TRADE

            BLOCKED BY:
            <exact condition>

        This is implemented via a try/finally so the diagnostic ALWAYS prints
        at the end, regardless of which return path the method took. The
        state is tracked in `diag_state` as the method progresses.
        """
        # Track state for the final diagnostic printout.
        # Updated as the method progresses; printed once in the `finally` block.
        diag_state = {
            "gemini_decision": None,    # "WAIT"/"BUY"/"SELL"/"SKIP"/"N/A"/"ERROR"
            "gemini_confidence": None,
            "gemini_reason": None,
            "risk_result": None,
            "final_decision": "WAIT",
            "ss_path": False,
            "ss_values": None,
            "gemini_called": False,
            "strategy": None,
            "error": None,
        }

        try:
            self._process_candle_close_inner(summary, diag_state)
        except Exception as e:
            # Never let an exception in the inner method kill the candle
            # loop without at least printing the diagnostic.
            logger.error("[%s] process_candle_close raised: %s", self.symbol, e)
            diag_state["final_decision"] = f"ERROR: {e}"
            diag_state["error"] = str(e)
        finally:
            # ALWAYS print the full per-candle diagnostic, regardless of
            # QUIET_MODE or which return path was taken above.
            try:
                indicators = summary.get("indicators")
                regime, regime_reason = detect_regime(self.candles)
                score_result = compute_score(self.symbol, self.candles, regime=regime)
                option_chain = summary.get("option_chain")
                data = _build_diagnostic_data(
                    self.symbol, self.candles, indicators, score_result, option_chain,
                    gemini_decision=diag_state.get("gemini_decision"),
                    gemini_confidence=diag_state.get("gemini_confidence"),
                    gemini_reason=diag_state.get("gemini_reason"),
                    risk_result=diag_state.get("risk_result"),
                    final_decision=diag_state.get("final_decision", "WAIT"),
                    ss_path=diag_state.get("ss_path", False),
                    ss_values=diag_state.get("ss_values"),
                    regime=diag_state.get("regime") or regime,
                    regime_reason=diag_state.get("regime_reason") or regime_reason,
                )
                _print_full_diagnostic(self.symbol, self.candles, data)
            except Exception as e:
                print(f"[{self.symbol}] (diagnostic build failed: {e})")
            # One durable audit row per completed candle-analysis cycle.
            # This runs even for WAIT, skipped GEMINI, risk rejection, or error.
            try:
                import trade_logger as _cycle_logger
                _cycle_score = compute_score(self.symbol, self.candles, regime=diag_state.get("regime") or detect_regime(self.candles)[0])
                _cycle_option_chain = summary.get("option_chain")
                _last = self.candles[-1] if self.candles else {}
                _cycle_logger.log_cycle_event(
                    self.symbol,
                    candle=str(_last.get("start") or ""),
                    regime=diag_state.get("regime"),
                    local_confidence=getattr(_cycle_score, "confidence", None),
                    local_direction=getattr(_cycle_score, "direction", None),
                    local_tradeable=getattr(_cycle_score, "tradeable", None),
                    option_chain=bool(_cycle_option_chain and not _cycle_option_chain.get("error")),
                    gemini_called=bool(diag_state.get("gemini_called")),
                    gemini_decision=diag_state.get("gemini_decision"),
                    gemini_confidence=diag_state.get("gemini_confidence"),
                    strategy=diag_state.get("strategy"),
                    final_decision=diag_state.get("final_decision"),
                    blocked_by=(data.get("blocked_by") if 'data' in locals() else None),
                    position_open=bool(get_open_position(self.symbol)),
                    elapsed_sec=time.monotonic() - cycle_started,
                    error=diag_state.get("error"),
                )
            except Exception as _log_exc:
                logger.warning("[%s] cycle audit log failed: %s", self.symbol, _log_exc)

    def _process_candle_close_inner(self, summary, diag_state):
        """Inner body of process_candle_close. Updates `diag_state` as it
        goes so the outer finally block can print the full diagnostic."""
        indicators = summary.get("indicators")
        regime, regime_reason = detect_regime(self.candles)
        diag_state["regime"] = regime
        diag_state["regime_reason"] = regime_reason
        score_result = compute_score(self.symbol, self.candles, regime=regime)
        option_chain = summary.get("option_chain")

        if self.is_near_square_off():
            # Block new entries near market close, but never force-close an
            # open trade. The strategy SL/T1/T2/T3 lifecycle remains active.
            with self._exit_lock:
                check_and_manage_open_position(self.symbol, summary, candles=self.candles)
            diag_state["final_decision"] = "WAIT"
            diag_state["gemini_decision"] = "N/A"
            diag_state["gemini_reason"] = "near market close — new entries disabled; open trade remains strategy-managed"
            return

        with self._exit_lock:
            position_open = check_and_manage_open_position(self.symbol, summary, candles=self.candles)

        # HARD OPENING PROTECTION: the first 15 minutes (09:15:00-09:29:59 IST)
        # are analysis/position-management only. Do not call GEMINI for an entry
        # and do not allow any new order to be opened during this window.
        if _opening_entry_protection_active():
            diag_state["final_decision"] = "WAIT"
            diag_state["gemini_decision"] = "NOT_CALLED"
            diag_state["gemini_reason"] = (
                "Opening 15-minute protection active (09:15-09:30 IST); "
                "new entries/orders disabled."
            )
            if not QUIET_MODE:
                print(f"   [{self.symbol}] OPENING PROTECTION -> WAIT: no new entries/orders until 09:30 IST.")
            if score_result is not None:
                wait_decision = _score_to_wait_decision(self.symbol, score_result)
                wait_decision.reasons.append(diag_state["gemini_reason"])
                log_decision(wait_decision, summary, score_result=score_result, source="OPENING_PROTECTION")
            return

        # Live entries are allowed from 09:30 IST onward. Historical candles are
        # already backfilled before the live WebSocket begins, so there is no artificial
        # five-minute entry delay.

        # ------------------------------------------------------------
        # STRICT TWO-STAGE ENTRY PIPELINE
        # ------------------------------------------------------------
        # Stage 1: local confidence MUST reach the configured hard floor.
        # Only then is GEMINI allowed to run. This prevents wasted AI calls and
        # guarantees the AI is confirming an already-qualified local setup.
        # Stage 2: GEMINI must independently reach the same hard floor and agree
        # on direction/option type. A third overall-quality gate is applied later.
        decision = None
        ai_source = "GEMINI"

        local_gate_passed = bool(score_result and score_result.tradeable and
                                 float(score_result.confidence) >= float(LOCAL_SCORE_MIN_TO_TRADE))
        if not local_gate_passed:
            local_value = score_result.confidence if score_result is not None else None
            diag_state["final_decision"] = "WAIT"
            diag_state["gemini_decision"] = "NOT_CALLED"
            diag_state["gemini_reason"] = (
                f"LOCAL_FIRST_GATE_FAILED: confidence={local_value}; "
                f"required={LOCAL_SCORE_MIN_TO_TRADE}. GEMINI was not called."
            )
            if not QUIET_MODE:
                print(f"   [{self.symbol}] LOCAL FIRST GATE FAILED -> WAIT "
                      f"(confidence={local_value}, required={LOCAL_SCORE_MIN_TO_TRADE})")
            if score_result is not None:
                wait_decision = _score_to_wait_decision(self.symbol, score_result)
                wait_decision.reasons.append(diag_state["gemini_reason"])
                log_decision(wait_decision, summary, score_result=score_result, source="LOCAL_GATE")
            return

        if not QUIET_MODE:
            print(f"   [{self.symbol}] LOCAL FIRST GATE PASSED "
                  f"({score_result.confidence:.2f} >= {LOCAL_SCORE_MIN_TO_TRADE}). Proceeding to GEMINI...")

        if decision is None:
            # --- GEMINI call gate (budget/hours/cooldown + local-first threshold) ---
            # NEW: pass local_confidence_tier so a STANDARD+ local score can
            # bypass the event-based signal check (see gemini_gate.py docstring).
            # This is the fix for "almost all WAIT decisions" -- previously a
            # strong state-based setup would skip GEMINI if no EMA9/EMA20 cross
            # / RSI extreme / Supertrend flip happened on THIS specific candle.
            local_tier = score_result.confidence_tier if score_result else None
            allowed, gate_reason = should_call_gemini(
                self.symbol, score_result.confidence if score_result else None, force=False,
            )
            if not allowed:
                # GEMINI was skipped -- log a structured diagnostic so the user
                # can see exactly why (rate-limit / no event / daily budget).
                # The local score DID clear the gate here (otherwise we'd have
                # returned above), so this is a "GEMINI-skip" WAIT, not a
                # "local-score-too-low" WAIT.
                local_gate = build_local_score_gate(score_result)
                diagnostic = [
                    local_gate,
                    build_gemini_gate(False, gate_reason),
                    build_option_chain_gate(option_chain),
                    build_risk_gate(None),
                ]
                print(f"   [{self.symbol}] GEMINI call skipped: {gate_reason}")
                print(format_diagnostic(self.symbol, diagnostic))
                if score_result is not None:
                    wait_decision = _score_to_wait_decision(self.symbol, score_result)
                    wait_decision.reasons.append(format_diagnostic(self.symbol, diagnostic))
                    log_decision(wait_decision, summary, score_result=score_result,
                                 source="GEMINI_SKIP")
                diag_state["final_decision"] = "WAIT"
                diag_state["gemini_decision"] = "SKIP"
                diag_state["gemini_reason"] = gate_reason
                if not QUIET_MODE:
                    print()
                return

            if not QUIET_MODE:
                print(f">>> [{self.symbol}] Calling GEMINI ({gate_reason}"
                      f"{', local score ' + str(score_result.confidence) + ' (' + score_result.decision_label + ')' if score_result else ''})...\n")
            learning_context = {}
            learning_case_id = None
            try:
                if SELF_LEARNING_ENABLED:
                    learning_context = get_learning_context(
                        summary, score_result=score_result, instrument=self.symbol, top_k=LEARNING_TOP_K
                    )
                    # Do not let a tiny sample dominate the model. The memory is still
                    # collected from day one, but it becomes decision context only after
                    # the configured minimum number of closed cases.
                    if int(learning_context.get("sample_size") or 0) < LEARNING_MIN_CASES:
                        learning_context["learning_status"] = (
                            f"warming up ({learning_context.get('sample_size', 0)}/{LEARNING_MIN_CASES} closed cases)"
                        )
                        learning_context["similar_historical_cases"] = []
                    else:
                        learning_context["learning_status"] = "ACTIVE"

                # Send the complete decision snapshot: recent candle history, current
                # indicators, option chain, regime, local factor breakdown, and validated
                # outcome-memory. GEMINI is the only AI provider in this build.
                local_analysis = {
                    "instrument": score_result.instrument if score_result else self.symbol,
                    "direction": score_result.direction if score_result else None,
                    "confidence": score_result.confidence if score_result else None,
                    "decision_label": score_result.decision_label if score_result else None,
                    "confidence_tier": score_result.confidence_tier if score_result else None,
                    "tradeable": score_result.tradeable if score_result else False,
                    "regime": score_result.regime if score_result else regime,
                    "reasons": score_result.reasons if score_result else [],
                    "passed_indicators": score_result.passed_indicators if score_result else [],
                    "failed_indicators": score_result.failed_indicators if score_result else [],
                    "factors": [
                        ({"name": f.name, "weight": getattr(f, "weight", 0), "score_pct": getattr(f, "score_pct", 0),
                          "contribution": getattr(f, "contribution", 0), "passed": getattr(f, "passed", []), "failed": getattr(f, "failed", [])}
                         if hasattr(f, "name") else f)
                        for f in (score_result.factors if score_result else [])
                        if hasattr(f, "name") or isinstance(f, dict)
                    ],
                }
                ai_summary = dict(summary)
                ai_summary["candle_history"] = self.candles[-AI_CANDLE_HISTORY:]
                ai_summary["current_regime"] = {"name": regime, "reason": regime_reason}
                # Send the LIVE capital/recovery state on every Gemini call so
                # strike selection and T1 are based on the balance actually
                # available at decision time.
                _live_balance = float(get_current_capital())
                _recovery_profit = float(current_recovery_profit())
                _sl_budget = _recovery_profit if _recovery_profit > 0 else 600.0
                ai_summary["capital_plan"] = {
                    "current_balance": round(_live_balance, 2),
                    "primary_target_rate_pct": 4.0,
                    "primary_target_profit_rupees": round(_live_balance * 0.04, 2),
                    "previous_winning_trade_net_profit_rupees": round(_recovery_profit, 2),
                    "is_first_trade_without_previous_profit": _recovery_profit <= 0,
                    "first_trade_sl_budget_rupees": 600.0,
                    "stop_loss_budget_rupees": round(_sl_budget, 2),
                    "target_priority": "T2_FINAL_4PCT",
                    "t1_profit_rate_pct_of_balance": 2.8,
                    "t1_share_of_t2_pct": 70.0,
                    "pre_t2_sl_lock_progress_pct": 80.0,
                    "t2_is_final_exit": True,
                    "entry_policy": "BUY_ONLY",
                    "capital_deployment_policy": "MAXIMUM_AFFORDABLE_WITHIN_RISK_BUDGET",
                }

                # Mark the cycle as GEMINI-called BEFORE the network request.
                # This keeps the audit table truthful even when Gemini returns
                # 429/5xx or the response cannot be parsed.
                diag_state["gemini_called"] = True
                # Count the attempt before the network request. A failed 429
                # must still consume this bot's local call budget; otherwise
                # every 5-minute cycle can hammer an already exhausted quota.
                record_gemini_call(self.symbol)
                decision = get_gemini_trade_decision(ai_summary, learning_context, local_analysis)
                ai_source = "GEMINI"
                if SELF_LEARNING_ENABLED:
                    learning_case_id = record_candidate(summary, decision, score_result=score_result)
            except Exception as e:
                # Keep the exact API/network/parse reason in BOTH the detailed
                # diagnostic and the durable cycle-log Error column. The UI
                # must never reduce a real Gemini failure to just "ERROR".
                error_text = str(e).strip() or e.__class__.__name__
                logger.error("[%s] GEMINI AI call failed: %s", self.symbol, error_text)
                if not QUIET_MODE:
                    print(f"   [{self.symbol}] GEMINI CALL FAILED -> {error_text}")
                    print(f"   [{self.symbol}] Action: WAIT this cycle; no AI trade will be executed.\n")
                if score_result is not None:
                    log_decision(_score_to_wait_decision(self.symbol, score_result), summary, score_result=score_result,
                                 source="GEMINI_ERROR")
                diag_state["final_decision"] = "WAIT"
                diag_state["gemini_decision"] = "ERROR"
                diag_state["gemini_reason"] = error_text
                diag_state["error"] = error_text
                return

        # Track GEMINI decision for the final diagnostic only when the AI path ran.
        if ai_source == "GEMINI":
            diag_state["gemini_decision"] = decision.decision
            diag_state["gemini_confidence"] = decision.confidence_score
            diag_state["gemini_reason"] = gate_reason
            diag_state["strategy"] = getattr(decision, "strategy_used", None)

        # HARD DUAL-CONFIDENCE GATE: AI trades require both engines to agree.
        # The rule-based Sideways Scalping strategy has its own independent
        # multi-condition confirmation and is therefore not subjected to an
        # unrelated GEMINI-confidence gate.
        local_ok = bool(score_result and score_result.tradeable and
                        float(score_result.confidence) >= float(LOCAL_SCORE_MIN_TO_TRADE))
        ai_ok = float(decision.confidence_score) >= float(GEMINI_MIN_CONFIDENCE_TO_TRADE)
        direction_ok = False
        if score_result:
            direction_ok = ((score_result.direction == "BULLISH" and decision.decision == "BUY" and decision.option_type == "CALL") or
                             (score_result.direction == "BEARISH" and decision.decision == "BUY" and decision.option_type == "PUT"))
        # BUY-only entry policy: bearish setups are bought as PUTs; SELL is never
        # allowed as an opening transaction. Exits may still use SELL to close a
        # previously bought option position.
        if decision.decision == "SELL":
            decision.reasons.append("BUY-ONLY ENTRY POLICY: short/sell entries are disabled; bearish setups must be BUY PUT.")
            decision.decision = "WAIT"
            diag_state["gemini_decision"] = "WAIT"
            diag_state["gemini_reason"] = "SELL entry blocked by BUY-only policy"
        if ai_source == "GEMINI" and decision.decision in ("BUY", "SELL") and not (local_ok and ai_ok and direction_ok):
            reasons=[]
            if not local_ok: reasons.append(f"local confidence {score_result.confidence if score_result else None} < {LOCAL_SCORE_MIN_TO_TRADE}")
            if not ai_ok: reasons.append(f"GEMINI confidence {decision.confidence_score} < {GEMINI_MIN_CONFIDENCE_TO_TRADE}")
            if not direction_ok: reasons.append(f"direction mismatch: local={score_result.direction if score_result else None}, GEMINI={decision.decision}/{decision.option_type}")
            decision.reasons.append("DUAL CONFIDENCE GATE FAILED: " + "; ".join(reasons))
            decision.decision = "WAIT"
            diag_state["gemini_decision"] = "WAIT"
            diag_state["gemini_reason"] = " | ".join(reasons)
            if not QUIET_MODE:
                print(f"   [{self.symbol}] GEMINI/local dual gate FAILED -> WAIT: {decision.reasons[-1]}")

        # ----------------------------------------------------------------
        # REPRICE TO LIVE LTP (bug fix — see FIXES_*.md)
        # ------------------------------------------------------------
        # GEMINI's entry_price/stop_loss/target_price are numbers the LLM
        # typed into its JSON response — not necessarily the real, live
        # last-traded-price. We already have the REAL LTP for GEMINI's
        # selected strike sitting in summary["option_chain"] (the same data
        # we handed to GEMINI), so replace entry_price with it here, BEFORE
        # anything logs or acts on this decision, and shift SL/target by the
        # same distance GEMINI intended (preserving its risk:reward shape
        # while anchoring the actual price to reality). Previously nothing
        # cross-checked GEMINI's numbers, so the logged entry/SL/target and
        # the paper-trade fill could silently drift from what the option was
        # really trading at.
        # ----------------------------------------------------------------
        if decision.decision in ("BUY", "SELL") and decision.selected_strike and decision.entry_price:
            live_option_data = self.find_strike_data(summary["option_chain"], decision.selected_strike, decision.option_type)
            live_ltp = live_option_data.get("ltp") if live_option_data else None
            if live_ltp and live_ltp > 0:
                sl_offset = (decision.stop_loss - decision.entry_price) if decision.stop_loss else None
                target_offset = (decision.target_price - decision.entry_price) if decision.target_price else None
                stale_entry = decision.entry_price
                decision.entry_price = round(live_ltp, 2)
                if sl_offset is not None:
                    decision.stop_loss = round(decision.entry_price + sl_offset, 2)
                if target_offset is not None:
                    decision.target_price = round(decision.entry_price + target_offset, 2)
                drift = round(abs(stale_entry - live_ltp), 2)
                if drift > 0.5:
                    decision.reasons.append(
                        f"Repriced to live LTP: GEMINI said ₹{stale_entry}, actual LTP ₹{live_ltp} "
                        f"(drift ₹{drift}) — entry/SL/target shifted to match the real market price."
                    )
                    if not QUIET_MODE:
                        print(f"   [{self.symbol}] Repriced to live LTP: GEMINI said ₹{stale_entry}, "
                              f"actual LTP ₹{live_ltp} (drift ₹{drift}).")
            else:
                # No live LTP for the strike GEMINI picked -- force WAIT rather
                # than trade on an unverifiable/imaginary price.
                decision.reasons.append(
                    f"GEMINI selected strike {decision.selected_strike}{(decision.option_type or '')[:1]} "
                    f"but no live LTP was found for it in the option chain -- cannot verify price, forcing WAIT."
                )
                decision.decision = "WAIT"
                diag_state["gemini_decision"] = "WAIT"

        # ----------------------------------------------------------------
        # LOCAL EXIT OVERRIDE — AI NEVER OWNS SL / TARGETS
        # ----------------------------------------------------------------
        # GEMINI is allowed to decide direction/strike/strategy/confidence,
        # but its stop_loss/target_price/target_price_1/2/3 fields are NOT
        # trusted for execution. Exit levels are calculated locally from the
        # actual selected-option LTP plus ATR/structure/option-chain data.
        # This prevents an AI response from widening risk, moving a stop, or
        # delaying an exit.
        #
        # When MULTI_TARGET_ENABLED:
        #   initial SL -> T1 locks SL at T1 -> T2 locks SL at T2 -> T3 exits.
        # When disabled:
        #   local SL + local T3 are used as the single hard SL/target.
        # ----------------------------------------------------------------
        if decision.decision in ("BUY", "SELL") and decision.entry_price:
            dynamic_option_data = self.find_strike_data(
                summary.get("option_chain"), decision.selected_strike, decision.option_type
            )
            if dynamic_option_data is not None:
                levels = calculate_dynamic_levels(
                    decision.entry_price, decision.decision,
                    indicators=summary.get("indicators"),
                    option_data={**dynamic_option_data, "option_type": decision.option_type},
                    option_chain=summary.get("option_chain"),
                    candles=self.candles,
                )

                # HARD OVERRIDE: replace every AI-generated exit number.
                decision.stop_loss = levels["stop_loss"]
                decision.target_price = levels["target_price_3"]

                if MULTI_TARGET_ENABLED:
                    decision.target_price_1 = levels["target_price_1"]
                    decision.target_price_2 = levels["target_price_2"]
                    decision.target_price_3 = levels["target_price_3"]
                else:
                    # Explicitly discard any AI-provided ladder values so the
                    # single-target mode cannot accidentally enter the
                    # multi-target manager.
                    decision.target_price_1 = None
                    decision.target_price_2 = None
                    decision.target_price_3 = None

                decision.risk_reward_ratio = round(
                    abs(decision.target_price - decision.entry_price) /
                    max(abs(decision.entry_price - decision.stop_loss), 0.01), 2
                )
                decision.reasons.append(
                    "LOCAL EXIT OVERRIDE: AI SL/targets ignored; execution uses "
                    "locally calculated market-aware levels."
                )
                if not QUIET_MODE:
                    ladder = (
                        f"SL={decision.stop_loss} T1={levels['target_price_1']} "
                        f"T2={levels['target_price_2']} T3={levels['target_price_3']}"
                        if MULTI_TARGET_ENABLED else
                        f"SL={decision.stop_loss} Target={decision.target_price}"
                    )
                    print(f"   [{self.symbol}] {ladder} | AI exit values overridden.")
            else:
                decision.decision = "WAIT"
                decision.reasons.append(
                    "Selected option data unavailable for local exit-level calculation."
                )

        # Only print the decision when it's an actionable BUY/SELL -- WAIT/EXIT chatter
        # is suppressed in QUIET_MODE (still fully logged via log_decision below).
        if decision.decision in ("BUY", "SELL") or not QUIET_MODE:
            print(f"   [{self.symbol}] DECISION: {decision.decision} | Confidence: {decision.confidence_score} | "
                  f"Regime: {decision.market_regime} | Strategy: {decision.strategy_used}")
            for r in decision.reasons:
                print(f"     - {r}")
            if score_result is not None:
                print(f"     - Local score confirms: {score_result.decision_label} ({score_result.confidence}, direction={score_result.direction})")

        diag_state["strategy"] = getattr(decision, "strategy_used", None)
        signal_id = log_decision(decision, summary, score_result=score_result, source=ai_source)

        # ------------------------------------------------------------
        # GUARANTEED RESOLUTION (bug fix -- see FIXES_2026-08-11-signal-lifecycle.md)
        # ------------------------------------------------------------
        # Root cause of the "4 signals / 0 bought" bug: everything below used
        # to run un-guarded. If ANYTHING between log_decision() and the
        # matching mark_signal_bought/skipped call raised -- a broker
        # timeout inside open_trade_position(), a KeyError from a malformed
        # option_chain, etc -- the outer try/except in process_candle_close()
        # would catch it, log it, and move on WITHOUT ever touching the
        # signal_journal row. That left the row stuck at Stage=SIGNAL
        # forever, which is exactly what "Signals=4, Bought=0, Skipped=0"
        # means: 4 rows that were created but never resolved.
        #
        # Fix: the ENTIRE resolution path (already-holding check, strike/
        # lot-size lookups, risk gate, open_trade_position) now runs inside
        # one try/finally. The finally calls trade_logger.mark_signal_failed,
        # which is a no-op if the row already reached a real terminal state
        # (BOUGHT/CLOSED/NOT_BOUGHT/SKIPPED -- i.e. resolution succeeded or
        # was cleanly rejected) and only actually marks FAILED if the row is
        # STILL sitting at Stage=SIGNAL when this block exits -- for any
        # reason, including a re-raised exception. Every BUY/SELL signal is
        # now GUARANTEED to reach exactly one terminal outcome: BOUGHT,
        # NOT_BOUGHT, SKIPPED, or FAILED. None can remain at SIGNAL.
        # ------------------------------------------------------------
        try:
            if position_open:
                with self._exit_lock:
                    check_and_manage_open_position(self.symbol, summary, decision, candles=self.candles)
                diag_state["final_decision"] = decision.decision if decision.decision in ("BUY", "SELL") else "WAIT"
                # Signal Journal: a BUY/SELL fired while a position was already open on
                # this instrument -- it never even reaches the risk gate, so log it as
                # SKIPPED ("Already have open position") rather than leaving the row
                # stuck at Stage=SIGNAL forever.
                if decision.decision in ("BUY", "SELL") and signal_id:
                    notify_order_skipped(self.symbol, decision, "Already have open position", signal_id=signal_id,
                                         already_holding=True)
                if not QUIET_MODE:
                    print()
                return

            # --- Final risk-management gate + structured diagnostic ---
            # Build the full diagnostic for the BUY/SELL candidate so the user
            # can see ALL gates including the final risk check at once.
            risk_result = None
            if decision.decision in ("BUY", "SELL") and decision.selected_strike and decision.entry_price and decision.stop_loss:
                option_data = self.find_strike_data(summary["option_chain"], decision.selected_strike, decision.option_type)
                if option_data is None:
                    if not QUIET_MODE:
                        print(f"   [{self.symbol}] Risk check SKIPPED: selected strike not found in option_chain data.\n")
                    diagnostic = [
                        build_local_score_gate(score_result),
                        build_gemini_gate(True, gate_reason),
                        build_option_chain_gate(option_chain),
                        {"name": "Final", "status": "FAIL",
                         "detail": "selected strike not found in option_chain"},
                    ]
                    print(format_diagnostic(self.symbol, diagnostic))
                    diag_state["final_decision"] = "WAIT"
                    diag_state["risk_result"] = {"approved": False,
                                                  "reason": "selected strike not found in option_chain"}
                    notify_order_skipped(self.symbol, decision, "Option data unavailable -- selected strike not found in option_chain",
                                         signal_id=signal_id)
                    return

                lot_size = get_lot_size(self.instrument_key)
                if lot_size is None:
                    logger.error("[%s] Could not resolve lot size -- skipping trade.", self.symbol)
                    if not QUIET_MODE:
                        print(f"   [{self.symbol}] Lot size lookup failed -- skipping trade.\n")
                    diagnostic = [
                        build_local_score_gate(score_result),
                        build_gemini_gate(True, gate_reason),
                        build_option_chain_gate(option_chain),
                        {"name": "Final", "status": "FAIL", "detail": "lot size lookup failed"},
                    ]
                    print(format_diagnostic(self.symbol, diagnostic))
                    diag_state["final_decision"] = "WAIT"
                    diag_state["risk_result"] = {"approved": False, "reason": "lot size lookup failed"}
                    notify_order_skipped(self.symbol, decision, "Option data unavailable -- lot size lookup failed",
                                         signal_id=signal_id)
                    return

                trade_quality = None
                if QUALITY_ENGINE_ENABLED:
                    trade_quality = evaluate_trade_quality(
                        summary, self.candles, score_result, decision,
                        {**option_data, "option_type": decision.option_type},
                    )
                    decision.reasons.append(
                        f"OVERALL CONFIDENCE: {trade_quality.get('overall_confidence', trade_quality.get('score'))} / 100 "
                        f"(required >= {QUALITY_MIN_SCORE}); setup={trade_quality.get('setup')} "
                        f"5m={trade_quality.get('mtf_5m')} 15m={trade_quality.get('mtf_15m')} "
                        f"deployment={trade_quality.get('capital_multiplier')}"
                    )
                    if not trade_quality.get("approved"):
                        risk_result = {
                            "approved": False,
                            "reason": "Quality gate rejected: " + "; ".join(trade_quality.get("reasons", [])[-2:]),
                            "sizing": None,
                            "trade_quality": trade_quality,
                        }
                    else:
                        risk_result = evaluate_trade_proposal(
                            option_data, decision.entry_price, decision.stop_loss,
                            decision.target_price, decision.confidence_score, lot_size,
                            decision.decision, trade_quality=trade_quality, symbol=self.symbol
                        )
                else:
                    risk_result = evaluate_trade_proposal(
                        option_data, decision.entry_price, decision.stop_loss,
                        decision.target_price, decision.confidence_score, lot_size, decision.decision, symbol=self.symbol
                    )
                if risk_result["approved"]:
                    effective_sl = risk_result.get("effective_stop_loss")
                    if effective_sl is not None and abs(float(effective_sl) - float(decision.stop_loss)) > 1e-9:
                        decision.stop_loss = round(float(effective_sl), 2)
                        decision.risk_reward_ratio = round(
                            abs(float(decision.target_price) - float(decision.entry_price)) /
                            max(abs(float(decision.entry_price) - float(decision.stop_loss)), 0.01), 2
                        )
                        decision.reasons.append(
                            f"FIRST-TRADE SL CAPPED: technical SL adjusted to ₹{decision.stop_loss:.2f} "
                            f"to keep one-lot maximum loss within ₹600 hard budget."
                        )
                    # FINAL CAPITAL-BASED TARGET OVERRIDE: after exact whole-lot sizing is
                    # known, convert the latest balance into the user's two-target plan.
                    # T2 = 4% of latest balance, T1 = 70% of T2, and 80% of the
                    # entry-to-T2 move is the point where T1 becomes the protected SL.
                    _sizing = risk_result.get("sizing") or {}
                    _qty = int((_sizing.get("lots") or 0) * lot_size)
                    _capital_ladder = calculate_capital_target_ladder(
                        decision.entry_price, get_current_capital(), _qty, decision.decision
                    ) if _qty > 0 else None
                    if _capital_ladder:
                        decision.target_price_1 = _capital_ladder["target_price_1"]
                        decision.target_price_2 = _capital_ladder["target_price_2"]
                        decision.target_price_3 = None
                        decision.target_price = _capital_ladder["target_price_2"]
                        decision.reasons.append(
                            f"CAPITAL TARGET PLAN: T1 ₹{_capital_ladder['t1_profit_rupees']:.2f} (70% of T2), "
                            f"T2 ₹{_capital_ladder['t2_profit_rupees']:.2f} (4% of balance); "
                            f"at 80% T2 progress, SL locks to T1. Final exit=T2."
                        )

                    # Daily target planner is informational + sizing-aware.
                    # The daily NET objective is two sequential 3% compounds
                    # (3% of opening capital, then 3% of the updated capital).
                    # Brokerage/fees are added to the gross requirement.
                    # It never weakens confidence/quality/risk gates.
                    _daily_plan = (risk_result.get("sizing") or {}).get("daily_target_plan") or {}
                    if _daily_plan:
                        logger.info(
                            "[%s] DAILY TARGET PLAN: net target=₹%.2f | gross target=₹%.2f | "
                            "remaining net=₹%.2f | this trade est gross=₹%.2f charges=₹%.2f net=₹%.2f | "
                            "estimated qualified trades needed=%s",
                            self.symbol,
                            _daily_plan.get("base_net_target", 0),
                            _daily_plan.get("gross_daily_target", 0),
                            _daily_plan.get("remaining_net_target", 0),
                            _daily_plan.get("estimated_gross_profit", 0),
                            _daily_plan.get("estimated_charges", 0),
                            _daily_plan.get("estimated_net_profit", 0),
                            _daily_plan.get("estimated_trades_needed"),
                        )
                    # Profit-recovery plan: after the first winning trade, the
                    # previous NET profit becomes the next trade's total rupee
                    # stop budget. The risk engine has already sized the lots
                    # and calculated the exact tick-valid premium SL. Apply it
                    # before any live/paper order is placed.
                    recovery_sl = (risk_result.get("sizing") or {}).get("recovery_stop_loss")
                    if recovery_sl is not None:
                        decision.stop_loss = recovery_sl
                        decision.reasons.append(
                            f"PROFIT RECOVERY SL: previous winning profit ₹{(risk_result.get('sizing') or {}).get('recovery_profit', 0):,.2f} "
                            f"protected as the next-trade rupee loss budget; calculated SL ₹{recovery_sl:.2f}."
                        )
                    # FINAL OPENING-WINDOW SAFETY CHECK immediately before any order/open
                    # position call. This protects against a timing boundary/race even if
                    # analysis started before 09:30 and reached execution during the window.
                    if _opening_entry_protection_active():
                        risk_result = {
                            "approved": False,
                            "reason": "Opening 15-minute protection active (09:15-09:30 IST); new entries/orders disabled.",
                            "sizing": None,
                            "trade_quality": trade_quality,
                        }
                        if not QUIET_MODE:
                            print(f"   [{self.symbol}] FINAL OPENING PROTECTION -> order blocked until 09:30 IST.")
                        notify_order_skipped(self.symbol, decision, risk_result["reason"], signal_id=signal_id)
                        return

                    # This is the actual BUY/SELL order path -- always prints, even in QUIET_MODE.
                    # Use the resolved expiry that the option-chain data was actually
                    # fetched against (carried in summary["option_chain"]["expiry"]) so
                    # the open position's expiry always matches the option data the
                    # decision was based on.
                    resolved_expiry = (summary.get("option_chain") or {}).get("expiry") or self.expiry
                    opened_position = open_trade_position(
                        self.symbol, decision, risk_result["sizing"], expiry=resolved_expiry,
                        underlying_instrument_key=self.instrument_key, signal_id=signal_id,
                        learning_case_id=learning_case_id
                    )
                    # Subscribe the exact option immediately after the position
                    # is opened. The 1-second watchdog remains as a safety net.
                    if opened_position:
                        try:
                            option_key = self._resolve_open_position_contract(opened_position)
                            _subscribe_option_key(option_key, self)
                        except Exception as sub_exc:
                            logger.warning("[%s] Immediate option WebSocket subscription failed: %s",
                                           self.symbol, sub_exc)
                else:
                    if not QUIET_MODE:
                        print(f"\n   [{self.symbol}] RISK CHECK: approved=False | reason={risk_result['reason']}")
                    notify_order_skipped(self.symbol, decision, risk_result["reason"], signal_id=signal_id)
        finally:
            # Safety net -- see comment block above. No-op if signal_id is None
            # (WAIT decisions never get a journal row) or already resolved.
            trade_logger.mark_signal_failed(
                signal_id,
                f"Unhandled error in signal resolution for {self.symbol} (see application logs for traceback)",
            )

        # Update diag_state for the final diagnostic.
        diag_state["risk_result"] = risk_result
        if decision.decision == "WAIT":
            diag_state["final_decision"] = "WAIT"
        elif risk_result and risk_result.get("approved"):
            diag_state["final_decision"] = decision.decision
        elif risk_result and not risk_result.get("approved"):
            diag_state["final_decision"] = "WAIT"
        else:
            # decision was BUY/SELL but no risk_result (e.g. missing strike/SL/entry)
            diag_state["final_decision"] = "WAIT"

        # Print the final structured diagnostic -- shows ALL gates including
        # the final risk-management result. This is what the user asked for:
        # "produce the same diagnostic for BUY/SELL candidates."
        if ai_source == "GEMINI":
            _gemini_diag = build_gemini_gate(
                True, gate_reason if decision.decision in ("BUY", "SELL") else f"GEMINI returned {decision.decision}"
            )
        else:
            _gemini_diag = {"name": "GEMINI", "status": "N/A",
                            "detail": "Sideways Scalping rule-set selected this trade; GEMINI not required."}
        diagnostic = [
            build_local_score_gate(score_result),
            _gemini_diag,
            build_option_chain_gate(option_chain),
            build_risk_gate(risk_result if decision.decision in ("BUY", "SELL") else None),
        ]
        # Override Final status to match the actual decision
        if decision.decision == "WAIT":
            diagnostic[-1] = {"name": "Final", "status": "WAIT",
                              "detail": f"{ai_source} returned WAIT"}
        elif risk_result and risk_result.get("approved"):
            diagnostic[-1] = {"name": "Final", "status": "PASS",
                              "detail": f"trade executed, lots={risk_result['sizing']['lots']}"}
        elif risk_result and not risk_result.get("approved"):
            diagnostic[-1] = {"name": "Final", "status": "FAIL",
                              "detail": f"rejected: {risk_result['reason']}"}
        print(format_diagnostic(self.symbol, diagnostic))
        if not QUIET_MODE:
            print()

    def _get_json(self, url):
        access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
        headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
        response = requests.get(url, headers=headers, timeout=15)
        response.raise_for_status()
        return response.json()

    def _fetch_backfill_candles(self):
        """Return enough completed history for indicators before live trading.

        The old startup backfill used only Upstox's *intraday* endpoint. That
        endpoint intentionally returns today's session, so at 09:30/09:35 the
        bot had only 4-5 candles. As a result EMA20/EMA50, RSI14 and ADX14 were
        None and the strategy was effectively blind during the most important
        early-session period.

        We now combine:
          1) yesterday + prior completed days from V3 historical-candle, and
          2) today's intraday candles.

        Historical requests are kept below Upstox's ~29-calendar-day request
        limit. WARMUP_HISTORY_DAYS defaults to 15, which is ample for EMA50
        and ADX14 on a 5-minute series.
        """
        today = datetime.now(IST).date()
        from_date = today - timedelta(days=WARMUP_HISTORY_DAYS)
        to_date = today - timedelta(days=1)

        rows = []
        if from_date <= to_date:
            historical_url = (
                f"https://api.upstox.com/v3/historical-candle/{self.instrument_key}/"
                f"minutes/{CANDLE_MINUTES}/{to_date.isoformat()}/{from_date.isoformat()}"
            )
            data = self._get_json(historical_url)
            rows.extend((data.get("data", {}) or {}).get("candles", []) or [])

        # Add today's completed/in-progress session from the intraday endpoint.
        intraday_url = (
            f"https://api.upstox.com/v3/historical-candle/intraday/"
            f"{self.instrument_key}/minutes/{CANDLE_MINUTES}"
        )
        try:
            data = self._get_json(intraday_url)
            rows.extend((data.get("data", {}) or {}).get("candles", []) or [])
        except requests.HTTPError as exc:
            # Before market open, or during a temporary broker issue, historical
            # warmup is still useful. Do not discard yesterday's data.
            logger.warning("[%s] Today's intraday backfill unavailable: %s", self.symbol, exc)

        return rows

    def backfill(self):
        try:
            raw = self._fetch_backfill_candles()
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 401:
                logger.warning("[%s] Backfill got 401 -- refreshing token and retrying once.", self.symbol)
                ensure_token(force=True)
                raw = self._fetch_backfill_candles()
            else:
                raise

        existing_starts = {c["start"] for c in self.candles}
        for row in raw:
            if len(row) < 5:
                continue
            ts_str, o, h, l, c = row[0], row[1], row[2], row[3], row[4]
            start_dt = datetime.fromisoformat(ts_str)
            if start_dt in existing_starts:
                continue
            candle = {"start": start_dt, "open": o, "high": h, "low": l, "close": c}
            if len(row) > 5 and row[5] is not None:
                candle["volume"] = row[5]
            self.candles.append(candle)
            existing_starts.add(start_dt)
        self.candles.sort(key=lambda c: c["start"])

        if not self.candles:
            raise RuntimeError(f"[{self.symbol}] Upstox returned no candles during startup backfill.")

        # Keep a bounded warm history so indicator calculations stay fast while
        # retaining enough context for EMA50/ADX and regime detection.
        max_warmup_candles = max(500, WARMUP_HISTORY_DAYS * 80)
        if len(self.candles) > max_warmup_candles:
            self.candles = self.candles[-max_warmup_candles:]

        print(
            f"[{self.symbol}] Backfilled/merged to {len(self.candles)} candles "
            f"({WARMUP_HISTORY_DAYS} calendar days warmup). "
            f"Indicators ready: EMA20={'yes' if ema(self.candles, 20) is not None else 'no'}, "
            f"EMA50={'yes' if ema(self.candles, 50) is not None else 'no'}, "
            f"RSI14={'yes' if rsi(self.candles, 14) is not None else 'no'}, "
            f"ADX14={'yes' if adx(self.candles, 14) is not None else 'no'}\n"
        )
        self._persist_candles()
        summary = self.build_market_summary()
        self.process_candle_close(summary)

    def get_candle_start(self, ts_ms):
        dt = datetime.fromtimestamp(int(ts_ms) / 1000, tz=IST)
        minute_bucket = (dt.minute // CANDLE_MINUTES) * CANDLE_MINUTES
        return dt.replace(minute=minute_bucket, second=0, microsecond=0)

    def on_tick(self, ltp, ltt):
        candle_start = self.get_candle_start(ltt)

        # Never discard the first live tick merely because the persisted last
        # completed candle has the same bucket. On restart during an active
        # candle, seed that in-progress candle immediately from the first live
        # tick; subsequent WebSocket ticks then update it continuously.
        if self.current_candle is None:
            if self.candles and candle_start < self.candles[-1]["start"]:
                return
            self.current_candle = {
                "start": candle_start,
                "open": float(ltp),
                "high": float(ltp),
                "low": float(ltp),
                "close": float(ltp),
            }
            return

        if candle_start != self.current_candle["start"]:
            # If the persisted state already contained the current bucket,
            # replace that stale copy instead of creating a duplicate candle.
            if self.candles and self.current_candle["start"] == self.candles[-1]["start"]:
                self.candles[-1] = self.current_candle
            else:
                self.candles.append(self.current_candle)
            self._persist_candles()
            print(f"[{self.symbol} CANDLE CLOSED] {self.current_candle['start'].strftime('%H:%M')} IST | "
                  f"O={self.current_candle['open']} H={self.current_candle['high']} "
                  f"L={self.current_candle['low']} C={self.current_candle['close']} | Total: {len(self.candles)}")

            summary = self.build_market_summary()
            self.process_candle_close(summary)

            self.current_candle = {"start": candle_start, "open": ltp, "high": ltp, "low": ltp, "close": ltp}
        else:
            self.current_candle["high"] = max(self.current_candle["high"], ltp)
            self.current_candle["low"] = min(self.current_candle["low"], ltp)
            self.current_candle["close"] = ltp


# ---------------- Build one pipeline per instrument ----------------
pipelines = {
    symbol: InstrumentPipeline(symbol, cfg["instrument_key"], cfg["expiry"], cfg["strike_range"])
    for symbol, cfg in INSTRUMENTS.items()
}
pipelines_by_key = {p.instrument_key: p for p in pipelines.values()}

# Low-latency option feed state. The bot subscribes only to the exact option
# contract of an open position, in LTPC mode. This avoids a REST quote request
# every few seconds and lets exits react directly to the broker WebSocket tick.
option_key_to_pipeline = {}
option_ltp_cache = {}
_option_subscription_lock = threading.Lock()
subscribed_option_keys = set()
streamer = None
_ws_state_lock = threading.Lock()
_ws_last_tick_at = {key: 0.0 for key in pipelines_by_key}
_ws_reconnect_requested = threading.Event()


def _subscribe_open_position_options():
    """Subscribe every currently-open exact option after the socket connects."""
    global streamer
    if streamer is None:
        return
    for pipeline in pipelines.values():
        key = pipeline.subscribe_open_position(streamer)
        if key:
            with _option_subscription_lock:
                option_key_to_pipeline[key] = pipeline
                subscribed_option_keys.add(key)


def _subscribe_option_key(key, pipeline):
    if not key or pipeline is None:
        return
    global streamer
    if streamer is None:
        return
    with _option_subscription_lock:
        if key in subscribed_option_keys:
            option_key_to_pipeline[key] = pipeline
            return
        try:
            streamer.subscribe([key], "ltpc")
            subscribed_option_keys.add(key)
            option_key_to_pipeline[key] = pipeline
            logger.info("Subscribed exact open-position option %s in LTPC mode.", key)
        except Exception as exc:
            logger.warning("Could not subscribe option %s: %s", key, exc)


def on_open():
    _ws_reconnect_requested.clear()
    now = time.monotonic()
    for key in pipelines_by_key:
        _ws_last_tick_at[key] = now
    keys = list(pipelines_by_key.keys())
    print(f"Connected. Subscribing to: {', '.join(keys)}")
    streamer.subscribe(keys, "full")
    _subscribe_open_position_options()


def _extract_ltpc(feed):
    """Support both current V3 SDK nesting and older compatible nesting."""
    if not isinstance(feed, dict):
        return None
    candidates = [
        feed.get("ltpc"),
        (feed.get("fullFeed") or {}).get("marketFF", {}).get("ltpc"),
        (feed.get("fullFeed") or {}).get("indexFF", {}).get("ltpc"),
        (feed.get("ff") or {}).get("marketFF", {}).get("ltpc"),
    ]
    for item in candidates:
        if isinstance(item, dict) and item.get("ltp") is not None:
            return item
    return None


def on_message(message):
    if message.get("type") != "live_feed":
        return

    feeds = message.get("feeds", {}) or {}
    for instrument_key, feed in feeds.items():
        ltpc = _extract_ltpc(feed)
        if ltpc is None:
            continue

        ltp, ltt = ltpc.get("ltp"), ltpc.get("ltt")
        if ltp is None:
            continue

        if instrument_key in pipelines_by_key:
            _ws_last_tick_at[instrument_key] = time.monotonic()

        # Index feed -> candle builder.
        pipeline = pipelines_by_key.get(instrument_key)
        if pipeline is not None:
            pipeline.on_tick(ltp, ltt)
            continue

        # Exact option feed -> immediate exit engine.
        option_pipeline = option_key_to_pipeline.get(instrument_key)
        if option_pipeline is not None:
            option_ltp_cache[instrument_key] = (float(ltp), ltt)
            option_pipeline.on_option_tick(instrument_key, float(ltp), ltt)


def _total_live_pnl():
    """Realized-so-far + unrealized on every currently open position --
    the same figure the dashboard's 'Total Live P&L' card shows. Uses each
    pipeline's last known live option LTP (the same tick stream that drives
    exit management), so this costs no extra network call."""
    total = risk_state.realized_pnl_today
    for symbol, pipeline in pipelines.items():
        position = get_open_position(symbol)
        if position is None:
            continue
        ltp = pipeline._last_option_ltp
        if ltp is None:
            continue
        entry = float(position.get("entry_price") or 0)
        lots = int(position.get("lots") or 0)
        lot_size = int(position.get("lot_size") or 0)
        qty = lots * lot_size
        if entry <= 0 or qty <= 0:
            continue
        if position.get("direction") == "BUY":
            unrealized_gross = (ltp - entry) * qty
        else:
            unrealized_gross = (entry - ltp) * qty

        # The daily target is a NET target. Estimate the round-trip charges
        # for the still-open position so the fast live target check does not
        # stop early on gross P&L before brokerage/fees are accounted for.
        try:
            from charges import compute_option_trade_charges
            open_charges = compute_option_trade_charges(
                symbol, entry, float(ltp), qty
            ).total_charges
        except Exception:
            open_charges = 0.0
        total += unrealized_gross - float(open_charges)
    return round(total, 2)


def _force_close_all_open_positions(reason: str):
    """Square off EVERY open position (all instruments) at its last known
    live price. Called right before an auto-shutdown so nothing is left
    dangling open when the bot process ends. Takes each pipeline's
    _exit_lock (same lock the WebSocket tick handler and the fast-exit
    watchdog use) so this can't race a tick-driven SL/target exit closing
    the same position at the same moment."""
    for symbol in list(pipelines.keys()):
        pipeline = pipelines.get(symbol)
        if pipeline is None:
            continue
        with pipeline._exit_lock:
            position = get_open_position(symbol)
            if position is None:
                continue
            exit_price = pipeline._last_option_ltp or float(position.get("entry_price") or 0)
            try:
                close_trade_position(symbol, position, exit_price, reason)
            except Exception:
                logger.exception("[%s] Force-close on daily target/max-loss failed.", symbol)


def check_total_pnl_and_maybe_shutdown():
    """Call regularly (fast exit monitor loop, ~every second, AND at the top
    of every option tick -- see on_option_tick) -- checks TOTAL live P&L
    (realized + unrealized on every open position) against Today's Targeted
    Amount / Today's Max Loss Amount (Settings -> Global Risk Management).

    This is priority 1 -- the highest -- in the exit-management order: it is
    checked and acted on BEFORE any trade's own T1/T2/T3 ladder or base SL
    (see paper_trading._manage_universal_target_lock for priorities 2/3), and
    overrides them outright when it fires.

    This is deliberately separate from the realized-only check inside
    paper_trading.close_trade_position: that one only fires once a trade
    actually closes, so an OPEN position sitting comfortably past the
    target (or past the max loss) on unrealized P&L alone would never
    trigger it -- exactly the case that needs covering here, since it's
    what "Total Live P&L" on the dashboard actually reflects.

    On a hit: force-closes every open position at its last live price,
    then stops the bot process. shutdown_triggered is set BEFORE the
    force-close loop runs, so each individual close's own post-close check
    (in paper_trading.close_trade_position) sees the latch already set and
    does not re-trigger or call self_terminate a second time.

    Returns True if a hit was actioned this call (in which case the process
    is already shutting down via self_terminate -- os._exit -- so nothing
    else should run after this returns True), False otherwise.
    """
    hit, reason = check_daily_target_or_loss_hit(current_pnl=_total_live_pnl())
    if not hit:
        return False
    logger.warning("Total live P&L hit daily target/max-loss -- squaring off all positions and stopping bot: %s", reason)
    _force_close_all_open_positions(reason)
    notify_trading_halt(reason)
    bot_process_manager.self_terminate(reason)
    return True  # unreachable in production (self_terminate os._exit()s), kept for tests that stub it out


def run_fast_exit_monitor(poll_seconds: int = FAST_EXIT_POLL_SECONDS):
    """
    Background watchdog: keeps exact option subscriptions alive and
    re-checks the most recently received WebSocket LTP. It deliberately does
    not call the slow REST quote endpoint; the primary exit path is the
    event-driven option WebSocket tick handler.
    """
    logger.info("Fast exit monitor started (poll every %ss).", poll_seconds)
    while True:
        time.sleep(poll_seconds)
        for symbol, pipeline in pipelines.items():
            try:
                pipeline.fast_exit_check()
            except Exception as e:
                logger.error("[%s] fast_exit_check raised: %s", symbol, e)
        try:
            check_total_pnl_and_maybe_shutdown()
        except Exception:
            logger.exception("check_total_pnl_and_maybe_shutdown raised.")


def on_error(*args):
    # Upstox can return 403 when another process is already using the same
    # access token for the market-data feed. Never turn that into a reconnect
    # storm. The process manager + OS singleton below prevent duplicate bot
    # processes; this guard makes a remaining 403 a single, actionable error.
    text = " ".join(str(x) for x in args)
    if "403" in text or "Forbidden" in text or "WebSocketBadStatusException" in text:
        logger.error(
            "Upstox WebSocket handshake was rejected (403). "
            "No automatic reconnect will be attempted: %s", text
        )
        print("Upstox WebSocket rejected the connection (HTTP 403). No reconnect loop will be started.")
        return
    logger.error("WebSocket error: %s", args)
    print("Error:", args)


def on_close(*args):
    # Keep the socket lifecycle simple: one MarketDataStreamerV3 instance is
    # created and connected by the main process. Do not force-disconnect/reconnect
    # from a second watchdog thread; that pattern was the source of duplicate
    # socket churn and Windows 10053/403-style connection noise.
    logger.info("WebSocket closed: %s", args)
    print("Connection closed:", args)


# ---------------------------------------------------------------------------
# Process-level singleton
# ---------------------------------------------------------------------------
# A PID file is useful for the dashboard, but it cannot protect against an
# orphaned/old bot whose PID file was deleted. Upstox can reject a second
# market-data connection with HTTP 403, so also take an OS-level named mutex
# before creating the streamer. This is especially important on Windows,
# where opening a second dashboard tab/process can otherwise start another bot.
_singleton_mutex_handle = None

def _acquire_bot_singleton():
    global _singleton_mutex_handle
    if os.name != "nt":
        return True
    import ctypes
    kernel32 = ctypes.windll.kernel32
    ERROR_ALREADY_EXISTS = 183
    for name in ("Global\\TradeMaster_UpstoxBot_Singleton", "TradeMaster_UpstoxBot_Singleton"):
        handle = kernel32.CreateMutexW(None, True, name)
        if handle:
            if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return False
            _singleton_mutex_handle = handle
            return True
    return True


if __name__ == "__main__":
    if not _acquire_bot_singleton():
        logger.error("Another Trade Master bot process is already running; refusing to open a second Upstox WebSocket.")
        print("Trade Master is already running. No second WebSocket connection will be opened.")
        sys.exit(2)
    print(f"===== TRADING MODE: {TRADING_MODE} =====")
    if TRADING_MODE == "LIVE":
        print("⚠️  LIVE mode -- this places REAL orders with REAL money. Ctrl+C now if unintended.\n")

    start_daily_token_refresh_scheduler()

    # Fail fast, loudly, and BEFORE the market open if the token is already
    # dead -- this is what used to let the whole day run producing nothing
    # (see token_manager.py for why Upstox tokens expire daily and what
    # your options are for handling it).
    try:
        ensure_token()
        print("Upstox access token OK.")
    except TokenExpiredError as exc:
        print(f"\n{'=' * 70}\nSTOPPED BEFORE STARTUP -- Upstox token problem:\n{exc}\n{'=' * 70}\n")
        sys.exit(1)

    reconcile_open_positions(list(INSTRUMENTS.keys()))

    for pipeline in pipelines.values():
        pipeline.backfill()

    if FAST_EXIT_MONITOR_ENABLED:
        threading.Thread(target=run_fast_exit_monitor, daemon=True, name="fast-exit-monitor").start()
        print(f"Fast exit monitor running every {FAST_EXIT_POLL_SECONDS}s "
              f"(SL/target/trailing checks between candle closes).")
    else:
        print("Fast exit monitor DISABLED (FAST_EXIT_MONITOR_ENABLED=False in config.py) -- "
              "exit checks only run once per candle close, see FIXES notes.")

    # Stable single WebSocket connection, matching the supplied reference build.
    # Creating/disconnecting a second streamer from a watchdog can cause duplicate
    # subscriptions and connection churn on Windows. Keep all market-data callbacks
    # on this one streamer.
    access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
    configuration = upstox_client.Configuration()
    configuration.access_token = access_token

    streamer = upstox_client.MarketDataStreamerV3(
        upstox_client.ApiClient(configuration)
    )
    streamer.on("open", on_open)
    streamer.on("message", on_message)
    streamer.on("error", on_error)
    streamer.on("close", on_close)
    current_streamer = streamer

    print("Connecting to Upstox live market WebSocket...")
    streamer.connect()
