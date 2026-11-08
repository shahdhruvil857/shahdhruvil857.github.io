"""
Real broker execution via Upstox OrderApiV3.
ONLY called when config.TRADING_MODE == "LIVE". In "PAPER" mode this module
is never touched -- paper_trading.py handles everything in-memory/CSV.

IMPORTANT: This has NOT been tested against a live account by the assistant
that wrote it (no live credentials available in this environment). Before
relying on it with real capital: test with the smallest possible size,
verify fills manually against your Upstox order book, and watch the logs
closely for the first several sessions.

Key distinction that matters for correctness:
- place_order()      -> opens a new position (BUY or SELL to open)
- place_exit_order()  -> closes an existing position (opposite transaction_type)
- cancel_order()      -> cancels a still-PENDING/unfilled order. It does NOT
                          close an already-filled position -- do not use this
                          to "exit a trade".
"""

import logging
import os
import time
import requests

import upstox_client
from upstox_client.rest import ApiException

from config import ORDER_PRODUCT_TYPE
from token_manager import with_token_retry, ensure_token

logger = logging.getLogger(__name__)


def _order_api_v3():
    access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
    configuration = upstox_client.Configuration()
    configuration.access_token = access_token
    return upstox_client.OrderApiV3(upstox_client.ApiClient(configuration))


def _fetch_option_contracts(api_instance, instrument_key: str, expiry: str = None):
    """
    Calls Upstox's `get_option_contracts` endpoint, tolerant of the exact
    keyword argument name for the expiry filter across different installed
    versions of the `upstox-python-sdk` package. requirements.txt pins
    `upstox-python-sdk` with NO version number, so whatever the user has
    installed (or upgrades to later) may expect `expiry_date=` (current),
    `expiry=` (older/alternate builds), or may not support server-side
    expiry filtering via any keyword at all -- any of those previously
    surfaced as a raw
        TypeError: Got an unexpected keyword argument '...' to method get_option_contracts
    straight onto the dashboard (e.g. under Open Positions -> Live Broker
    Quote) instead of being handled. This tries each in turn and, as a last
    resort, fetches ALL contracts for the underlying and filters by expiry
    client-side, so a version mismatch never surfaces as a crash.
    Returns the raw SDK response object (response.data is the contract list).
    """
    if expiry:
        try:
            return api_instance.get_option_contracts(instrument_key, expiry_date=expiry)
        except TypeError as exc:
            if "expiry_date" not in str(exc):
                raise
            logger.warning(
                "get_option_contracts() rejected expiry_date= on this installed SDK "
                "version -- retrying with expiry=."
            )
        try:
            return api_instance.get_option_contracts(instrument_key, expiry=expiry)
        except TypeError as exc:
            if "expiry" not in str(exc):
                raise
            logger.warning(
                "get_option_contracts() doesn't accept any expiry keyword on this "
                "installed SDK version -- fetching all contracts and filtering by "
                "expiry client-side instead."
            )

    response = api_instance.get_option_contracts(instrument_key)
    if expiry and response.data:
        response.data = [c for c in response.data
                          if str(getattr(c, "expiry", ""))[:10] == str(expiry)[:10]]
    return response


@with_token_retry
def find_option_instrument_key(underlying_instrument_key: str, expiry: str, strike: float, option_type: str):
    """
    Resolves the specific option contract's instrument_key + lot_size for a
    given underlying/expiry/strike/type, via Upstox's option contracts API
    (same endpoint already used in expiries.py / lot_size_fetcher.py).
    Returns dict {"instrument_key":..., "lot_size":...} or None if not found.
    """
    access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
    configuration = upstox_client.Configuration()
    configuration.access_token = access_token
    api_instance = upstox_client.OptionsApi(upstox_client.ApiClient(configuration))

    contract_type = "CE" if option_type == "CALL" else "PE"

    try:
        response = _fetch_option_contracts(api_instance, underlying_instrument_key, expiry)
    except ApiException as exc:
        logger.error("find_option_instrument_key failed: %s", exc)
        return None
    except TypeError as exc:
        # Belt-and-braces: _fetch_option_contracts already tries every known
        # keyword-argument name the installed upstox-python-sdk build might
        # expect, but if a future/unknown SDK version rejects all of them,
        # fail soft (log + return None) instead of crashing the dashboard
        # with a raw TypeError like it used to.
        logger.error("find_option_instrument_key: get_option_contracts call incompatible "
                     "with the installed upstox-python-sdk version: %s", exc)
        return None

    for contract in response.data or []:
        if contract.strike_price == strike and contract.instrument_type == contract_type:
            return {"instrument_key": contract.instrument_key, "lot_size": contract.lot_size}

    logger.error("No matching option contract for strike=%s type=%s expiry=%s", strike, option_type, expiry)
    return None


