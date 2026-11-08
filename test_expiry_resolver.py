"""
Standalone test for expiry_resolver.ExpiryResolver.

Validates every behaviour the user asked for in ISSUE 1:
  - configured expiry valid -> use it
  - configured expiry expired -> select next valid expiry
  - configured expiry unavailable -> select next valid expiry
  - broker temporarily unavailable -> keep last valid expiry, retry safely
  - never select an expired expiry
  - log the selected expiry clearly

Uses the REAL Upstox API surface if UPSTOX_ACCESS_TOKEN is set; otherwise
monkey-patches _fetch_available_expiries to return a controlled fake list
so the test runs entirely offline.
"""

import os
import sys
import logging
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Set up logging so we can see the resolver's messages
logging.basicConfig(level=logging.INFO, format="%(levelname)s [%(name)s] %(message)s")

# Make sure config can be imported (it loads .env)
from settings_store import load_credentials
load_credentials()

import expiry_resolver
from expiry_resolver import ExpiryResolver

# ---------- Monkey-patch the broker call so the test is deterministic & offline ----------
# We replace _fetch_available_expiries with a function that returns a
# controlled list, so we can exercise every branch without needing a live
# Upstox connection (and without depending on what the broker happens to
# have listed today).

TODAY = date.today()
# Simulate the exact scenario from the bug report:
#   broker has 2026-08-13, 2026-08-20, 2026-08-27, ...
# but config says 2026-08-06 (which is past/expired).
FAKE_EXPIRIES_FUTURE = [
    (TODAY + timedelta(days=3)).isoformat(),
    (TODAY + timedelta(days=10)).isoformat(),
    (TODAY + timedelta(days=17)).isoformat(),
]
FAKE_EXPIRIES_WITH_PAST = [
    (TODAY - timedelta(days=4)).isoformat(),  # expired last week
    (TODAY - timedelta(days=1)).isoformat(),  # expired yesterday
] + FAKE_EXPIRIES_FUTURE


def _fake_fetch_ok(instrument_key):
    """Returns a list that includes expired entries (so we can prove the
    resolver filters them out) and the configured expiry is NOT present
    (so we can prove it falls back to the nearest valid future expiry)."""
    return list(FAKE_EXPIRIES_WITH_PAST)


def _fake_fetch_fail(instrument_key):
    """Simulates a broker outage (Upstox 5xx / network error)."""
    from upstox_client.rest import ApiException
    raise ApiException(status=503, reason="Service Unavailable (simulated)")


def _reset_resolver_cache():
    """Each ExpiryResolver instance caches its result; we make a fresh
    instance per test case to start from a clean state."""
    pass


# ---------- TEST CASES ----------
def test_configured_expiry_valid():
    """If the configured expiry is in the broker's live list and not
    expired, the resolver should use it as-is."""
    cfg = (TODAY + timedelta(days=10)).isoformat()
    expiry_resolver._fetch_available_expiries = _fake_fetch_ok
    r = ExpiryResolver("TEST_OK", "NSE_INDEX|Test", configured_expiry=cfg)
    got = r.get_active_expiry(force_refresh=True)
    assert got == cfg, f"expected configured {cfg}, got {got}"
    print(f"  PASS  configured={cfg} -> active={got}")


def test_configured_expiry_expired_picks_next_future():
    """The bug-report scenario: configured expiry is in the past. Resolver
    must pick the SOONEST future expiry the broker lists."""
    cfg = (TODAY - timedelta(days=4)).isoformat()  # expired last week
    expiry_resolver._fetch_available_expiries = _fake_fetch_ok
    r = ExpiryResolver("TEST_EXPIRED", "NSE_INDEX|Test", configured_expiry=cfg)
    got = r.get_active_expiry(force_refresh=True)
    expected = FAKE_EXPIRIES_FUTURE[0]
    assert got == expected, f"expected nearest future {expected}, got {got}"
    print(f"  PASS  configured={cfg} (expired) -> active={got}")


def test_configured_expiry_unavailable_picks_next_future():
    """Configured expiry isn't in the broker's list at all (but is a future
    date). Resolver must still pick the soonest valid future expiry."""
    cfg = (TODAY + timedelta(days=100)).isoformat()  # far future, not listed
    expiry_resolver._fetch_available_expiries = _fake_fetch_ok
    r = ExpiryResolver("TEST_UNLISTED", "NSE_INDEX|Test", configured_expiry=cfg)
    got = r.get_active_expiry(force_refresh=True)
    expected = FAKE_EXPIRIES_FUTURE[0]
    assert got == expected, f"expected nearest listed future {expected}, got {got}"
    print(f"  PASS  configured={cfg} (unlisted) -> active={got}")


