"""
Local non-secret settings storage for the trading bot.

Broker and Gemini credentials are deliberately NOT stored here. They live in
secure_credentials.py and are consumed by server-side code only. This module
continues to manage ordinary bot settings and ntfy configuration in .env.
"""

import os
import re
from pathlib import Path

from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent / ".env"

# Every credential this app manages via the Settings UI.
SCALP_MODE_KEY = "SCALP_MODE_ENABLED"

# Credentials are intentionally not stored in .env or managed by the frontend.
# They live in secure_credentials.py and are imported by server-side code only.
ALL_KEYS = [SCALP_MODE_KEY]

# ----------------------------------------------------------------------------
# ntfy.sh push notifications -- credentials/config, same .env mechanism as
# everything else on the Settings page.
# ----------------------------------------------------------------------------
NTFY_KEYS = {
    "enabled":       "NTFY_ENABLED",
    "server":        "NTFY_SERVER",
    "topic":         "NTFY_TOPIC",
    "auth_token":    "NTFY_AUTH_TOKEN",       # optional, only for private/protected topics
    "notify_entry":  "NTFY_NOTIFY_ENTRY",     # BUY/SELL order filled
    "notify_exit":   "NTFY_NOTIFY_EXIT",      # position closed (target/SL/time exit)
    "notify_reject": "NTFY_NOTIFY_REJECT",    # signal rejected by risk management
    "notify_halt":   "NTFY_NOTIFY_HALT",      # daily loss limit / max trades / consecutive losses halt
}
ALL_KEYS += list(NTFY_KEYS.values())

NTFY_DEFAULTS = {
    "enabled":       False,
    "server":        "https://ntfy.sh",
    "topic":         "",
    "auth_token":    "",
    "notify_entry":  True,
    "notify_exit":   True,
    "notify_reject": False,
    "notify_halt":   True,
}

# ----------------------------------------------------------------------------
# Sideways Scalping strategy toggle + parameters (persisted to .env just like
# SCALP_MODE_KEY above). These keys are read by config.py at import time, so
# a value saved here takes effect on the NEXT bot start (same as scalp mode).
# ----------------------------------------------------------------------------
SIDEWAYS_SCALPING_KEYS = {
    "enabled":                       "SIDEWAYS_SCALPING_ENABLED",
    "adx_length":                    "SIDEWAYS_SCALPING_ADX_LENGTH",
    "adx_threshold":                 "SIDEWAYS_SCALPING_ADX_THRESHOLD",
    "vwap_distance":                 "SIDEWAYS_SCALPING_VWAP_DISTANCE",
    "rsi_length":                    "SIDEWAYS_SCALPING_RSI_LENGTH",
    "rsi_buy_level":                 "SIDEWAYS_SCALPING_RSI_BUY_LEVEL",
    "rsi_sell_level":                "SIDEWAYS_SCALPING_RSI_SELL_LEVEL",
    # Risk Management
    "max_trades_per_day":            "SIDEWAYS_SCALPING_MAX_TRADES_PER_DAY",
    "daily_loss_limit":              "SIDEWAYS_SCALPING_DAILY_LOSS_LIMIT",
}
ALL_KEYS += list(SIDEWAYS_SCALPING_KEYS.values())

# Default values shown in the Settings UI when nothing is saved yet.
SIDEWAYS_SCALPING_DEFAULTS = {
    "enabled":                       True,
    "adx_length":                    14,
    "adx_threshold":                 20.0,
    "vwap_distance":                 10.0,
    "rsi_length":                    14,
    "rsi_buy_level":                 35.0,
    "rsi_sell_level":                65.0,
    # Risk Management
    "max_trades_per_day":            0,   # 0 = unlimited trade count
    "daily_loss_limit":              0.0,   # 0 = use the global MAX_DAILY_LOSS_PCT
}


def _ensure_env_file() -> None:
    """Create an empty .env file if one doesn't exist yet."""
    if not ENV_PATH.exists():
        ENV_PATH.touch()


# ============================================================
# Windows / OneDrive-safe .env writers
# ============================================================
# python-dotenv's set_key() does an atomic file replace (os.replace),
# which fails with PermissionError on Windows when OneDrive has a sync
# lock on the .env file (or when antivirus is scanning it). This is the
# root cause of the crash users see when saving settings while the .env
# lives inside an OneDrive-synced folder.
#
# These helpers read the existing .env, update the requested key(s) in
# memory, and write back with a regular open(..., "w") (truncate-and-write
# in place) — no os.replace, no atomic swap, no PermissionError. We also
# retry a few times with a tiny sleep to ride out transient locks.
# ============================================================
import time as _time