@with_token_retry
def place_order(instrument_key: str, transaction_type: str, quantity: int):
    """
    Places a MARKET order to OPEN a position.
    transaction_type: "BUY" or "SELL"
    quantity: lots * lot_size (total quantity, not lots)

    Returns dict {"order_id": str, "status": str} or None on failure.
    """
    api_instance = _order_api_v3()
    body = upstox_client.PlaceOrderV3Request(
        quantity=quantity,
        product=ORDER_PRODUCT_TYPE,
        validity="DAY",
        price=0,
        tag="trade-bot",
        instrument_token=instrument_key,
        order_type="MARKET",
        transaction_type=transaction_type,
        disclosed_quantity=0,
        trigger_price=0.0,
        is_amo=False,
        slice=False,
    )
    try:
        response = api_instance.place_order(body)
        order_id = response.data.order_id
        logger.info("LIVE order placed: %s %s x%s -> order_id=%s", transaction_type, instrument_key, quantity, order_id)
        return {"order_id": order_id, "status": "PLACED"}
    except ApiException as exc:
        logger.error("LIVE place_order failed: %s", exc)
        return None


def place_exit_order(instrument_key: str, original_transaction_type: str, quantity: int):
    """
    Closes an existing open position by placing the OPPOSITE transaction type
    as a fresh MARKET order. This is the correct way to exit a live position --
    NOT cancel_order (which only cancels unfilled pending orders).
    """
    opposite = "SELL" if original_transaction_type == "BUY" else "BUY"
    return place_order(instrument_key, opposite, quantity)


@with_token_retry
def cancel_order(order_id: str):
    """
    Cancels a still-PENDING/unfilled order. Does NOT close a filled position --
    use place_exit_order() for that instead.
    """
    api_instance = _order_api_v3()
    try:
        response = api_instance.cancel_order(order_id)
        logger.info("Order %s cancelled: %s", order_id, response.status)
        return True
    except ApiException as exc:
        logger.error("cancel_order failed for %s: %s", order_id, exc)
        return False


@with_token_retry
def get_order_status(order_id: str):
    """Returns the current status/fill details for an order_id, or None on failure."""
    access_token = os.environ["UPSTOX_ACCESS_TOKEN"]
    configuration = upstox_client.Configuration()
    configuration.access_token = access_token
    api_instance = upstox_client.OrderApi(upstox_client.ApiClient(configuration))
    try:
        return api_instance.get_order_status(order_id=order_id)
    except ApiException as exc:
        logger.error("get_order_status failed for %s: %s", order_id, exc)
        return None



def _gtt_headers():
    token = os.environ.get("UPSTOX_ACCESS_TOKEN", "")
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }


def _gtt_request(method: str, path: str, *, json_body=None, params=None):
    """Small REST wrapper for Upstox GTT v3.

    We deliberately use REST here instead of relying on a particular installed
    SDK version. Upstox's GTT API returns `gtt_order_ids` (plural), so callers
    must always read the first ID from that list.
    """
    url = f"https://api.upstox.com/v3{path}"
    try:
        response = requests.request(
            method, url, headers=_gtt_headers(), json=json_body,
            params=params, timeout=8,
        )
        if response.status_code == 401:
            logger.warning("GTT API returned 401 -- refreshing Upstox token and retrying once.")
            ensure_token(force=True)
            response = requests.request(
                method, url, headers=_gtt_headers(), json=json_body,
                params=params, timeout=8,
            )
        if not response.ok:
            logger.error("GTT API %s %s failed: HTTP %s body=%s",
                         method, path, response.status_code, response.text[:1000])
            return None
        return response.json()
    except Exception as exc:
        logger.exception("GTT API %s %s failed: %s", method, path, exc)
        return None


