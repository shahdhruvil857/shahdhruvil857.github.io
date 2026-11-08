"""
Reusable automatic option-expiry resolver.

WHY THIS EXISTS
----------------
The bot used to depend on a hardcoded `expiry` value per index in config.py
(e.g. SENSEX -> "2026-08-06"). The moment that weekly expiry passed (or the
exchange listed a different one), every option-chain request for that index
returned NO DATA and the bot kept logging:

    [SENSEX] Option chain returned NO DATA for expiry=2026-08-06

`expiries.py` could already *detect* the available expiries from Upstox's
`get_option_contracts` API, but nothing actually consumed that list -- the
main bot just kept reading config.py.

This module closes that gap. It is the single source of truth for "what is
the active expiry for symbol X right now?" inside the running bot. It:

  1. Fetches the list of currently-listed expiries from Upstox (the same
     endpoint expiries.py / lot_size_fetcher.py already use, so no new API
     surface).
  2. Filters out anything that has already expired (today > expiry in IST).
  3. Picks the *nearest valid future* expiry. If the value in config.py is
     still in the broker's live list AND hasn't expired yet, prefer it (so a
     human can still pin a specific weekly if they want to). Otherwise pick
     the soonest valid future expiry the broker actually offers.
  4. Caches the resolved expiry in memory for `CACHE_TTL_SECONDS` (default
     5 minutes) so we don't hammer the API on every candle close.
  5. Re-checks the broker periodically AND whenever the cached expiry is no
     longer in the live list (i.e. it just rolled) -- so the bot
     automatically advances to the next weekly as each one expires, with no
     config edit and no restart.
  6. If the broker/API is temporarily unreachable, KEEPS THE LAST KNOWN
     valid expiry and retries safely on the next call -- the bot never
     crashes because Upstox returned a 429/5xx for one request.
  7. Logs the resolved expiry clearly:
         [NIFTY] Active expiry: 2026-08-11

This module is intentionally framework-light: it does NOT import config at
module top-level (to avoid circulars -- config.py reads .env which other
modules depend on), takes `instrument_key` + `configured_expiry` as plain
arguments, and returns plain strings. The InstrumentPipeline in
candle_pipeline.py is the only caller.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import date, datetime
from typing import Optional

import upstox_client
from upstox_client.rest import ApiException

from config import IST

logger = logging.getLogger(__name__)


# How long a resolved expiry is trusted before re-checking the broker.
# 5 minutes is short enough to roll within one candle of expiry, long
# enough to avoid an API call on every 5-minute candle close (each candle
# close already fires one option-chain request per symbol).
CACHE_TTL_SECONDS = 5 * 60


def _today_ist() -> date:
    """Today's date in IST. The bot trades Indian market hours only; expiry
    comparisons must always use IST, never the host machine's local tz."""
    return datetime.now(IST).date()


def _parse_iso_date(s: str) -> Optional[date]:
    """Parse YYYY-MM-DD (Upstox's contract expiry format). Returns None on
    any failure rather than raising -- a malformed entry in the broker
    response must never crash the resolver."""
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _fetch_available_expiries(instrument_key: str) -> list[str]:
    """Calls Upstox's `get_option_contracts` endpoint (the same one
    expiries.py / lot_size_fetcher.py already use) and returns the sorted
    unique list of expiry date strings the broker currently has listed for
    this underlying. Raises on any API failure -- the caller catches and
    keeps the last known good expiry."""
    access_token = os.environ.get("UPSTOX_ACCESS_TOKEN")
    if not access_token:
        raise RuntimeError("UPSTOX_ACCESS_TOKEN is not set in the environment.")

    configuration = upstox_client.Configuration()
    configuration.access_token = access_token
    api_instance = upstox_client.OptionsApi(upstox_client.ApiClient(configuration))

    response = api_instance.get_option_contracts(instrument_key)
    expiries = sorted({str(c.expiry) for c in (response.data or []) if c and c.expiry})
    # Upstox returns datetimes like "2026-08-13" -- normalise to date-only.
    return [e[:10] for e in expiries if e]