# Matches: KEY=value   or   KEY="value"   or   KEY='value'   (also export KEY=...)
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _read_env_lines() -> list[str]:
    """Read the .env file as a list of lines (empty list if file is missing/empty)."""
    if not ENV_PATH.exists():
        return []
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            return f.read().splitlines()
    except OSError:
        return []


def _quote_if_needed(value: str) -> str:
    """Quote a value for .env if it contains whitespace, #, or quote chars.
    Otherwise return as-is (simple values don't need quoting)."""
    if value == "":
        return '""'
    if any(c in value for c in (" ", "\t", "#", "'", '"', "\n", "\r")):
        # Use double quotes; escape any embedded double quotes
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _write_env_file(lines: list[str]) -> None:
    """Write the .env file with retries to ride out transient Windows/OneDrive locks."""
    content = "\n".join(lines)
    if not content.endswith("\n"):
        content += "\n"
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            with open(ENV_PATH, "w", encoding="utf-8") as f:
                f.write(content)
            return
        except (PermissionError, OSError) as e:
            last_err = e
            _time.sleep(0.15 * (attempt + 1))  # 150ms, 300ms, 450ms, 600ms, 750ms
    # If we get here, all retries failed. Re-raise with a clearer message.
    raise PermissionError(
        f"Could not write to {ENV_PATH} after 5 retries. The file may be locked by "
        f"OneDrive sync, antivirus, or another process. Original error: {last_err}"
    )


def _set_env_key(key: str, value: str) -> None:
    """Set a single key in the .env file (Windows/OneDrive-safe).
    Updates the key in place if it exists, appends otherwise."""
    _ensure_env_file()
    lines = _read_env_lines()
    new_line = f"{key}={_quote_if_needed(value)}"
    found = False
    for i, line in enumerate(lines):
        m = _ENV_LINE_RE.match(line)
        if m and m.group(1) == key:
            lines[i] = new_line
            found = True
            break
    if not found:
        # Append a blank line separator if the file isn't empty and doesn't end with one
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.append(new_line)
    _write_env_file(lines)


def _unset_env_key(key: str) -> None:
    """Remove a single key from the .env file (Windows/OneDrive-safe)."""
    if not ENV_PATH.exists():
        return
    lines = _read_env_lines()
    new_lines = [line for line in lines
                 if not (m := _ENV_LINE_RE.match(line)) or m.group(1) != key]
    if len(new_lines) == len(lines):
        return  # nothing to remove
    _write_env_file(new_lines)


def load_credentials() -> dict:
    """
    Load current credentials from the .env file into os.environ and return
    them. Call this once at app startup (config.py does this automatically).
    """
    _ensure_env_file()
    load_dotenv(dotenv_path=ENV_PATH, override=True)
    return {key: os.environ.get(key, "") for key in ALL_KEYS}


def save_credentials(**kwargs) -> None:
    """
    Persist one or more credentials to the .env file and update the current
    process's environment immediately so no restart is needed.

    Credential keys are intentionally not accepted here; use secure_credentials.py.
    Keys not passed are left untouched. Passing "" for a key clears it.
    Only keys in ALL_KEYS are accepted -- everything else is silently ignored
    (prevents accidentally writing arbitrary env vars from a bad call site).
    """
    _ensure_env_file()

    for key, value in kwargs.items():
        if key not in ALL_KEYS:
            continue
        value = (value or "").strip()
        if value:
            _set_env_key(key, value)
            os.environ[key] = value
        else:
            _unset_env_key(key)
            os.environ.pop(key, None)


def is_scalp_mode_enabled() -> bool:
    """Read the current scalp-mode flag straight from .env (always fresh, no caching)."""
    load_dotenv(dotenv_path=ENV_PATH, override=True)
    return os.environ.get(SCALP_MODE_KEY, "false").strip().lower() == "true"


def save_scalp_mode(enabled: bool) -> None:
    """Persist the scalp-mode toggle. Takes effect on the NEXT bot start
    (config.py reads it once at import time), so a running bot must be
    restarted for a change to apply."""
    _ensure_env_file()
    _set_env_key(SCALP_MODE_KEY, "true" if enabled else "false")
    os.environ[SCALP_MODE_KEY] = "true" if enabled else "false"


