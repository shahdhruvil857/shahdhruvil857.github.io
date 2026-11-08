"""
Real-price-path historical backtest -- v2.

Replays the existing local scoring engine (scoring_engine.compute_score)
candle-by-candle with NO lookahead on the ENTRY decision (only candles up
to and including the candle being evaluated are ever shown to the scorer),
then simulates each BUY/SELL signal against the REAL price path that
actually followed it, using REAL option premiums wherever Upstox has them,
priced in REAL rupees with REAL brokerage/STT/exchange/SEBI/stamp-duty/GST.

WHAT'S NEW IN v2:
  1. Real premiums across MANY past weekly expiries, not just the one
     currently configured in config.py -- via Upstox's Expired Instruments
     API (upstox_expired_data.py). Falls back to the old current-expiry-only
     lookup, then to an index-points estimate, in that order -- every trade
     row's `data_source` column says exactly which tier was used.
  2. Real rupee P&L: entry premium -> exit premium (not "delta x index
     points"), times the REAL lot size for that expiry, minus REAL charges
     (charges.py) -- brokerage, STT, exchange transaction charges, SEBI
     turnover fee, stamp duty, GST. Slippage applied to both fills.
  3. decision_label BUY/SELL naming bug fixed upstream (scoring_engine.py) --
     TRADEABLE_LABELS below now includes the SELL-side labels too, so
     BEARISH/PUT signals are no longer silently under-counted or mislabeled.
  4. Default backtest window is 30 trading days (was 5), auto-expanded to
     however many weekly expiries that spans -- not capped by a single
     hardcoded expiry.
  5. SL/target execution is checked against 1-minute real option candles
     within the holding window wherever available (falls back to 5-minute,
     then daily, per contract, per Upstox's own data retention) instead of
     only ever checking at the 5-minute signal-candle boundary.
  6. Profit Factor, Expectancy, Max Drawdown, Average realized R:R, and a
     BUY-vs-SELL / real-vs-estimated breakdown are in every summary.
  7. 30 calendar days of warm-up candles are always fetched and fed to the
     scorer BEFORE the test window starts (so EMA200 etc. have real history
     on day 1 of the reported window instead of starting cold) -- warm-up
     candles are never counted as signals.
  8. Risk-based position sizing (config.MAX_RISK_PER_TRADE_PCT of a
     simulated, compounding starting capital) instead of a fixed 1 lot,
     with its own capital ledger completely separate from your live
     capital.csv.
  9. Optional in-sample / out-of-sample split (--oos-split) so you can see
     whether the signal logic's edge (or lack of it) holds up on a portion
     of the data it wasn't "eyeballed" against.
 10. Forced/quota-driven scalp trades are NOT part of this replay -- only
     scoring_engine.compute_score()'s own disciplined signal is used, same
     as before. There is nothing to "disable" -- SCALP_MODE_ENABLED /
     risk_management.effective_min_confidence() quota-relaxation is never
     imported or called here.

HONEST LIMITATIONS -- read before trusting the numbers:
  - The Expired Instruments API is gated behind an Upstox Plus subscription.
    Without it, every symbol falls back to current-expiry-only real data
    (same as v1) plus the index-points estimate beyond that -- the report
    tells you which tier every trade actually used, and prints a one-line
    warning at the top if Plus isn't available at all.
  - Real expired-option data only goes back to ~Oct 2024, and 1-minute
    granularity is not guaranteed for the full lookback (Upstox may only
    retain coarser candles the further back you go) -- this module falls
    back 1min -> 5min -> day automatically per contract when that happens,
    and the interval actually used is recorded in `execution_interval`.
  - Only the LOCAL multi-factor scoring engine is replayed, not the GEMINI
    decision layer -- GEMINI can't be asked about historical data after
    the fact, so its judgement isn't part of this.
  - The strike is chosen by comparing ATM and the 2 nearest strikes each
    side (5 candidates) and picking whichever has the most traded VOLUME
    on its entry candle, as a liquidity proxy -- this is still an ESTIMATE,
    not a full replay of the live bot's real-time OI/spread/premium-based
    selection (Upstox's Expired Instruments API returns OHLCV candles, not
    historical OI, so a true OI-ranked replay isn't possible after the
    fact). Every trade row's `strike_selection` column says whether a real
    volume signal was found or it fell back to plain nearest-ATM.
  - No bid/ask depth exists in historical OHLC candles, so the configured
    SLIPPAGE_PCT is used as a stand-in for both slippage AND bid/ask spread
    cost -- it is a simplification, not a real order-book replay.
  - Only one simulated position per instrument at a time (matches how the
    live bot trades) -- a fresh signal while a trade is open is skipped.
  - This is a real-data replay of the SIGNAL LOGIC's timing/direction/money
    quality. It is not proof the strategy will perform the same in live
    market conditions (execution latency, real liquidity, real slippage
    under stress, and regime change are all real risks this can't capture)
    -- always confirm anything material in PAPER mode before going LIVE.

Usage:
    python historical_backtest.py                                  # all instruments, last 30 trading days
    python historical_backtest.py --symbol NIFTY --days 60
    python historical_backtest.py --symbol NIFTY --days 90 --oos-split 0.7
    python historical_backtest.py --symbol BANKNIFTY --starting-capital 50000 --risk-pct 2
"""

import argparse
import csv
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, date

import requests
import upstox_client
from upstox_client.rest import ApiException

import indicators as ind
from scoring_engine import compute_score
from charges import compute_option_trade_charges, EXCHANGE_BY_SYMBOL
from upstox_expired_data import ExpiredOptionDataSource, PlusPlanRequired, ExpiredDataError
import lot_size_fetcher
from config import (
    INSTRUMENTS, CANDLE_MINUTES, MIN_REWARD_RISK_RATIO, MAX_HOLDING_MINUTES,
    REPORTS_FOLDER, SL_PCT, TARGET_PCT, DEFAULT_STARTING_CAPITAL,
    MAX_RISK_PER_TRADE_PCT, ENFORCE_RISK_PCT_CAP, SLIPPAGE_PCT,
    ESTIMATED_ATM_PREMIUM_PCT_OF_SPOT,
    MAX_LOSS_PER_TRADE_RUPEES, MAX_DAILY_LOSS_PCT, MAX_CONSECUTIVE_LOSSES,
    IST,
)

# Fallback underlying-points-to-option-premium-points scaling for an
# ATM/near-ATM option (delta ~0.5), used ONLY when NO real premium data is
# available for a signal at all (data_source == "INDEX_ESTIMATE").
OPTION_DELTA_APPROX = 0.5