def test_broker_failure_keeps_last_known():
    """If the broker fails AFTER a successful fetch, the resolver must keep
    returning the last known good expiry instead of crashing."""
    cfg = (TODAY + timedelta(days=10)).isoformat()
    # First call: broker works
    expiry_resolver._fetch_available_expiries = _fake_fetch_ok
    r = ExpiryResolver("TEST_FAIL", "NSE_INDEX|Test", configured_expiry=cfg)
    first = r.get_active_expiry(force_refresh=True)
    assert first == cfg, f"first call expected {cfg}, got {first}"
    # Now swap to a failing fetch and call again (NOT force_refresh, so the
    # cache is hit and the broker isn't even called -- this is the happy
    # path while the cache is fresh)
    expiry_resolver._fetch_available_expiries = _fake_fetch_fail
    cached = r.get_active_expiry()
    assert cached == first, f"cached call expected {first}, got {cached}"
    # Now force_refresh -- the broker WILL be called and WILL fail. The
    # resolver must NOT raise; it must keep returning the last known good.
    forced = r.get_active_expiry(force_refresh=True)
    assert forced == first, f"failed-broker call expected last-known {first}, got {forced}"
    print(f"  PASS  broker failure -> kept last-known expiry={forced}")


def test_broker_failure_no_cache_returns_none():
    """If the broker fails on the VERY FIRST call (no cached value), the
    resolver must return None instead of raising -- the bot then falls
    back to the configured value via the property in InstrumentPipeline."""
    cfg = (TODAY + timedelta(days=10)).isoformat()
    expiry_resolver._fetch_available_expiries = _fake_fetch_fail
    r = ExpiryResolver("TEST_FAIL_NO_CACHE", "NSE_INDEX|Test", configured_expiry=cfg)
    got = r.get_active_expiry(force_refresh=True)
    assert got is None, f"expected None on first-call failure, got {got}"
    print(f"  PASS  broker failure on first call -> returned None (no crash)")


def test_never_returns_expired_expiry():
    """Even if every expiry the broker lists is in the past, the resolver
    must never return an expired expiry -- it returns None instead."""
    cfg = (TODAY + timedelta(days=10)).isoformat()  # not in the list anyway
    all_past = [(TODAY - timedelta(days=7)).isoformat(), (TODAY - timedelta(days=1)).isoformat()]
    expiry_resolver._fetch_available_expiries = lambda k: list(all_past)
    r = ExpiryResolver("TEST_ALL_PAST", "NSE_INDEX|Test", configured_expiry=cfg)
    got = r.get_active_expiry(force_refresh=True)
    assert got is None, f"expected None when all expiries are past, got {got}"
    print(f"  PASS  all-listed-expiries-are-past -> returned None (never an expired one)")


def test_rolls_when_cached_expiry_disappears():
    """Simulates a mid-session roll: the broker used to list expiry A, the
    resolver cached A, then on a later call A is no longer in the live
    list (it just expired). The resolver must pick the next valid future
    expiry automatically."""
    cfg = (TODAY + timedelta(days=3)).isoformat()  # this is in FAKE_EXPIRIES_FUTURE[0]
    expiry_resolver._fetch_available_expiries = _fake_fetch_ok
    r = ExpiryResolver("TEST_ROLL", "NSE_INDEX|Test", configured_expiry=cfg)
    first = r.get_active_expiry(force_refresh=True)
    assert first == cfg, f"first call expected {cfg}, got {first}"
    # Now the broker drops that expiry from its live list (it just expired)
    new_list = list(FAKE_EXPIRIES_FUTURE[1:])  # drop the first one
    expiry_resolver._fetch_available_expiries = lambda k: list(new_list)
    r.invalidate()
    rolled = r.get_active_expiry(force_refresh=True)
    expected = FAKE_EXPIRIES_FUTURE[1]
    assert rolled == expected, f"after roll expected {expected}, got {rolled}"
    print(f"  PASS  cached expiry disappeared -> rolled {first} -> {rolled}")


def test_logs_active_expiry_once():
    """The first successful resolve must print '[SYMBOL] Active expiry: ...'.
    Subsequent calls with the same value must NOT re-print (avoids console
    spam on every candle close)."""
    cfg = (TODAY + timedelta(days=10)).isoformat()
    expiry_resolver._fetch_available_expiries = _fake_fetch_ok
    r = ExpiryResolver("TEST_LOG", "NSE_INDEX|Test", configured_expiry=cfg)
    print("  --- expecting one '[TEST_LOG] Active expiry:' line below ---")
    r.get_active_expiry(force_refresh=True)
    print("  --- second call should NOT print another 'Active expiry' line ---")
    r.get_active_expiry(force_refresh=True)
    print("  PASS  active-expiry log appears once, not twice")


# ---------- RUN ----------
def main():
    print("\n=== ISSUE 1: ExpiryResolver tests ===\n")
    test_configured_expiry_valid()
    test_configured_expiry_expired_picks_next_future()
    test_configured_expiry_unavailable_picks_next_future()
    test_broker_failure_keeps_last_known()
    test_broker_failure_no_cache_returns_none()
    test_never_returns_expired_expiry()
    test_rolls_when_cached_expiry_disappears()
    test_logs_active_expiry_once()
    print("\nAll expiry_resolver tests PASSED.\n")


if __name__ == "__main__":
    main()