def get_available_funds():
    """Free cash available to trade in the LIVE Upstox account (equity segment,
    which funds option buying). Returns float or None if Upstox didn't answer."""
    url = "https://api.upstox.com/v2/user/get-funds-and-margin"
    try:
        r = requests.get(url, headers=_gtt_headers(), params={"segment": "SEC"}, timeout=8)
        if r.status_code == 401:
            ensure_token(force=True)
            r = requests.get(url, headers=_gtt_headers(), params={"segment": "SEC"}, timeout=8)
        if not r.ok:
            logger.error("Funds API failed: HTTP %s body=%s", r.status_code, r.text[:500])
            return None
        data = (r.json() or {}).get("data") or {}
        eq = data.get("equity") or data
        val = eq.get("available_margin")
        return float(val) if val is not None else None
    except Exception as exc:
        logger.exception("Funds API failed: %s", exc)
        return None


def place_gtt_order(
    instrument_key: str,
    transaction_type: str,
    quantity: int,
    entry_price: float,
    stop_loss: float = None,
    target_price: float = None,
    entry_trigger_type: str = "IMMEDIATE",
):
    """Place a LIVE Upstox MULTIPLE GTT.

    The GTT contains ENTRY + optional TARGET + STOPLOSS.  For a BUY entry,
    TARGET/STOPLOSS are SELL legs; Upstox requires EDIS authorization for
    SELL legs.  The returned ID is the documented `data.gtt_order_ids[0]`.

    Returns:
        {"gtt_order_id": "...", "status": "PLACED", "raw": ...} or None.
    """
    rules = [{
        "strategy": "ENTRY",
        "trigger_type": entry_trigger_type,
        "trigger_price": round(float(entry_price), 2),
        "market_protection": -1,
    }]
    if target_price is not None:
        rules.append({
            "strategy": "TARGET",
            "trigger_type": "IMMEDIATE",
            "trigger_price": round(float(target_price), 2),
            "market_protection": -1,
        })
    if stop_loss is not None:
        rules.append({
            "strategy": "STOPLOSS",
            "trigger_type": "IMMEDIATE",
            "trigger_price": round(float(stop_loss), 2),
            "market_protection": -1,
        })

    payload = {
        "type": "MULTIPLE",
        "quantity": int(quantity),
        "product": ORDER_PRODUCT_TYPE,
        "rules": rules,
        "instrument_token": instrument_key,
        "transaction_type": transaction_type,
    }
    response = _gtt_request("POST", "/order/gtt/place", json_body=payload)
    if not response:
        return None

    ids = ((response.get("data") or {}).get("gtt_order_ids") or [])
    gtt_id = ids[0] if ids else None
    if not gtt_id:
        logger.error("Upstox GTT placement returned success but no gtt_order_ids: %s", response)
        return None

    logger.info(
        "LIVE GTT placed: %s %s x%s entry=%s SL=%s target=%s -> %s",
        transaction_type, instrument_key, quantity, entry_price, stop_loss,
        target_price, gtt_id,
    )
    return {"gtt_order_id": gtt_id, "status": "PLACED", "raw": response}


def get_gtt_order_details(gtt_order_id: str):
    if not gtt_order_id:
        return None
    response = _gtt_request(
        "GET", "/order/gtt", params={"gtt_order_id": gtt_order_id}
    )
    if not response:
        return None
    data = response.get("data") or []
    return data[0] if data else None


def cancel_gtt_order(gtt_order_id: str):
    if not gtt_order_id:
        return False
    response = _gtt_request(
        "DELETE", "/order/gtt/cancel",
        json_body={"gtt_order_id": gtt_order_id},
    )
    ok = bool(response and response.get("status") == "success")
    if ok:
        logger.info("LIVE GTT cancelled: %s", gtt_order_id)
    return ok