# Last-resort lot sizes, used ONLY if both the expired-contract lookup AND
# lot_size_fetcher's live lookup fail -- update if the exchange revises these.
# NIFTY: NSE circular NSE/FAOP/70616 (03-Oct-2025) revised 75 -> 65, effective
# the Jan-2026 series (first weekly expiry 06-Jan-2026, monthly 27-Jan-2026).
FALLBACK_LOT_SIZE = {"NIFTY": 65, "BANKNIFTY": 30, "SENSEX": 20, "BANKEX": 15}

TRADEABLE_LABELS = (
    "BUY", "STRONG_BUY", "HIGH_CONVICTION_BUY",
    "SELL", "STRONG_SELL", "HIGH_CONVICTION_SELL",
)

WARMUP_CANDLES = 20           # compute_score's own hard minimum (see scoring_engine.py)
WARMUP_CALENDAR_DAYS = 30     # extra calendar days of candles fetched BEFORE the test window,
                               # fed to the scorer for indicator history, never scored as signals
SL_ATR_MULTIPLIER = 1.5       # index-level stop-loss distance = ATR14 * this (estimate-path + R:R reporting)


# ================================================================== index/option candle fetching
def _access_token():
    token = os.environ.get("UPSTOX_ACCESS_TOKEN")
    if not token:
        raise RuntimeError(
            "UPSTOX_ACCESS_TOKEN is not set. Add it in the dashboard's Settings "
            "tab (or .env) before running a historical backtest."
        )
    return token


def _get(url):
    headers = {"Accept": "application/json", "Authorization": f"Bearer {_access_token()}"}
    resp = requests.get(url, headers=headers, timeout=20)
    resp.raise_for_status()
    return resp.json()


def _rows_to_candles(rows):
    out = []
    for row in rows:
        ts_str, o, h, l, c = row[0], row[1], row[2], row[3], row[4]
        vol = row[5] if len(row) > 5 else 0
        out.append({
            "start": datetime.fromisoformat(ts_str),
            "open": o, "high": h, "low": l, "close": c,
            "volume": vol or 0,
        })
    return out


# Upstox's v3 historical-candle endpoint rejects any single request spanning
# more than ~1 calendar month. Chunk requests to stay safely under that.
MAX_DAYS_PER_REQUEST = 29


def _fetch_historical_chunk(instrument_key, unit, interval, from_date, to_date):
    """Single Upstox historical-candle request, <= MAX_DAYS_PER_REQUEST days.
    Raises RuntimeError with the offending date range on failure so a failed
    chunk is easy to identify inside a longer multi-chunk backtest."""
    hist_url = (
        f"https://api.upstox.com/v3/historical-candle/{instrument_key}/"
        f"{unit}/{interval}/{to_date.isoformat()}/{from_date.isoformat()}"
    )
    try:
        data = _get(hist_url)
    except requests.HTTPError as e:
        raise RuntimeError(
            f"Historical candle fetch failed for {instrument_key} "
            f"[{from_date.isoformat()} -> {to_date.isoformat()}]: {e}"
        ) from e
    return _rows_to_candles(data.get("data", {}).get("candles", []))


def fetch_historical_candles(instrument_key, calendar_days_back=20, unit="minutes", interval=None):
    """Fetches completed-day candles via the V3 historical endpoint -- chunked
    into <=MAX_DAYS_PER_REQUEST-day requests so 30/60/90+ day backtests never
    violate Upstox's ~1-month-per-request limit -- then merges in today's
    in-progress session via the V3 intraday endpoint (today's data only; this
    is NOT used as a fallback for a failed historical request -- if any
    historical chunk fails, the whole call raises rather than silently
    substituting intraday data for a different date range).
    Works for any instrument_key -- index or currently-listed option contract.
    Returns a chronological list of candle dicts, deduplicated by start time."""
    interval = interval or CANDLE_MINUTES
    today = datetime.now(IST).date()
    range_from = today - timedelta(days=calendar_days_back)
    range_to = today - timedelta(days=1)

    candles = []
    chunk_from = range_from
    while chunk_from <= range_to:
        chunk_to = min(chunk_from + timedelta(days=MAX_DAYS_PER_REQUEST - 1), range_to)
        candles.extend(_fetch_historical_chunk(instrument_key, unit, interval, chunk_from, chunk_to))
        chunk_from = chunk_to + timedelta(days=1)

    intraday_url = f"https://api.upstox.com/v3/historical-candle/intraday/{instrument_key}/{unit}/{interval}"
    try:
        data = _get(intraday_url)
        candles.extend(_rows_to_candles(data.get("data", {}).get("candles", [])))
    except requests.HTTPError:
        pass  # market may not have opened yet today, or contract no longer trades -- not fatal

    dedup = {c["start"]: c for c in candles}
    return sorted(dedup.values(), key=lambda c: c["start"])


def trim_to_last_n_trading_days(candles, n_days):
    trading_dates = sorted({c["start"].date() for c in candles}, reverse=True)[:n_days]
    keep = set(trading_dates)
    return [c for c in candles if c["start"].date() in keep]


def estimate_atm_strike(symbol, spot_price):
    """Nearest round strike to spot, using each instrument's real strike
    interval -- an estimate of which contract would have been ATM."""
    interval = INSTRUMENTS[symbol].get("strike_interval", 50)
    return round(spot_price / interval) * interval


# Candidate strikes to compare for liquidity, expressed as a number of
# strike_intervals away from ATM, ATM-first so ties break toward ATM.
# HONEST CAVEAT: Upstox's Expired Instruments API returns OHLCV candles
# per contract, not historical OI -- real historical open interest (what
# the live bot's `check_strike_liquidity()` actually gates on) isn't
# available after the fact. Traded VOLUME on the entry candle is used here
# as the closest available liquidity proxy. This is still not a full
# replay of the live bot's GEMINI-driven strike selection (OI + spread +
# premium + distance from ATM, judged live) -- it's a rule-based
# improvement over blind nearest-ATM, not a claim of matching it exactly.
STRIKE_SEARCH_OFFSETS = (0, 1, -1, 2, -2)


def _candidate_strikes(symbol, spot_price):
    atm = estimate_atm_strike(symbol, spot_price)
    interval = INSTRUMENTS[symbol].get("strike_interval", 50)
    return [atm + offset * interval for offset in STRIKE_SEARCH_OFFSETS]


def _pick_liquid_strike(candidates, lookup_fn):
    """Tries each candidate strike via lookup_fn(strike) -> candle-or-None,
    and returns (strike, candle, had_volume_signal) for the candidate with
    the highest traded volume on its entry candle (ties keep the first/
    ATM-most candidate found, since `candidates` is already ATM-first).
    Returns (None, None, False) if no candidate has any data at all."""
    best_strike, best_candle, best_volume = None, None, -1
    for strike in candidates:
        candle = lookup_fn(strike)
        if candle is None:
            continue
        vol = candle.get("volume") or 0
        if best_candle is None or vol > best_volume:
            best_strike, best_candle, best_volume = strike, candle, vol
    had_volume_signal = best_candle is not None and best_volume > 0
    return best_strike, best_candle, had_volume_signal


