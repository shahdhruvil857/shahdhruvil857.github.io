"""
Fetches the current lot size for an index from Upstox's option contracts API,
so lot sizes are never hardcoded and always reflect the latest NSE/BSE circular.

Lot sizes don't change intraday, so results are cached in memory for the
process's lifetime (re-running the bot picks up any exchange revision).
"""

import logging
import os
from typing import Optional

import upstox_client
from upstox_client.rest import ApiException

from token_manager import ensure_token, TokenExpiredError

logger = logging.getLogger(__name__)

_lot_size_cache: dict[str, int] = {}


def _fetch_lot_size_once(instrument_key: str):
    access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
    configuration = upstox_client.Configuration()
    configuration.access_token = access_token
    api_instance = upstox_client.OptionsApi(upstox_client.ApiClient(configuration))
    return api_instance.get_option_contracts(instrument_key)


def get_lot_size(instrument_key: str) -> Optional[int]:
    """
    Returns the current lot size for an index instrument (e.g. "NSE_INDEX|Nifty 50"),
    fetched live from Upstox's option contracts endpoint.

    Returns None if the lookup fails — callers must handle this (e.g. fall back
    to a config default, or refuse to size the trade rather than guess).

    A 401 (expired UPSTOX_ACCESS_TOKEN -- the root cause of the "Lot size
    fetch failed ... (401) Unauthorized" errors) is refreshed and retried
    once automatically before giving up. See token_manager.py.
    """
    if instrument_key in _lot_size_cache:
        return _lot_size_cache[instrument_key]

    try:
        response = _fetch_lot_size_once(instrument_key)
    except ApiException as exc:
        if exc.status == 401:
            logger.warning("Lot size fetch got 401 for %s -- refreshing token and retrying once.", instrument_key)
            try:
                ensure_token(force=True)
                response = _fetch_lot_size_once(instrument_key)
            except (ApiException, TokenExpiredError) as retry_exc:
                logger.error("Lot size fetch still failing for %s after token refresh: %s", instrument_key, retry_exc)
                return None
        else:
            logger.error("Lot size fetch failed for %s: %s", instrument_key, exc)
            return None

    if not response.data:
        logger.error("Lot size fetch: no contracts returned for %s", instrument_key)
        return None

    lot_size = response.data[0].lot_size
    _lot_size_cache[instrument_key] = lot_size
    logger.info("Lot size for %s resolved to %d", instrument_key, lot_size)
    return lot_size


def clear_cache() -> None:
    """Call this at the start of a new trading day to force a fresh fetch,
    in case the exchange revised lot sizes overnight/on expiry day."""
    _lot_size_cache.clear()