def wait_for_gtt_entry(gtt_order_id: str, timeout_seconds: float = 5.0):
    """Confirm an IMMEDIATE GTT entry actually triggered.

    We never create a local open-position record merely because the GTT API
    accepted a request.  The entry rule must reach TRIGGERED/COMPLETED/OPEN
    and expose an exchange order_id.  If it does not, the GTT is cancelled so
    the bot cannot later acquire an unmanaged position.
    """
    deadline = time.monotonic() + timeout_seconds
    last = None
    while time.monotonic() < deadline:
        last = get_gtt_order_details(gtt_order_id)
        if last:
            rules = last.get("rules") or []
            entry = next((r for r in rules if r.get("strategy") == "ENTRY"), None)
            if entry:
                status = str(entry.get("status") or "").upper()
                if status in {"TRIGGERED", "COMPLETED", "OPEN"} and entry.get("order_id"):
                    order = get_order_status(entry.get("order_id"))
                    order_data = getattr(order, "data", None) if order is not None else None
                    order_status = str(
                        getattr(order_data, "status", None)
                        if order_data is not None and not isinstance(order_data, dict)
                        else (order_data or {}).get("status") if isinstance(order_data, dict) else ""
                    ).lower()
                    if order_status == "complete":
                        return {
                            "filled": True,
                            "order_id": entry.get("order_id"),
                            "details": last,
                            "fill_price": (
                                getattr(order_data, "average_price", None)
                                if order_data is not None and not isinstance(order_data, dict)
                                else (order_data or {}).get("average_price")
                            ),
                        }
                    if order_status in {"rejected", "cancelled"}:
                        return {
                            "filled": False, "details": last,
                            "reason": getattr(order_data, "status_message", None)
                            if order_data is not None and not isinstance(order_data, dict)
                            else (order_data or {}).get("status_message") if isinstance(order_data, dict) else order_status,
                        }
                if status in {"FAILED", "CANCELLED", "EXPIRED", "INACTIVE"}:
                    return {"filled": False, "details": last, "reason": entry.get("message") or status}
        time.sleep(0.5)

    # A pending GTT must not be left behind because the strategy has no local
    # position state for it.
    cancel_gtt_order(gtt_order_id)
    return {"filled": False, "details": last, "reason": "GTT entry did not confirm within timeout; cancelled"}


def _fetch_ltp_once(instrument_key: str):
    access_token = os.environ.get("UPSTOX_ACCESS_TOKEN")
    if not access_token:
        logger.warning("get_live_ltp: UPSTOX_ACCESS_TOKEN is not set -- cannot fetch quote for %s.", instrument_key)
        return None

    configuration = upstox_client.Configuration()
    configuration.access_token = access_token
    api_client = upstox_client.ApiClient(configuration)
    api_instance = upstox_client.MarketQuoteApi(api_client)

    response = api_instance.get_full_market_quote(
        symbol=instrument_key,
        api_version="v2",
    )
    data = getattr(response, "data", None)
    if not data:
        return None

    # Upstox returns a dict keyed by instrument_key. Be tolerant of
    # generated-SDK object/dict representations.
    quote = data.get(instrument_key) if isinstance(data, dict) else None
    if quote is None and isinstance(data, dict) and len(data) == 1:
        quote = next(iter(data.values()))

    if quote is None:
        return None

    if isinstance(quote, dict):
        value = quote.get("last_price")
        if value is None:
            value = quote.get("ltp")
    else:
        value = getattr(quote, "last_price", None)
        if value is None:
            value = getattr(quote, "ltp", None)

    return float(value) if value is not None else None


def get_live_ltp(instrument_key: str):
    """
    Return the broker's current last traded price for one instrument.
    This is intentionally a small REST quote helper for the dashboard/live
    P&L display. It does not place or modify orders.
    Returns float or None. A 401 (expired token) is refreshed and retried
    once; any other failure is logged and returns None rather than crashing
    the dashboard.
    """
    if not instrument_key:
        return None

    try:
        return _fetch_ltp_once(instrument_key)
    except ApiException as exc:
        if exc.status == 401:
            logger.warning("get_live_ltp got 401 for %s -- refreshing token and retrying once.", instrument_key)
            try:
                ensure_token(force=True)
                return _fetch_ltp_once(instrument_key)
            except Exception as retry_exc:
                logger.warning("get_live_ltp retry after refresh failed for %s: %s", instrument_key, retry_exc)
                return None
        logger.warning("get_live_ltp failed for %s: %s", instrument_key, exc)
        return None
    except Exception as exc:
        logger.warning("get_live_ltp failed for %s: %s", instrument_key, exc)
        return None