# ================================================================== current-expiry real-data fallback
class CurrentExpiryOptionDataSource:
    """Tier-2 real-data source: the currently-configured expiry only (same
    approach as v1). Used when the Expired Instruments API is unavailable
    (no Upstox Plus) or simply has no data for a given signal's date."""

    def __init__(self, symbol, calendar_lookback):
        self.symbol = symbol
        self.calendar_lookback = calendar_lookback
        self._contract_map = None
        self._candle_cache = {}
        self._interval_used = {}
        self._load_failed = False

    def _contracts(self):
        if self._contract_map is not None or self._load_failed:
            return self._contract_map or {}
        cfg = INSTRUMENTS[self.symbol]
        try:
            configuration = upstox_client.Configuration()
            configuration.access_token = _access_token()
            api = upstox_client.OptionsApi(upstox_client.ApiClient(configuration))
            from broker import _fetch_option_contracts
            response = _fetch_option_contracts(api, cfg["instrument_key"], cfg["expiry"])
            mapping = {(c.strike_price, c.instrument_type): c.instrument_key for c in (response.data or [])}
            self._contract_map = mapping
        except (ApiException, Exception):
            self._load_failed = True
            self._contract_map = {}
        return self._contract_map

    def _series(self, opt_key):
        if opt_key not in self._candle_cache:
            candles, interval = [], None
            for iv in ("1minute", CANDLE_MINUTES):
                try:
                    raw = fetch_historical_candles(opt_key, calendar_days_back=self.calendar_lookback,
                                                    interval=iv if iv == "1minute" else CANDLE_MINUTES,
                                                    unit="minutes")
                except Exception:
                    raw = []
                if raw:
                    candles, interval = raw, iv
                    break
            self._candle_cache[opt_key] = {c["start"]: c for c in candles}
            self._interval_used[opt_key] = interval
        return self._candle_cache[opt_key]

    def candle_at(self, strike, option_type, ts):
        inst_type_code = "CE" if option_type == "CALL" else "PE"
        opt_key = self._contracts().get((strike, inst_type_code))
        if not opt_key:
            return None
        return self._series(opt_key).get(ts)

    def candles_in_window(self, strike, option_type, start_ts, end_ts):
        inst_type_code = "CE" if option_type == "CALL" else "PE"
        opt_key = self._contracts().get((strike, inst_type_code))
        if not opt_key:
            return []
        by_ts = self._series(opt_key)
        return sorted((c for t, c in by_ts.items() if start_ts < t <= end_ts), key=lambda c: c["start"])

    def interval_used(self, strike, option_type):
        inst_type_code = "CE" if option_type == "CALL" else "PE"
        opt_key = self._contracts().get((strike, inst_type_code))
        return self._interval_used.get(opt_key)


