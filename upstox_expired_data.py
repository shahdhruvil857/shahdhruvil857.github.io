"""
Wrapper around Upstox's "Expired Instruments" API family, which is what
makes a REAL multi-expiry, multi-week historical option-premium backtest
possible (instead of only ever having real data for whichever expiry is
currently listed).

Endpoints used (all under https://api.upstox.com/v2/expired-instruments/):
  - GET /expiries?instrument_key=...
        -> list of past expiry dates for an underlying (up to ~6 months back).
  - GET /option/contract?instrument_key=...&expiry_date=...
        -> every strike/CE-PE for that expiry, each with its own
           expired_instrument_key (format "NSE_FO|<token>|<DD-MM-YYYY>").
  - GET /historical-candle/{expired_instrument_key}/{interval}/{to_date}/{from_date}
        -> real OHLC candles for that expired contract. interval is one of
           1minute / 3minute / 5minute / 15minute / 30minute / day.

IMPORTANT PREREQUISITE: this whole API family is gated behind an "Upstox
Plus" subscription. If your account isn't on Plus, every call here fails
with error code UDAPI1149 ("This API is available exclusively with an
Upstox Plus plan subscription"). This module detects that specific error
and raises PlusPlanRequired so callers (historical_backtest.py) can fall
back cleanly to current-expiry-only data with a clear message, instead of
crashing. Check community.upstox.com or your Upstox account plan page if
you're unsure whether you have Plus.

Also note: expired-instruments data is only available from ~Oct 2024
onward (Upstox's own community forum confirms nothing works before that),
and 1-minute granularity may be capped to a shorter recent window the same
way the regular (non-expired) historical-candle API caps 1-minute data to
the last month -- if a 1-minute request comes back empty, this module
automatically retries at 5-minute and finally falls back to daily so a
backtest degrades gracefully instead of losing the whole day's data.

Everything is cached to disk under CACHE_DIR, since a 30-90 day / 3-symbol
backtest can mean hundreds of contract-lookups and candle-downloads --
caching means re-running the backtest (e.g. after a code change) is instant
and free, not another few hundred API calls.
"""

import json
import os
from datetime import datetime, timedelta, date, timezone

import requests

from config import IST

CACHE_DIR = "cache/expired_options"
_BASE = "https://api.upstox.com/v2/expired-instruments"

CANDLE_INTERVALS = ("1minute", "3minute", "5minute", "15minute", "30minute", "day")


class PlusPlanRequired(RuntimeError):
    """Raised when Upstox returns UDAPI1149 -- account isn't on the Upstox
    Plus plan, so the Expired Instruments API family isn't usable at all."""
    pass


class ExpiredDataError(RuntimeError):
    """Any other failure talking to the expired-instruments API."""
    pass


def _access_token():
    token = os.environ.get("UPSTOX_ACCESS_TOKEN")
    if not token:
        raise RuntimeError("UPSTOX_ACCESS_TOKEN is not set.")
    return token


def _get(url, params=None):
    headers = {"Accept": "application/json", "Authorization": f"Bearer {_access_token()}"}
    resp = requests.get(url, headers=headers, params=params, timeout=20)
    if resp.status_code >= 400:
        body = ""
        try:
            body = resp.json()
        except Exception:
            body = resp.text[:300]
        if "UDAPI1149" in str(body):
            raise PlusPlanRequired(
                "Upstox Expired Instruments API requires an Upstox Plus plan subscription. "
                "Your account doesn't have it (error UDAPI1149). Real multi-expiry historical "
                "backtesting isn't available without Plus -- falling back to current-expiry-only "
                "data (see historical_backtest.py's INDEX_ESTIMATE fallback)."
            )
        raise ExpiredDataError(f"Expired-instruments API error {resp.status_code} for {url}: {body}")
    return resp.json()


def _cache_path(*parts):
    safe_parts = [str(p).replace("|", "_").replace("/", "_").replace(" ", "_") for p in parts]
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, "__".join(safe_parts) + ".json")


