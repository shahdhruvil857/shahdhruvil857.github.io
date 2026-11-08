"""Reliable Upstox token lifecycle using the official TOTP + PIN endpoint.

Upstox currently documents POST /v2/totp-login/authorization/token for
non-interactive TOTP+PIN token generation.  This module deliberately keeps the
access token in process memory and never writes credentials or tokens to logs.
"""

import base64
import functools
import logging
import os
import threading
import time
from datetime import datetime, time as dt_time
from urllib.parse import parse_qs, urlparse

import requests

from config import IST
from secure_credentials import UPSTOX_API_KEY, UPSTOX_PIN, UPSTOX_TOTP_SECRET

logger = logging.getLogger(__name__)

PROFILE_URL = "https://api.upstox.com/v2/user/profile"
TOTP_TOKEN_URL = "https://api.upstox.com/v2/totp-login/authorization/token"
AUTO_REFRESH_TIME = dt_time(8, 0)
_REFRESH_LOCK = threading.Lock()


class TokenExpiredError(RuntimeError):
    """Raised when an Upstox token cannot be generated or validated."""


class UpstoxAuthenticationError(TokenExpiredError):
    """Raised with a safe, actionable description of the Upstox API error."""


_last_auth_error = ""


def get_last_auth_error() -> str:
    return _last_auth_error


def _set_auth_error(message: str) -> None:
    global _last_auth_error
    _last_auth_error = str(message)


# Shared token cache so separate processes (AI Trader bot + Telegram bridge)
# reuse ONE daily Upstox token instead of each generating its own.
_TOKEN_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".upstox_token_cache.json")


def _save_token_cache(token: str) -> None:
    try:
        import json
        tmp = _TOKEN_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"date": datetime.now(IST).date().isoformat(), "token": token}, f)
        os.replace(tmp, _TOKEN_CACHE_FILE)
    except Exception as exc:
        logger.warning("Could not write shared Upstox token cache: %s", exc)


def _load_token_cache() -> str:
    try:
        import json
        with open(_TOKEN_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        if data.get("date") == datetime.now(IST).date().isoformat():
            return str(data.get("token") or "")
    except Exception:
        pass
    return ""


def _current_token() -> str:
    token = os.environ.get("UPSTOX_ACCESS_TOKEN", "")
    if not token:
        token = _load_token_cache()
        if token:
            os.environ["UPSTOX_ACCESS_TOKEN"] = token
    return token


def _normalise_totp_secret(value: str) -> str:
    """Accept a raw Base32 seed or an otpauth:// provisioning URI."""
    value = (value or "").strip()
    if value.lower().startswith("otpauth://"):
        try:
            parsed = urlparse(value)
            secret = parse_qs(parsed.query).get("secret", [""])[0]
            value = secret.strip()
        except Exception:
            pass
    # Users sometimes paste the seed with spaces or hyphens from the setup page.
    value = value.replace(" ", "").replace("-", "").upper()
    return value


def _validate_local_credentials() -> tuple[str, str, str]:
    api_key = (UPSTOX_API_KEY or "").strip()
    pin = (UPSTOX_PIN or "").strip()
    secret = _normalise_totp_secret(UPSTOX_TOTP_SECRET)

    if not api_key or api_key.startswith("PASTE_YOUR_"):
        raise UpstoxAuthenticationError("UPSTOX_API_KEY is missing in secure_credentials.py.")
    if not pin or pin.startswith("PASTE_YOUR_") or not pin.isdigit() or len(pin) != 6:
        raise UpstoxAuthenticationError("UPSTOX_PIN must be the 6-digit Upstox PIN, not the API secret.")
    if not secret or secret.startswith("PASTE_YOUR_"):
        raise UpstoxAuthenticationError(
            "UPSTOX_TOTP_SECRET is missing. Enter the TOTP Base32 secret/seed from your Upstox TOTP setup; "
            "do not enter the 6-digit current TOTP code and do not enter the API secret."
        )
    try:
        # Validate that the value is actually plausible Base32 before calling Upstox.
        padded = secret + "=" * ((8 - len(secret) % 8) % 8)
        base64.b32decode(padded, casefold=True)
    except Exception as exc:
        raise UpstoxAuthenticationError(
            "UPSTOX_TOTP_SECRET is not a valid Base32 TOTP seed. Paste the TOTP secret/seed (or otpauth URI), "
            "not the 6-digit TOTP code."
        ) from exc
    return api_key, pin, secret


def validate_token(timeout: int = 8) -> bool:
    token = _current_token()
    if not token:
        return False
    try:
        resp = requests.get(
            PROFILE_URL,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=timeout,
        )
        if resp.status_code == 200:
            return True
        if resp.status_code in (401, 403):
            logger.warning("Stored Upstox access token is not accepted (HTTP %s).", resp.status_code)
        else:
            logger.warning("Upstox profile validation returned HTTP %s.", resp.status_code)
        return False
    except requests.RequestException as exc:
        logger.warning("Upstox token validation request could not complete: %s", exc)
        return False


def _safe_upstox_error(resp: requests.Response) -> str:
    """Extract only non-secret error fields returned by Upstox."""
    try:
        payload = resp.json() or {}
    except ValueError:
        payload = {}
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errors, list) and errors:
        first = errors[0] if isinstance(errors[0], dict) else {}
        code = first.get("errorCode") or first.get("error_code") or ""
        message = first.get("message") or ""
        if code and message:
            return f"{code}: {message}"
        if message:
            return str(message)
    if isinstance(payload, dict):
        message = payload.get("message")
        if message:
            return str(message)
    text = (resp.text or "").strip()
    return text[:300] if text else f"HTTP {resp.status_code}"