# ================================================================== position sizing (self-contained)
def size_backtest_position(entry_premium, stop_loss_premium, lot_size, capital, risk_pct, enforce_risk_cap,
                            max_loss_per_trade_rupees=MAX_LOSS_PER_TRADE_RUPEES):
    """Same shape/logic as risk_management.size_position(), but reads/writes
    NOTHING on disk -- capital is whatever the caller's simulated ledger
    currently is, so this never touches your real capital.csv.

    max_loss_per_trade_rupees is a hard ceiling that ALWAYS applies (mirrors
    risk_management.py's MAX_LOSS_PER_TRADE_RUPEES), independent of the
    risk_pct/enforce_risk_cap %-based cap below."""
    if not lot_size or lot_size <= 0:
        return 0, "no lot size available"
    risk_per_unit = abs(entry_premium - stop_loss_premium)
    risk_per_lot = risk_per_unit * lot_size
    capital_per_lot = entry_premium * lot_size
    if risk_per_lot <= 0 or capital_per_lot <= 0:
        return 0, "zero/negative risk or capital per lot"

    max_risk_amt = capital * (risk_pct / 100)
    lots_by_risk = int(max_risk_amt // risk_per_lot)
    lots_by_capital = int(capital // capital_per_lot)
    lots_by_rupee_cap = int(max_loss_per_trade_rupees // risk_per_lot) if max_loss_per_trade_rupees else lots_by_capital

    lots = min(lots_by_risk, lots_by_capital) if enforce_risk_cap else lots_by_capital
    lots = min(lots, lots_by_rupee_cap)

    if lots < 1:
        if lots_by_rupee_cap < 1:
            reason = f"risk per lot exceeds the ₹{max_loss_per_trade_rupees:,.2f} max-loss-per-trade ceiling"
        elif enforce_risk_cap and lots_by_risk < 1:
            reason = "risk per lot exceeds max risk allowed"
        else:
            reason = "capital required for 1 lot exceeds available simulated capital"
        return 0, reason
    return lots, None


# ================================================================== trade resolution
@dataclass
class ResolvedTrade:
    row: dict
    exit_time: datetime
    net_pnl: float


def _apply_slippage(premium, side_is_buy, slippage_pct):
    """Fill is always worse than the quoted premium -- higher when buying
    to open, lower when selling to close -- same convention as
    paper_trading.py's simulated fills."""
    slip = premium * (slippage_pct / 100)
    return round(premium + slip, 2) if side_is_buy else round(max(premium - slip, 0.05), 2)


def _resolve_estimated_premium(entry_index_price):
    """Rough ATM premium estimate used only on the INDEX_ESTIMATE tier, so
    charges/rupee P&L can still be computed even without any real premium
    data. HONEST CAVEAT: this is a rule-of-thumb (% of spot), not derived
    from real IV/time-to-expiry -- treat INDEX_ESTIMATE rows as directional
    sanity checks only, not real money numbers."""
    return round(entry_index_price * (ESTIMATED_ATM_PREMIUM_PCT_OF_SPOT / 100), 2)


def _walk_exit(candles_after_entry, premium_sl, premium_target, entry_premium, max_holding_minutes, entry_ts):
    """Walks real (or estimated-path) candles strictly after entry in order,
    returns (exit_premium, exit_reason, exit_ts) at the first SL/target hit,
    or a time-based exit at max_holding_minutes, or None if nothing usable."""
    last_seen = None
    for c in candles_after_entry:
        held_minutes = (c["start"] - entry_ts).total_seconds() / 60
        hit_target = c["high"] >= premium_target
        hit_sl = c["low"] <= premium_sl
        if hit_target and hit_sl:
            return premium_sl, "SL (target+SL same candle, conservative)", c["start"]
        if hit_target:
            return premium_target, "TARGET", c["start"]
        if hit_sl:
            return premium_sl, "STOP_LOSS", c["start"]
        last_seen = c
        if held_minutes >= max_holding_minutes:
            return c["close"], "TIME_EXIT", c["start"]
    if last_seen is not None:
        return last_seen["close"], "TIME_EXIT (end of available window)", last_seen["start"]
    return None, None, None


def _open_and_resolve_trade(symbol, cfg, candles, idx, score, expired_source, current_source,
                             capital, args):
    """Opens a simulated position at candles[idx]'s close and immediately
    resolves it against the real forward price path (real premium wherever
    available, at the finest granularity Upstox has, falling back tier by
    tier down to an index-points estimate). Returns a fully-populated trade
    row dict, or None if it couldn't even be sized/opened."""
    candle = candles[idx]
    entry_ts = candle["start"]
    entry_index_price = candle["close"]
    signal_date = entry_ts.date()
    side = "BUY" if score.direction == "BULLISH" else "SELL"
    option_type = "CALL" if side == "BUY" else "PUT"
    candidate_strikes = _candidate_strikes(symbol, entry_index_price)
    strike = candidate_strikes[0]  # ATM default; may be overridden below by the liquidity pick

    window = candles[:idx + 1]
    atr14 = ind.atr(window, 14)
    if not atr14:
        return None
    sl_dist = round(atr14 * SL_ATR_MULTIPLIER, 2)
    if side == "BUY":
        index_sl = round(entry_index_price - sl_dist, 2)
        index_target = round(entry_index_price + sl_dist * MIN_REWARD_RISK_RATIO, 2)
    else:
        index_sl = round(entry_index_price + sl_dist, 2)
        index_target = round(entry_index_price - sl_dist * MIN_REWARD_RISK_RATIO, 2)

    # --- tier 1: expired-instruments real premium (many past expiries) ---
    entry_candle = None
    data_source = None
    expiry_used = None
    execution_interval = None
    forward_candles = []
    strike_selection = "ATM (no real option data at all)"

    if not expired_source.unavailable:
        exp = expired_source.expiry_for_date(signal_date)
        if exp is not None:
            picked_strike, picked_candle, had_volume = _pick_liquid_strike(
                candidate_strikes,
                lambda s: expired_source.candle_at(s, option_type, signal_date, entry_ts))
            if picked_candle is not None:
                strike, entry_candle = picked_strike, picked_candle
                data_source = "REAL_PREMIUM_EXPIRED"
                expiry_used = exp.isoformat()
                execution_interval = expired_source.interval_used_for(strike, option_type, signal_date)
                forward_candles = expired_source.candles_in_window(
                    strike, option_type, signal_date, entry_ts,
                    entry_ts + timedelta(minutes=MAX_HOLDING_MINUTES))
                strike_selection = ("LIQUIDITY_VOLUME (expired-instruments)" if had_volume
                                     else "ATM (no volume signal on any nearby strike)")

    # --- tier 2: currently-listed expiry real premium ---
    if entry_candle is None:
        picked_strike, picked_candle, had_volume = _pick_liquid_strike(
            candidate_strikes,
            lambda s: current_source.candle_at(s, option_type, entry_ts))
        if picked_candle is not None:
            strike, entry_candle = picked_strike, picked_candle
            data_source = "REAL_PREMIUM_CURRENT"
            expiry_used = cfg["expiry"]
            execution_interval = current_source.interval_used(strike, option_type)
            forward_candles = current_source.candles_in_window(
                strike, option_type, entry_ts, entry_ts + timedelta(minutes=MAX_HOLDING_MINUTES))
            strike_selection = ("LIQUIDITY_VOLUME (current expiry)" if had_volume
                                 else "ATM (no volume signal on any nearby strike)")

    # --- tier 3: index-points estimate ---
    if entry_candle is None:
        data_source = "INDEX_ESTIMATE"
        execution_interval = f"{CANDLE_MINUTES}minute (index candle, no real option data)"
        strike = candidate_strikes[0]
        raw_entry_premium = _resolve_estimated_premium(entry_index_price)
    else:
        raw_entry_premium = entry_candle["close"]

    premium_sl = round(raw_entry_premium * (1 - SL_PCT / 100), 2)
    premium_target = round(raw_entry_premium * (1 + TARGET_PCT / 100), 2)

    # --- lot size (independent of which premium tier was used) ---
    lot_size = None
    if expiry_used and data_source == "REAL_PREMIUM_EXPIRED":
        lot_size = expired_source.lot_size_for(date.fromisoformat(expiry_used))
    if not lot_size:
        try:
            lot_size = lot_size_fetcher.get_lot_size(cfg["instrument_key"])
        except Exception:
            lot_size = None
    if not lot_size:
        if getattr(args, "allow_fallback_lot_size", False):
            lot_size = FALLBACK_LOT_SIZE.get(symbol)
        else:
            # Default behaviour for a serious backtest: don't silently
            # assume a lot size. No real historical lot size was found for
            # this expiry (neither via the expired-contract lookup nor
            # Upstox's live lookup) -- skip the trade rather than sizing it
            # off a guess. Pass --allow-fallback-lot-size to opt back into
            # the old (less honest) behaviour of using FALLBACK_LOT_SIZE.
            return {
                "symbol": symbol, "date": entry_ts.strftime("%Y-%m-%d"), "time": entry_ts.strftime("%H:%M"),
                "side": side, "option_type": option_type, "strike_est": strike, "expiry_used": expiry_used,
                "data_source": data_source, "confidence": score.confidence, "decision_label": score.decision_label,
                "lots": 0, "lot_size": None, "exit_reason": "SKIPPED_NO_LOT_SIZE_DATA",
                "skip_reason": "NO_LOT_SIZE_DATA: no real historical lot size available for this expiry "
                                "(pass --allow-fallback-lot-size to use the last-resort FALLBACK_LOT_SIZE table instead)",
                "net_pnl": None, "gross_pnl": None,
            }

    entry_fill = _apply_slippage(raw_entry_premium, side_is_buy=True, slippage_pct=args.slippage_pct)
    lots, size_reject_reason = size_backtest_position(
        entry_fill, premium_sl, lot_size, capital, args.risk_pct, args.enforce_risk_cap,
        max_loss_per_trade_rupees=args.max_loss_per_trade)

    if lots < 1:
        return {
            "symbol": symbol, "date": entry_ts.strftime("%Y-%m-%d"), "time": entry_ts.strftime("%H:%M"),
            "side": side, "option_type": option_type, "strike_est": strike, "expiry_used": expiry_used,
            "data_source": data_source, "confidence": score.confidence, "decision_label": score.decision_label,
            "lots": 0, "lot_size": lot_size, "exit_reason": "SKIPPED_NO_CAPITAL_OR_SIZE",
            "skip_reason": size_reject_reason, "net_pnl": None, "gross_pnl": None,
        }

    quantity = lots * lot_size

    if data_source == "INDEX_ESTIMATE":
        # walk forward on the INDEX candles themselves (5-minute), converting
        # the eventual index-point move to a premium move via OPTION_DELTA_APPROX
        # at exit time only (matches v1's approach for this fallback tier).
        future_index = candles[idx + 1: idx + 1 + max(1, MAX_HOLDING_MINUTES // CANDLE_MINUTES) + 2]
        exit_index_price = exit_reason = exit_ts = None
        for c in future_index:
            held = (c["start"] - entry_ts).total_seconds() / 60
            hit_target = c["high"] >= index_target if side == "BUY" else c["low"] <= index_target
            hit_sl = c["low"] <= index_sl if side == "BUY" else c["high"] >= index_sl
            if hit_target and hit_sl:
                exit_index_price, exit_reason, exit_ts = index_sl, "SL (target+SL same candle, conservative)", c["start"]
                break
            if hit_target:
                exit_index_price, exit_reason, exit_ts = index_target, "TARGET", c["start"]
                break
            if hit_sl:
                exit_index_price, exit_reason, exit_ts = index_sl, "STOP_LOSS", c["start"]
                break
            if held >= MAX_HOLDING_MINUTES:
                exit_index_price, exit_reason, exit_ts = c["close"], "TIME_EXIT", c["start"]
                break
        if exit_index_price is None:
            return None  # ran off the end of available data, unresolved -- excluded rather than guessed
        index_points = round((exit_index_price - entry_index_price) * (1 if side == "BUY" else -1), 2)
        exit_premium_raw = max(raw_entry_premium + index_points * OPTION_DELTA_APPROX, 0.05)
    else:
        exit_premium_raw, exit_reason, exit_ts = _walk_exit(
            [c for c in forward_candles if c["start"] > entry_ts],
            premium_sl, premium_target, raw_entry_premium, MAX_HOLDING_MINUTES, entry_ts)
        if exit_premium_raw is None:
            return {
                "symbol": symbol, "date": entry_ts.strftime("%Y-%m-%d"), "time": entry_ts.strftime("%H:%M"),
                "side": side, "option_type": option_type, "strike_est": strike, "expiry_used": expiry_used,
                "data_source": data_source, "confidence": score.confidence, "decision_label": score.decision_label,
                "lots": lots, "lot_size": lot_size, "exit_reason": "NO_OPTION_DATA (flat, excluded)",
                "net_pnl": None, "gross_pnl": None,
            }

    exit_fill = _apply_slippage(exit_premium_raw, side_is_buy=False, slippage_pct=args.slippage_pct)

    charge_breakdown = compute_option_trade_charges(symbol, entry_fill, exit_fill, quantity)
    gross_pnl = round((exit_fill - entry_fill) * quantity, 2)
    net_pnl = round(gross_pnl - charge_breakdown.total_charges, 2)

    risk_amt = round(abs(entry_fill - premium_sl) * quantity, 2)
    reward_amt = round(abs(exit_fill - entry_fill) * quantity, 2)
    realized_rr = round(reward_amt / risk_amt, 2) if risk_amt > 0 and net_pnl > 0 else (
        round(-reward_amt / risk_amt, 2) if risk_amt > 0 else None)

    row = {
        "symbol": symbol,
        "date": entry_ts.strftime("%Y-%m-%d"),
        "time": entry_ts.strftime("%H:%M"),
        "side": side,
        "option_type": option_type,
        "contract_est": f"{int(strike)}{'CE' if option_type == 'CALL' else 'PE'}",
        "strike_est": strike,
        "strike_selection": strike_selection,
        "expiry_used": expiry_used,
        "data_source": data_source,
        "execution_interval": execution_interval,
        "confidence": score.confidence,
        "decision_label": score.decision_label,
        "lots": lots,
        "lot_size": lot_size,
        "quantity": quantity,
        "entry_premium_raw": raw_entry_premium,
        "entry_premium_fill": entry_fill,
        "exit_premium_raw": round(exit_premium_raw, 2),
        "exit_premium_fill": exit_fill,
        "premium_sl": premium_sl,
        "premium_target": premium_target,
        "index_entry_price": entry_index_price,
        "exit_time": exit_ts.isoformat() if exit_ts else None,
        "exit_reason": exit_reason,
        "held_minutes": round((exit_ts - entry_ts).total_seconds() / 60, 1) if exit_ts else None,
        "brokerage": round(charge_breakdown.brokerage, 2),
        "stt": round(charge_breakdown.stt, 2),
        "exchange_txn_charges": round(charge_breakdown.exchange_txn_charges, 2),
        "sebi_charges": round(charge_breakdown.sebi_charges, 2),
        "stamp_duty": round(charge_breakdown.stamp_duty, 2),
        "gst": round(charge_breakdown.gst, 2),
        "total_charges": round(charge_breakdown.total_charges, 2),
        "gross_pnl": gross_pnl,
        "net_pnl": net_pnl,
        "realized_rr": realized_rr,
        "correct": net_pnl > 0,
    }
    return row


# ================================================================== replay driver
def replay_signals(symbol, candles, test_dates, expired_source, current_source, args):
    signal_rows = []
    trade_rows = []
    capital = args.starting_capital

    # Per-day risk state -- mirrors risk_management.RiskState, but reset at
    # the start of each simulated trading day instead of wall-clock midnight.
    current_day = None
    day_start_capital = capital
    day_realized_pnl = 0.0
    consecutive_losses = 0
    day_halted_reason = None

    idx = WARMUP_CANDLES
    n = len(candles)
    while idx < n:
        candle = candles[idx]
        candle_date = candle["start"].date()
        if candle_date not in test_dates:
            idx += 1
            continue

        if candle_date != current_day:
            current_day = candle_date
            day_start_capital = capital
            day_realized_pnl = 0.0
            consecutive_losses = 0
            day_halted_reason = None

        window = candles[:idx + 1]
        score = compute_score(symbol, window)
        if score is None:
            idx += 1
            continue

        signal_rows.append({
            "date": candle["start"].strftime("%Y-%m-%d"),
            "time": candle["start"].strftime("%H:%M"),
            "price": candle["close"],
            "direction": score.direction,
            "decision_label": score.decision_label,
            "confidence_tier": score.confidence_tier,
            "confidence": score.confidence,
            "tradeable": score.tradeable,
        })

        daily_loss_cap = round(day_start_capital * args.daily_loss_pct / 100, 2)
        if day_halted_reason is None:
            if day_realized_pnl <= -daily_loss_cap:
                day_halted_reason = (f"DAILY_LOSS_LIMIT_HIT (₹{-day_realized_pnl:.2f} lost, "
                                      f"limit ₹{daily_loss_cap:.2f})")
            elif consecutive_losses >= args.max_consecutive_losses:
                day_halted_reason = (f"MAX_CONSECUTIVE_LOSSES_HIT ({consecutive_losses}/"
                                      f"{args.max_consecutive_losses})")

        if score.tradeable and score.decision_label in TRADEABLE_LABELS:
            if day_halted_reason is not None:
                idx += 1
                continue
            trade = _open_and_resolve_trade(
                symbol, INSTRUMENTS[symbol], candles, idx, score,
                expired_source, current_source, capital, args)
            if trade is not None:
                trade_rows.append(trade)
                net_pnl = trade.get("net_pnl")
                if net_pnl is not None:
                    capital = round(capital + net_pnl, 2)
                    day_realized_pnl = round(day_realized_pnl + net_pnl, 2)
                    if net_pnl < 0:
                        consecutive_losses += 1
                    else:
                        consecutive_losses = 0
                # advance past this trade's exit so we don't evaluate a new
                # signal while "in" a position -- matches live one-at-a-time behavior
                exit_time_str = trade.get("exit_time")
                if exit_time_str:
                    exit_ts = datetime.fromisoformat(exit_time_str)
                    next_idx = idx + 1
                    while next_idx < n and candles[next_idx]["start"] < exit_ts:
                        next_idx += 1
                    idx = max(next_idx, idx + 1)
                    continue
        idx += 1

    return signal_rows, trade_rows, capital


# ================================================================== metrics
def _max_drawdown(equity_curve):
    """equity_curve: chronological list of capital values. Returns (max_dd_rupees, max_dd_pct)."""
    if not equity_curve:
        return 0.0, 0.0
    peak = equity_curve[0]
    max_dd_rupees = 0.0
    max_dd_pct = 0.0
    for v in equity_curve:
        peak = max(peak, v)
        dd = peak - v
        dd_pct = (dd / peak * 100) if peak > 0 else 0
        max_dd_rupees = max(max_dd_rupees, dd)
        max_dd_pct = max(max_dd_pct, dd_pct)
    return round(max_dd_rupees, 2), round(max_dd_pct, 2)


def _side_breakdown(resolved):
    out = {}
    for side in ("BUY", "SELL"):
        rows = [t for t in resolved if t["side"] == side]
        wins = [t for t in rows if t["net_pnl"] > 0]
        out[side] = {
            "trades": len(rows),
            "wins": len(wins),
            "win_rate_pct": round(100 * len(wins) / len(rows), 1) if rows else None,
            "net_pnl": round(sum(t["net_pnl"] for t in rows), 2) if rows else 0.0,
        }
    return out


REAL_DATA_SOURCES = ("REAL_PREMIUM_EXPIRED", "REAL_PREMIUM_CURRENT")


def _summary_block(rows, starting_capital):
    """Core P&L/risk-metric math for one slice of trade rows (all trades,
    real-only, or estimated-only -- caller decides which slice). `rows` may
    be pre-filtered; only rows with a resolved net_pnl are counted."""
    resolved = [t for t in rows if t.get("net_pnl") is not None]
    wins = [t for t in resolved if t["net_pnl"] > 0]
    losses = [t for t in resolved if t["net_pnl"] <= 0]

    gross_total = round(sum(t["gross_pnl"] for t in resolved), 2)
    charges_total = round(sum(t["total_charges"] for t in resolved), 2)
    net_total = round(sum(t["net_pnl"] for t in resolved), 2)

    gross_win_sum = sum(t["net_pnl"] for t in wins)
    gross_loss_sum = sum(t["net_pnl"] for t in losses)  # negative or zero
    profit_factor = round(gross_win_sum / abs(gross_loss_sum), 2) if gross_loss_sum < 0 else None

    avg_win = round(gross_win_sum / len(wins), 2) if wins else 0.0
    avg_loss = round(abs(gross_loss_sum) / len(losses), 2) if losses else 0.0
    win_rate = (len(wins) / len(resolved)) if resolved else 0.0
    expectancy = round((win_rate * avg_win) - ((1 - win_rate) * avg_loss), 2) if resolved else None
    avg_rr = round(avg_win / avg_loss, 2) if avg_loss > 0 else None

    equity_curve = [starting_capital]
    running = starting_capital
    for t in sorted(resolved, key=lambda r: (r["date"], r["time"])):
        running = round(running + t["net_pnl"], 2)
        equity_curve.append(running)
    max_dd_rupees, max_dd_pct = _max_drawdown(equity_curve)

    return {
        "total_signals_traded": len(resolved),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(100 * win_rate, 1) if resolved else None,
        "gross_pnl": gross_total,
        "total_charges": charges_total,
        "net_pnl": net_total,
        "profit_factor": profit_factor,
        "expectancy_per_trade": expectancy,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "avg_realized_rr": avg_rr,
        "max_drawdown_rupees": max_dd_rupees,
        "max_drawdown_pct": max_dd_pct,
        "starting_capital": starting_capital,
        "ending_capital": equity_curve[-1],
        "by_side": _side_breakdown(resolved),
        "equity_curve": equity_curve,
    }


def summarize(trade_rows, starting_capital):
    """Top-level summary. IMPORTANT: `net_pnl`/`gross_pnl`/etc at the TOP
    LEVEL are COMBINED across real-premium AND INDEX_ESTIMATE trades -- kept
    for backward compatibility with existing callers/CSVs. Do not treat the
    top-level net_pnl as "the" result on its own: `summary["real_data"]` is
    the headline (REAL OPTION DATA NET P&L, real premiums only) and
    `summary["estimated_data"]` is the INDEX_ESTIMATE-only slice, which is a
    directional sanity check, not a real-money number (no real premium was
    ever observed for those signals)."""
    resolved = [t for t in trade_rows if t.get("net_pnl") is not None]

    real_rows = [t for t in trade_rows if t.get("data_source") in REAL_DATA_SOURCES]
    estimated_rows = [t for t in trade_rows if t.get("data_source") == "INDEX_ESTIMATE"]

    combined = _summary_block(trade_rows, starting_capital)
    combined["real_premium_expired_trades"] = sum(1 for t in resolved if t["data_source"] == "REAL_PREMIUM_EXPIRED")
    combined["real_premium_current_expiry_trades"] = sum(1 for t in resolved if t["data_source"] == "REAL_PREMIUM_CURRENT")
    combined["estimated_trades"] = sum(1 for t in resolved if t["data_source"] == "INDEX_ESTIMATE")
    combined["skipped_no_capital"] = sum(1 for t in trade_rows if t.get("exit_reason") == "SKIPPED_NO_CAPITAL_OR_SIZE")
    combined["skipped_no_lot_size"] = sum(1 for t in trade_rows if t.get("exit_reason") == "SKIPPED_NO_LOT_SIZE_DATA")
    combined["no_data_excluded"] = sum(1 for t in trade_rows if t.get("exit_reason") == "NO_OPTION_DATA (flat, excluded)")

    # headline: REAL option data only -- what actually traded at real
    # observed premiums, with real charges. This is the number to trust.
    combined["real_data"] = _summary_block(real_rows, starting_capital)
    combined["real_data"]["note"] = "REAL OPTION DATA NET P&L -- real observed premiums only. This is the headline number."
    # INDEX_ESTIMATE slice -- no real premium was ever available for these
    # signals; P&L is derived from index-point movement x a fixed 0.5-delta
    # approximation (see OPTION_DELTA_APPROX / _resolve_estimated_premium).
    combined["estimated_data"] = _summary_block(estimated_rows, starting_capital)
    combined["estimated_data"]["note"] = "ESTIMATED P&L -- no real option premium data was available for these " \
                                          "signals; directional sanity check only, NOT a real-money number."

    return combined


# ================================================================== driver
def run_backtest(symbol, *, days=30, calendar_lookback=None, starting_capital=None,
                  risk_pct=None, enforce_risk_cap=None, slippage_pct=None, oos_split=None,
                  allow_fallback_lot_size=False, max_loss_per_trade=None,
                  daily_loss_pct=None, max_consecutive_losses=None):
    """Programmatic entry point -- used by both the CLI (main(), below) and
    dashboard.py's Historical Backtest tab. Every parameter is optional and
    falls back to the same defaults the CLI uses (see config.py)."""
    from types import SimpleNamespace
    args = SimpleNamespace(
        days=days,
        calendar_lookback=calendar_lookback,
        starting_capital=starting_capital if starting_capital is not None else DEFAULT_STARTING_CAPITAL,
        risk_pct=risk_pct if risk_pct is not None else MAX_RISK_PER_TRADE_PCT,
        enforce_risk_cap=enforce_risk_cap if enforce_risk_cap is not None else ENFORCE_RISK_PCT_CAP,
        slippage_pct=slippage_pct if slippage_pct is not None else SLIPPAGE_PCT,
        oos_split=oos_split,
        allow_fallback_lot_size=allow_fallback_lot_size,
        max_loss_per_trade=max_loss_per_trade if max_loss_per_trade is not None else MAX_LOSS_PER_TRADE_RUPEES,
        daily_loss_pct=daily_loss_pct if daily_loss_pct is not None else MAX_DAILY_LOSS_PCT,
        max_consecutive_losses=max_consecutive_losses if max_consecutive_losses is not None else MAX_CONSECUTIVE_LOSSES,
    )
    cfg = INSTRUMENTS[symbol]
    calendar_lookback = args.calendar_lookback or (args.days + WARMUP_CALENDAR_DAYS + 15)
    raw = fetch_historical_candles(cfg["instrument_key"], calendar_days_back=calendar_lookback)
    if not raw:
        raise RuntimeError(f"No historical candles returned for {symbol}.")

    all_trading_dates = sorted({c["start"].date() for c in raw}, reverse=True)
    test_dates = set(all_trading_dates[:args.days])
    if len(test_dates) < args.days:
        print(f"  Note: only {len(test_dates)} trading days available in the requested window for {symbol} "
              f"(asked for {args.days}) -- try a larger --calendar-lookback.")

    candles = raw  # keep full series (warm-up + test window) for indicator context
    if len(candles) < WARMUP_CANDLES + 1:
        raise RuntimeError(
            f"Only {len(candles)} candles available for {symbol} -- need at least {WARMUP_CANDLES + 1}. "
            f"Try a larger --calendar-lookback."
        )

    expired_source = ExpiredOptionDataSource(cfg["instrument_key"])
    current_source = CurrentExpiryOptionDataSource(symbol, calendar_lookback)

    signal_rows, trade_rows, ending_capital = replay_signals(
        symbol, candles, test_dates, expired_source, current_source, args)

    summary = summarize(trade_rows, args.starting_capital)
    summary["symbol"] = symbol
    summary["trading_days_used"] = sorted(d.isoformat() for d in test_dates)
    summary["candles_used"] = len([c for c in candles if c["start"].date() in test_dates])
    summary["expired_data_available"] = not expired_source.unavailable
    if expired_source.unavailable:
        summary["expired_data_unavailable_reason"] = expired_source.unavailable_reason

    if args.oos_split:
        sorted_dates = sorted(test_dates)
        split_at = int(len(sorted_dates) * args.oos_split)
        in_sample_dates = set(sorted_dates[:split_at])
        oos_dates = set(sorted_dates[split_at:])
        in_sample_trades = [t for t in trade_rows if t.get("date") and date.fromisoformat(t["date"]) in in_sample_dates]
        oos_trades = [t for t in trade_rows if t.get("date") and date.fromisoformat(t["date"]) in oos_dates]
        summary["in_sample"] = summarize(in_sample_trades, args.starting_capital)
        summary["in_sample"]["trading_days_used"] = sorted(d.isoformat() for d in in_sample_dates)
        summary["out_of_sample"] = summarize(oos_trades, args.starting_capital)
        summary["out_of_sample"]["trading_days_used"] = sorted(d.isoformat() for d in oos_dates)

    os.makedirs(REPORTS_FOLDER, exist_ok=True)
    trades_path = os.path.join(REPORTS_FOLDER, f"historical_backtest_{symbol}_trades.csv")
    summary_path = os.path.join(REPORTS_FOLDER, f"historical_backtest_{symbol}_summary.json")
    _write_trades_csv(trades_path, trade_rows)
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, default=str)

    return candles, signal_rows, trade_rows, summary


def _write_trades_csv(path, trade_rows):
    fields = [
        "symbol", "date", "time", "side", "option_type", "contract_est", "strike_est", "strike_selection",
        "expiry_used", "data_source", "execution_interval", "confidence", "decision_label",
        "lots", "lot_size", "quantity",
        "entry_premium_raw", "entry_premium_fill", "exit_premium_raw", "exit_premium_fill",
        "premium_sl", "premium_target", "index_entry_price",
        "exit_time", "exit_reason", "held_minutes",
        "brokerage", "stt", "exchange_txn_charges", "sebi_charges", "stamp_duty", "gst", "total_charges",
        "gross_pnl", "net_pnl", "realized_rr", "correct", "skip_reason",
    ]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in trade_rows:
            writer.writerow(row)


def _print_summary_block(label, s):
    print(f"  [{label}] Trading days: {len(s['trading_days_used'])}  Trades: {s['total_signals_traded']}  "
          f"Wins: {s['wins']}  Losses: {s['losses']}  Win rate: {s['win_rate_pct']}%")
    print(f"  [{label}] Gross P&L: Rs.{s['gross_pnl']:,.2f}  Charges: Rs.{s['total_charges']:,.2f}  "
          f"Net P&L: Rs.{s['net_pnl']:,.2f}")
    print(f"  [{label}] Profit Factor: {s['profit_factor']}  Expectancy/trade: Rs.{s['expectancy_per_trade']}  "
          f"Avg realized R:R: {s['avg_realized_rr']}")
    print(f"  [{label}] Max Drawdown: Rs.{s['max_drawdown_rupees']:,.2f} ({s['max_drawdown_pct']}%)  "
          f"Capital: Rs.{s['starting_capital']:,.2f} -> Rs.{s['ending_capital']:,.2f}")
    for side, d in s["by_side"].items():
        print(f"  [{label}] {side}: {d['trades']} trades, {d['win_rate_pct']}% win rate, Rs.{d['net_pnl']:,.2f} net")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbol", choices=list(INSTRUMENTS.keys()), default=None,
                         help="Instrument to backtest (default: all instruments in config.py)")
    parser.add_argument("--days", type=int, default=30, help="Number of trading days to replay (default: 30)")
    parser.add_argument("--calendar-lookback", type=int, default=None,
                         help="Calendar days of candles to request before trimming to --days trading days "
                              "(default: --days + 30 warm-up + 15 buffer for weekends/holidays)")
    parser.add_argument("--starting-capital", type=float, default=DEFAULT_STARTING_CAPITAL,
                         help=f"Simulated starting capital for position sizing (default: {DEFAULT_STARTING_CAPITAL})")
    parser.add_argument("--risk-pct", type=float, default=MAX_RISK_PER_TRADE_PCT,
                         help=f"Risk %% of simulated capital per trade (default: {MAX_RISK_PER_TRADE_PCT})")
    parser.add_argument("--enforce-risk-cap", action="store_true", default=ENFORCE_RISK_PCT_CAP,
                         help="Reject/undersize a trade if risk-per-lot exceeds --risk-pct of capital "
                              "(default: follows config.ENFORCE_RISK_PCT_CAP)")
    parser.add_argument("--slippage-pct", type=float, default=SLIPPAGE_PCT,
                         help=f"Simulated slippage/spread cost applied to both fills (default: {SLIPPAGE_PCT})")
    parser.add_argument("--max-loss-per-trade", type=float, default=MAX_LOSS_PER_TRADE_RUPEES,
                         help=f"Hard rupee ceiling on risk for a SINGLE trade, always enforced regardless "
                              f"of --enforce-risk-cap (default: {MAX_LOSS_PER_TRADE_RUPEES})")
    parser.add_argument("--daily-loss-pct", type=float, default=MAX_DAILY_LOSS_PCT,
                         help=f"Halt new trades for the rest of the (simulated) day once realized losses "
                              f"reach this %% of that day's starting capital (default: {MAX_DAILY_LOSS_PCT})")
    parser.add_argument("--max-consecutive-losses", type=int, default=MAX_CONSECUTIVE_LOSSES,
                         help=f"Halt new trades for the rest of the (simulated) day after this many "
                              f"back-to-back losing trades (default: {MAX_CONSECUTIVE_LOSSES})")
    parser.add_argument("--oos-split", type=float, default=None,
                         help="Fraction (0-1) of the test window to treat as in-sample; the rest is reported "
                              "separately as out-of-sample. E.g. 0.7 = first 70%% of days in-sample. "
                              "Omit to skip the split.")
    parser.add_argument("--allow-fallback-lot-size", action="store_true", default=False,
                         help="If no real historical lot size can be found for a signal's expiry (neither the "
                              "expired-contract lookup nor Upstox's live lookup), use the last-resort "
                              "FALLBACK_LOT_SIZE table instead of skipping the trade. Off by default -- a "
                              "silently-assumed lot size can hide missing historical data, so the default is "
                              "to skip and record SKIPPED_NO_LOT_SIZE_DATA.")
    args = parser.parse_args()

    symbols = [args.symbol] if args.symbol else list(INSTRUMENTS.keys())

    for symbol in symbols:
        print(f"\n===== {symbol}: downloading & replaying last {args.days} trading days =====")
        try:
            candles, signal_rows, trade_rows, summary = run_backtest(
                symbol, days=args.days, calendar_lookback=args.calendar_lookback,
                starting_capital=args.starting_capital, risk_pct=args.risk_pct,
                enforce_risk_cap=args.enforce_risk_cap, slippage_pct=args.slippage_pct,
                oos_split=args.oos_split, allow_fallback_lot_size=args.allow_fallback_lot_size,
                max_loss_per_trade=args.max_loss_per_trade, daily_loss_pct=args.daily_loss_pct,
                max_consecutive_losses=args.max_consecutive_losses)
        except Exception as e:
            print(f"  FAILED: {e}")
            continue

        if not summary["expired_data_available"]:
            print(f"  NOTE: {summary.get('expired_data_unavailable_reason', 'Expired-instruments data unavailable.')}")

        print(f"\n  ================ REAL OPTION DATA (headline) ================")
        _print_summary_block("REAL", summary["real_data"])
        print(f"\n  ================ ESTIMATED (INDEX_ESTIMATE) — directional sanity check only ================")
        _print_summary_block("ESTIMATED", summary["estimated_data"])
        print(f"\n  ================ COMBINED (real + estimated) ================")
        _print_summary_block("COMBINED", summary)
        print(f"  Data sources: {summary['real_premium_expired_trades']} real (expired-instruments), "
              f"{summary['real_premium_current_expiry_trades']} real (current expiry), "
              f"{summary['estimated_trades']} estimated")
        if summary["skipped_no_capital"]:
            print(f"  Note: {summary['skipped_no_capital']} signal(s) skipped -- couldn't size even 1 lot.")
        if summary["skipped_no_lot_size"]:
            print(f"  Note: {summary['skipped_no_lot_size']} signal(s) skipped -- no real historical lot size "
                  f"found (pass --allow-fallback-lot-size to use FALLBACK_LOT_SIZE instead of skipping).")
        if summary["no_data_excluded"]:
            print(f"  Note: {summary['no_data_excluded']} trade(s) excluded -- no option data ever found.")

        if "in_sample" in summary:
            print()
            _print_summary_block("IN-SAMPLE (combined)", summary["in_sample"])
            _print_summary_block("OUT-OF-SAMPLE (combined)", summary["out_of_sample"])

        print(f"  Report written to: {REPORTS_FOLDER}/historical_backtest_{symbol}_trades.csv")


if __name__ == "__main__":
    main()