def _cache_read(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None
    return None


def _cache_write(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


# ---------------------------------------------------------------- expiries
def get_expired_expiries(instrument_key: str) -> list:
    """Returns sorted list of date objects -- every past expiry Upstox still
    has data for (typically the last ~6 months of weeklies), cached to disk
    since this changes at most once a week."""
    cache_path = _cache_path("expiries", instrument_key)
    cached = _cache_read(cache_path)
    today_str = datetime.now(IST).date().isoformat()
    if cached and cached.get("fetched_on") == today_str:
        return [date.fromisoformat(d) for d in cached["expiries"]]

    data = _get(f"{_BASE}/expiries", params={"instrument_key": instrument_key})
    expiries = sorted(data.get("data", []))
    _cache_write(cache_path, {"fetched_on": today_str, "expiries": expiries})
    return [date.fromisoformat(d) for d in expiries]


def nearest_expiry_on_or_after(instrument_key: str, target_date: date):
    """The weekly expiry that was 'current' (still live, not yet expired) on
    `target_date` -- i.e. the smallest expiry date >= target_date. This is
    what auto-selects the correct expiry per historical trading day instead
    of relying on a hand-maintained config.py value."""
    expiries = get_expired_expiries(instrument_key)
    candidates = [e for e in expiries if e >= target_date]
    return min(candidates) if candidates else None


# ---------------------------------------------------------------- contracts
def get_expired_option_contracts(instrument_key: str, expiry_date: date) -> dict:
    """Returns {(strike_price, "CE"/"PE"): expired_instrument_key, ...} for
    every strike listed under this expiry. Cached to disk permanently (an
    expired expiry's strike list never changes)."""
    cache_path = _cache_path("contracts", instrument_key, expiry_date.isoformat())
    cached = _cache_read(cache_path)
    if cached is not None:
        return _deserialize_contract_map(cached)

    data = _get(f"{_BASE}/option/contract", params={
        "instrument_key": instrument_key, "expiry_date": expiry_date.isoformat(),
    })
    serializable = {}
    for c in data.get("data", []):
        serializable[f"{c['strike_price']}||{c['instrument_type']}"] = c["instrument_key"]
    # lot size is the same for every strike under one expiry -- stash it separately
    serializable["__lot_size__"] = data["data"][0]["lot_size"] if data.get("data") else None
    _cache_write(cache_path, serializable)
    return _deserialize_contract_map(serializable)


def _deserialize_contract_map(serializable: dict) -> dict:
    """Turns the cache's flat {"strike||type": instrument_key, "__lot_size__": n}
    shape back into {(strike, type): instrument_key}, skipping the lot-size entry."""
    mapping = {}
    for k, v in serializable.items():
        if k == "__lot_size__":
            continue
        strike_str, opt_type = k.split("||")
        mapping[(float(strike_str), opt_type)] = v
    return mapping


def get_lot_size_for_expiry(instrument_key: str, expiry_date: date):
    """Real lot size as listed for this specific expired expiry (lot sizes
    are occasionally revised by the exchange, so the CURRENT lot size isn't
    always what applied historically)."""
    cache_path = _cache_path("contracts", instrument_key, expiry_date.isoformat())
    cached = _cache_read(cache_path)
    if cached is None:
        get_expired_option_contracts(instrument_key, expiry_date)  # populates cache
        cached = _cache_read(cache_path)
    return (cached or {}).get("__lot_size__")


# ---------------------------------------------------------------- candles
def fetch_expired_candles(expired_instrument_key: str, interval: str, from_date: date, to_date: date) -> list:
    """Real OHLC candles for one expired option contract, one interval,
    cached to disk permanently (an expired contract's price history never
    changes). Returns chronological list of {"start","open","high","low","close","volume"}.
    Falls back automatically: 1minute -> 5minute -> day if a finer interval
    comes back empty (Upstox sometimes only retains coarser granularity the
    further back you go)."""
    if interval not in CANDLE_INTERVALS:
        raise ValueError(f"interval must be one of {CANDLE_INTERVALS}")

    cache_path = _cache_path("candles", expired_instrument_key, interval, from_date.isoformat(), to_date.isoformat())
    cached = _cache_read(cache_path)
    if cached is not None:
        return [_row_to_candle(r) for r in cached]

    url = f"{_BASE}/historical-candle/{expired_instrument_key}/{interval}/{to_date.isoformat()}/{from_date.isoformat()}"
    data = _get(url)
    rows = data.get("data", {}).get("candles", [])
    _cache_write(cache_path, rows)
    return [_row_to_candle(r) for r in rows]


def fetch_expired_candles_with_fallback(expired_instrument_key: str, from_date: date, to_date: date,
                                         preferred_interval: str = "1minute") -> tuple:
    """Tries `preferred_interval` first, falls back through progressively
    coarser intervals if empty. Returns (candles, interval_actually_used)."""
    fallback_chain = ["1minute", "5minute", "day"]
    if preferred_interval in fallback_chain:
        fallback_chain = fallback_chain[fallback_chain.index(preferred_interval):]
    else:
        fallback_chain = [preferred_interval] + fallback_chain

    for interval in fallback_chain:
        try:
            candles = fetch_expired_candles(expired_instrument_key, interval, from_date, to_date)
        except PlusPlanRequired:
            raise
        except ExpiredDataError:
            continue
        if candles:
            return candles, interval
    return [], preferred_interval


def _row_to_candle(row):
    ts_str, o, h, l, c = row[0], row[1], row[2], row[3], row[4]
    vol = row[5] if len(row) > 5 else 0
    return {
        "start": datetime.fromisoformat(ts_str),
        "open": o, "high": h, "low": l, "close": c,
        "volume": vol or 0,
    }


# ---------------------------------------------------------------- high-level source
class ExpiredOptionDataSource:
    """High-level entry point used by historical_backtest.py: given a
    symbol + the date a signal fired, transparently figures out which
    weekly expiry was current on that date, looks up the strike's
    expired_instrument_key, and returns real premium candles for it -- at
    1-minute resolution where available, so SL/target execution can be
    checked candle-by-candle within the holding window rather than only at
    the 5-minute signal-candle boundary.

    If the account isn't on Upstox Plus (or any other expired-data call
    fails), `unavailable` is set True after the first failure and every
    subsequent call returns None immediately -- so a backtest degrades to
    the INDEX_ESTIMATE fallback path instead of retrying a doomed call
    hundreds of times.
    """

    def __init__(self, instrument_key: str):
        self.instrument_key = instrument_key
        self.unavailable = False
        self.unavailable_reason = None
        self._contract_cache = {}   # expiry_date -> {(strike, type): expired_instrument_key}
        self._candle_cache = {}     # expired_instrument_key -> {ts: candle}
        self._interval_used = {}    # expired_instrument_key -> interval string actually used

    def expiry_for_date(self, target_date: date):
        if self.unavailable:
            return None
        try:
            return nearest_expiry_on_or_after(self.instrument_key, target_date)
        except PlusPlanRequired as e:
            self.unavailable, self.unavailable_reason = True, str(e)
            return None
        except ExpiredDataError:
            return None

    def _contracts_for(self, expiry_date: date):
        if expiry_date in self._contract_cache:
            return self._contract_cache[expiry_date]
        try:
            mapping = get_expired_option_contracts(self.instrument_key, expiry_date)
        except PlusPlanRequired as e:
            self.unavailable, self.unavailable_reason = True, str(e)
            mapping = {}
        except ExpiredDataError:
            mapping = {}
        self._contract_cache[expiry_date] = mapping
        return mapping

    def lot_size_for(self, expiry_date: date):
        try:
            return get_lot_size_for_expiry(self.instrument_key, expiry_date)
        except (PlusPlanRequired, ExpiredDataError):
            return None

    def candle_at(self, strike: float, option_type: str, signal_date: date, ts):
        """Returns the real premium candle at exact timestamp `ts` (whatever
        granularity was actually available -- see interval_used_for), or
        None if no real data exists for this strike/date."""
        if self.unavailable:
            return None
        expiry = self.expiry_for_date(signal_date)
        if expiry is None:
            return None
        contracts = self._contracts_for(expiry)
        inst_type_code = "CE" if option_type == "CALL" else "PE"
        opt_key = contracts.get((float(strike), inst_type_code))
        if not opt_key:
            return None
        if opt_key not in self._candle_cache:
            candles, interval = fetch_expired_candles_with_fallback(
                opt_key, from_date=expiry - timedelta(days=10), to_date=expiry)
            self._candle_cache[opt_key] = {c["start"]: c for c in candles}
            self._interval_used[opt_key] = interval
        return self._candle_cache[opt_key].get(ts)

    def candles_in_window(self, strike: float, option_type: str, signal_date: date, start_ts, end_ts):
        """All real premium candles (chronological) strictly between
        start_ts and end_ts inclusive -- used to check SL/target hits at
        finer-than-signal-candle resolution within a trade's holding
        window."""
        if self.unavailable:
            return []
        expiry = self.expiry_for_date(signal_date)
        if expiry is None:
            return []
        contracts = self._contracts_for(expiry)
        inst_type_code = "CE" if option_type == "CALL" else "PE"
        opt_key = contracts.get((float(strike), inst_type_code))
        if not opt_key:
            return []
        if opt_key not in self._candle_cache:
            candles, interval = fetch_expired_candles_with_fallback(
                opt_key, from_date=expiry - timedelta(days=10), to_date=expiry)
            self._candle_cache[opt_key] = {c["start"]: c for c in candles}
            self._interval_used[opt_key] = interval
        by_ts = self._candle_cache[opt_key]
        return sorted((c for t, c in by_ts.items() if start_ts <= t <= end_ts), key=lambda c: c["start"])

    def interval_used_for(self, strike: float, option_type: str, signal_date: date):
        expiry = self.expiry_for_date(signal_date)
        if expiry is None:
            return None
        contracts = self._contracts_for(expiry)
        inst_type_code = "CE" if option_type == "CALL" else "PE"
        opt_key = contracts.get((float(strike), inst_type_code))
        return self._interval_used.get(opt_key)