def mask(value: str) -> str:
    """Return a masked preview of a secret, e.g. 'eyJhbGciOi...9Qw' -> 'eyJh••••••••9Qw'."""
    if not value:
        return ""
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}{'•' * 8}{value[-4:]}"


# ============================================================
# Sideways Scalping — load/save helpers
# ============================================================
def _to_str(value) -> str:
    """Stringify any Python value the way .env expects it stored."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def load_sideways_scalping() -> dict:
    """Return the current Sideways Scalping params as a dict (with sensible
    defaults if nothing is saved yet). Reads live from .env every call so the
    Settings UI always shows fresh values."""
    load_dotenv(dotenv_path=ENV_PATH, override=True)
    out = dict(SIDEWAYS_SCALPING_DEFAULTS)
    for field, env_key in SIDEWAYS_SCALPING_KEYS.items():
        raw = os.environ.get(env_key)
        if raw is None or raw == "":
            continue
        default = SIDEWAYS_SCALPING_DEFAULTS[field]
        try:
            if isinstance(default, bool):
                out[field] = raw.strip().lower() == "true"
            elif isinstance(default, int):
                out[field] = int(raw)
            elif isinstance(default, float):
                out[field] = float(raw)
            else:
                out[field] = raw
        except (TypeError, ValueError):
            # Keep the default if the saved value is malformed somehow.
            out[field] = default
    return out


def save_sideways_scalping(**kwargs) -> None:
    """Persist one or more Sideways Scalping params to .env. Only fields in
    SIDEWAYS_SCALPING_KEYS are accepted; anything else is silently ignored.
    Takes effect on the NEXT bot start (config.py reads these at import)."""
    _ensure_env_file()
    for field, value in kwargs.items():
        env_key = SIDEWAYS_SCALPING_KEYS.get(field)
        if env_key is None:
            continue
        sval = _to_str(value)
        _set_env_key(env_key, sval)
        os.environ[env_key] = sval


def is_sideways_scalping_enabled() -> bool:
    """Read just the ON/OFF flag (for the Bot Control status display)."""
    return load_sideways_scalping()["enabled"]


# ============================================================
# Global Risk Management — editable from the dashboard's Settings tab
# ============================================================
# These used to be hardcoded constants in config.py only. They now live here
# (persisted to .env, same mechanism as everything else on this page) so a
# value the user sets/changes in the DASHBOARD is what risk_management.py
# actually uses — NOT whatever is hardcoded in config.py. config.py's values
# are kept only as the fallback default shown the first time the panel loads
# / before the user has ever saved anything from the UI.
RISK_MANAGEMENT_KEYS = {
    "max_risk_per_trade_pct":    "RISK_MAX_RISK_PER_TRADE_PCT",
    "scalp_risk_per_trade_pct":  "RISK_SCALP_RISK_PER_TRADE_PCT",
    "max_loss_per_trade_rupees": "RISK_MAX_LOSS_PER_TRADE_RUPEES",
    "min_reward_risk_ratio":     "RISK_MIN_REWARD_RISK_RATIO",
    "max_daily_loss_pct":        "RISK_MAX_DAILY_LOSS_PCT",
    "max_trades_per_day":        "RISK_MAX_TRADES_PER_DAY",
    "enforce_risk_pct_cap":      "RISK_ENFORCE_RISK_PCT_CAP",
    # ---- Scalp-mode-specific overrides. Previously max_loss_per_trade_rupees,
    # min_reward_risk_ratio and max_daily_loss_pct were SHARED between normal
    # and scalp mode (only the risk-% and trades/day fields had a separate
    # scalp version). These give scalp mode its own dashboard-editable values
    # for those three too, same pattern as scalp_risk_per_trade_pct above.
    "scalp_max_loss_per_trade_rupees": "RISK_SCALP_MAX_LOSS_PER_TRADE_RUPEES",
    "scalp_min_reward_risk_ratio":     "RISK_SCALP_MIN_REWARD_RISK_RATIO",
    "scalp_max_daily_loss_pct":        "RISK_SCALP_MAX_DAILY_LOSS_PCT",
    "scalp_max_trades_per_day":        "RISK_SCALP_MAX_TRADES_PER_DAY",
    # ---- Today's fixed-rupee target / max-loss. Unlike max_daily_loss_pct
    # above (which only BLOCKS NEW trades once hit, bot keeps running), these
    # two — once either is reached by today's realized P&L — turn the bot
    # process itself OFF (see risk_management.check_daily_target_or_loss_hit
    # + bot_process_manager.self_terminate). 0 = disabled (default; existing
    # behaviour unchanged until the user sets one from the dashboard).
    "daily_target_amount":             "RISK_DAILY_TARGET_AMOUNT",
    "daily_max_loss_amount":           "RISK_DAILY_MAX_LOSS_AMOUNT",
}
ALL_KEYS += list(RISK_MANAGEMENT_KEYS.values())

# Fallback values -- mirror config.py's original hardcoded constants. Only
# used until the user saves their own values from the dashboard.
RISK_MANAGEMENT_DEFAULTS = {
    "max_risk_per_trade_pct":    2.4,
    "scalp_risk_per_trade_pct":  2.4,
    "max_loss_per_trade_rupees": 600.0,
    "min_reward_risk_ratio":     1.5,
    "max_daily_loss_pct":        1.0,
    "max_trades_per_day":        3,
    "enforce_risk_pct_cap":      False,
    # Scalp-mode defaults mirror config.py's SCALP_MAX_TRADES_PER_DAY (10) and
    # otherwise start equal to the normal-mode value, so nothing changes in
    # behaviour until the user actually edits a scalp-specific field.
    "scalp_max_loss_per_trade_rupees": 600.0,
    "scalp_min_reward_risk_ratio":     1.5,
    "scalp_max_daily_loss_pct":        1.0,
    "scalp_max_trades_per_day":        0,   # 0 = unlimited trade count
    # 0 = disabled -- bot never auto-stops on P&L until the user sets a
    # nonzero value for one or both of these.
    "daily_target_amount":             0.0,
    "daily_max_loss_amount":           0.0,
}


def load_risk_management() -> dict:
    """Return the current Global Risk Management params as a dict. Reads live
    from .env EVERY call (no caching) so a value saved from the dashboard is
    picked up by the very next trade evaluation -- no bot restart needed.
    Falls back to RISK_MANAGEMENT_DEFAULTS for any field never saved yet."""
    load_dotenv(dotenv_path=ENV_PATH, override=True)
    out = dict(RISK_MANAGEMENT_DEFAULTS)
    for field, env_key in RISK_MANAGEMENT_KEYS.items():
        raw = os.environ.get(env_key)
        if raw is None or raw == "":
            continue
        default = RISK_MANAGEMENT_DEFAULTS[field]
        try:
            if isinstance(default, bool):
                out[field] = raw.strip().lower() == "true"
            elif isinstance(default, int):
                out[field] = int(raw)
            elif isinstance(default, float):
                out[field] = float(raw)
            else:
                out[field] = raw
        except (TypeError, ValueError):
            # Keep the default if the saved value is malformed somehow.
            out[field] = default
    return out


def save_risk_management(**kwargs) -> None:
    """Persist one or more Global Risk Management params to .env, and update
    the running process's environment immediately -- takes effect on the
    very next trade evaluation, no restart required. Only fields in
    RISK_MANAGEMENT_KEYS are accepted; anything else is silently ignored."""
    _ensure_env_file()
    for field, value in kwargs.items():
        env_key = RISK_MANAGEMENT_KEYS.get(field)
        if env_key is None:
            continue
        sval = _to_str(value)
        _set_env_key(env_key, sval)
        os.environ[env_key] = sval


# ============================================================
# ntfy.sh push notifications — load/save helpers
# ============================================================
def load_ntfy_settings() -> dict:
    """Return the current ntfy config as a dict (server, topic, auth token,
    per-event toggles). Reads live from .env every call, same pattern as
    load_risk_management -- no caching, no restart needed."""
    load_dotenv(dotenv_path=ENV_PATH, override=True)
    out = dict(NTFY_DEFAULTS)
    for field, env_key in NTFY_KEYS.items():
        raw = os.environ.get(env_key)
        if raw is None or raw == "":
            continue
        default = NTFY_DEFAULTS[field]
        if isinstance(default, bool):
            out[field] = raw.strip().lower() == "true"
        else:
            out[field] = raw
    return out


def save_ntfy_settings(**kwargs) -> None:
    """Persist one or more ntfy settings to .env. Only fields in NTFY_KEYS
    are accepted; anything else is silently ignored. Takes effect immediately
    -- the next notification call reads fresh from .env."""
    _ensure_env_file()
    for field, value in kwargs.items():
        env_key = NTFY_KEYS.get(field)
        if env_key is None:
            continue
        sval = _to_str(value)
        _set_env_key(env_key, sval)
        os.environ[env_key] = sval