class ExpiryResolver:
    """Per-instrument resolver that turns the broker's currently-listed
    expiries + the config.py default into the *one* expiry the bot should
    actually trade right now.

    Thread-safe (one resolver per instrument; the bot's pipeline is
    single-threaded but the Streamlit dashboard can call into bot modules
    concurrently, so a lock is cheap insurance)."""

    def __init__(self, symbol: str, instrument_key: str, configured_expiry: Optional[str]):
        self.symbol = symbol
        self.instrument_key = instrument_key
        self.configured_expiry = configured_expiry  # what config.py says (may be None / stale)
        self._lock = threading.Lock()
        self._active_expiry: Optional[str] = None  # last known good, used as fallback
        self._last_check_ts: float = 0.0  # epoch seconds
        self._last_logged: Optional[str] = None  # only log when value changes

    # ------------------------------------------------------------------ helpers
    def _is_expired(self, expiry_str: str) -> bool:
        """True if `expiry_str` (YYYY-MM-DD) is strictly before today in IST.
        Today itself is treated as NOT expired -- the contract is still
        tradeable until market close on its expiry day."""
        d = _parse_iso_date(expiry_str)
        if d is None:
            return True  # unparseable -> don't trust it
        return d < _today_ist()

    def _pick_best(self, live_expiries: list[str]) -> Optional[str]:
        """Pick the expiry the bot should actually trade.

        Preference order:
          1. The configured expiry, IF the broker still lists it AND it
             hasn't expired yet. (Lets a human pin a specific weekly.)
          2. The soonest non-expired expiry in the broker's live list.
          3. None if the broker returned nothing usable.
        """
        future = [e for e in live_expiries if not self._is_expired(e)]
        if not future:
            return None

        if self.configured_expiry:
            cfg = self.configured_expiry[:10]
            if cfg in future:
                return cfg
        # soonest future expiry (list is already sorted ascending by _fetch)
        return future[0]

    # --------------------------------------------------------------- public API
    def get_active_expiry(self, force_refresh: bool = False) -> Optional[str]:
        """Returns the active expiry string (YYYY-MM-DD) for this instrument.

        - Caches for `CACHE_TTL_SECONDS` between calls.
        - On broker failure, returns the last known good value (and logs a
          one-line warning, not a stack trace) instead of raising.
        - `force_refresh=True` bypasses the cache -- used by the explicit
          re-resolve path when the cached expiry is suddenly missing from
          the option-chain response (i.e. it just rolled).
        """
        now_ts = datetime.now(IST).timestamp()
        with self._lock:
            age = now_ts - self._last_check_ts
            cache_fresh = (
                not force_refresh
                and self._active_expiry
                and age < CACHE_TTL_SECONDS
            )
            if cache_fresh:
                return self._active_expiry

            try:
                live = _fetch_available_expiries(self.instrument_key)
            except ApiException as exc:
                # Upstox returned an error. Keep the last known good expiry
                # and try again next call -- the bot must NOT crash on a
                # transient broker issue.
                if self._active_expiry:
                    logger.warning(
                        "[%s] Broker expiry lookup failed (%s); keeping last known expiry=%s.",
                        self.symbol, _short_exc(exc), self._active_expiry,
                    )
                    # Push the cache forward so we don't retry every call --
                    # but use a SHORTER window so we recover quickly once
                    # the broker is back.
                    self._last_check_ts = now_ts - (CACHE_TTL_SECONDS - 60)
                    return self._active_expiry
                logger.error("[%s] Broker expiry lookup failed and no cached expiry available: %s",
                             self.symbol, _short_exc(exc))
                return None
            except Exception as exc:  # noqa: BLE001 -- last-resort safety net
                if self._active_expiry:
                    logger.warning(
                        "[%s] Expiry lookup unexpected error (%s); keeping last known expiry=%s.",
                        self.symbol, _short_exc(exc), self._active_expiry,
                    )
                    self._last_check_ts = now_ts - (CACHE_TTL_SECONDS - 60)
                    return self._active_expiry
                logger.error("[%s] Expiry lookup failed with no fallback available: %s",
                             self.symbol, _short_exc(exc))
                return None

            chosen = self._pick_best(live)
            if chosen is None:
                # Broker returned a list but nothing is in the future.
                # Keep the last known good value if we have one; otherwise
                # this instrument will be skipped this cycle.
                if self._active_expiry:
                    logger.warning(
                        "[%s] Broker listed no future expiries; keeping last known expiry=%s.",
                        self.symbol, self._active_expiry,
                    )
                    self._last_check_ts = now_ts - (CACHE_TTL_SECONDS - 60)
                    return self._active_expiry
                logger.error("[%s] Broker returned no future expiries and no cached fallback exists.",
                             self.symbol)
                return None

            rolled = self._active_expiry and self._active_expiry != chosen
            self._active_expiry = chosen
            self._last_check_ts = now_ts

            # Log ONLY when the value changes (or first time) to avoid
            # spamming the live console on every candle close.
            if self._last_logged != chosen:
                if self._last_logged is None:
                    print(f"[{self.symbol}] Active expiry: {chosen}")
                else:
                    print(f"[{self.symbol}] Active expiry rolled: "
                          f"{self._last_logged} -> {chosen}")
                logger.info("[%s] Active expiry resolved to %s (configured=%s, live=%s)",
                            self.symbol, chosen, self.configured_expiry, live[:6])
                self._last_logged = chosen
            elif rolled:
                # Logged the change above; nothing else to do.
                pass

            return chosen

    def invalidate(self) -> None:
        """Force the next get_active_expiry() call to re-fetch from the
        broker. Called by the pipeline when an option-chain request comes
        back empty/no-data -- the most likely cause is that the cached
        expiry just expired mid-session."""
        with self._lock:
            self._last_check_ts = 0.0


def _short_exc(exc) -> str:
    """One-line summary of an exception for log lines (no stack trace)."""
    s = str(exc).strip().splitlines()
    return s[0][:200] if s else exc.__class__.__name__