def auto_refresh_token_with_totp() -> str | None:
    """Generate a fresh Upstox access token using the saved TOTP seed + PIN."""
    try:
        api_key, pin, secret = _validate_local_credentials()
    except UpstoxAuthenticationError as exc:
        _set_auth_error(str(exc))
        logger.error("%s", exc)
        return None

    with _REFRESH_LOCK:
        try:
            import pyotp
            totp = pyotp.TOTP(secret).now()
            resp = requests.post(
                TOTP_TOKEN_URL,
                headers={
                    "accept": "application/json",
                    "Content-Type": "application/json",
                    "x-api-key": api_key,
                },
                json={"totp": totp, "pin": pin},
                timeout=15,
            )
            if not resp.ok:
                reason = _safe_upstox_error(resp)
                _set_auth_error(f"Upstox TOTP login rejected the credentials (HTTP {resp.status_code}): {reason}")
                logger.error("%s", _last_auth_error)
                return None

            try:
                data = resp.json() or {}
            except ValueError:
                _set_auth_error("Upstox TOTP endpoint returned a non-JSON response.")
                logger.error("%s", _last_auth_error)
                return None

            token = data.get("access_token") or (data.get("data") or {}).get("access_token")
            if not token:
                reason = _safe_upstox_error(resp)
                _set_auth_error(f"Upstox TOTP response did not contain access_token: {reason}")
                logger.error("%s", _last_auth_error)
                return None

            os.environ["UPSTOX_ACCESS_TOKEN"] = token
            _save_token_cache(token)
            _set_auth_error("")
            logger.info(
                "Upstox access token regenerated automatically at %s IST.",
                datetime.now(IST).strftime("%H:%M:%S"),
            )
            return token
        except requests.RequestException as exc:
            _set_auth_error(f"Could not reach Upstox TOTP endpoint: {exc}")
            logger.error("%s", _last_auth_error)
            return None
        except Exception as exc:
            _set_auth_error(f"Automatic Upstox TOTP token refresh failed: {exc}")
            logger.error("%s", _last_auth_error)
            return None


def start_daily_token_refresh_scheduler():
    """Refresh once per IST day at 08:00; if started after 08:00, refresh now."""
    def worker():
        refreshed_date = None
        while True:
            now = datetime.now(IST)
            today = now.date().isoformat()
            if refreshed_date != today and now.time() >= AUTO_REFRESH_TIME:
                if auto_refresh_token_with_totp():
                    refreshed_date = today
            time.sleep(20)

    t = threading.Thread(target=worker, daemon=True, name="upstox-daily-token-refresh")
    t.start()
    return t


def ensure_token(force: bool = False) -> str:
    """Return a working token, generating it automatically when necessary."""
    if not force and validate_token():
        return _current_token()

    # Another process (bot or Telegram bridge) may already have refreshed
    # today's token -- try the shared cache before generating a new one.
    if not force:
        cached = _load_token_cache()
        if cached and cached != os.environ.get("UPSTOX_ACCESS_TOKEN", ""):
            os.environ["UPSTOX_ACCESS_TOKEN"] = cached
            if validate_token():
                return cached

    logger.warning("Upstox access token is missing/expired -- generating automatically.")
    new_token = auto_refresh_token_with_totp()
    if new_token:
        return new_token

    detail = get_last_auth_error() or "Unknown authentication error."
    raise TokenExpiredError(detail)


def with_token_retry(func):
    """Refresh once after a 401 and retry the Upstox call once."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        from upstox_client.rest import ApiException
        try:
            return func(*args, **kwargs)
        except ApiException as exc:
            if exc.status != 401:
                raise
            logger.warning("%s got 401 -- refreshing Upstox token and retrying once.", func.__name__)
            ensure_token(force=True)
            return func(*args, **kwargs)
    return wrapper
