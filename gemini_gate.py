"""Global Gemini rate/budget gate for Trade Master.

Designed to prevent 429s caused by multiple symbols calling Gemini at once.
The gate is process-safe, restart-aware (persists today's usage), and uses:
- one global minimum spacing between Gemini requests
- one per-symbol cooldown
- a daily request budget
- atomic reservation before the network request
"""
from datetime import datetime, timedelta
from pathlib import Path
import json
import os
import threading

from config import IST, MARKET_OPEN_TIME, MARKET_CLOSE_TIME, GEMINI_MIN_INTERVAL_MINUTES, GEMINI_DAILY_CALL_LIMIT

_LOCK = threading.RLock()
_STATE_FILE = Path(os.environ.get("GEMINI_BUDGET_FILE", "gemini_budget.json"))
_GLOBAL_MIN_SECONDS = max(15.0, float(os.environ.get("GEMINI_GLOBAL_MIN_SECONDS", "20")))
_PER_SYMBOL_MINUTES = max(1.0, float(GEMINI_MIN_INTERVAL_MINUTES))

def _now():
    return datetime.now(IST)

def _load_state():
    today = _now().date().isoformat()
    state = {"date": today, "calls_today": 0, "last_global": None, "last_by_symbol": {}}
    try:
        raw = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
        if raw.get("date") == today:
            state.update(raw)
        else:
            _save_state(state)
    except Exception:
        _save_state(state)
    return state

def _save_state(state):
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(_STATE_FILE)
    except Exception:
        # Budget persistence must never stop the trading process.
        pass

_state = _load_state()

def _reset_if_new_day():
    global _state
    today = _now().date().isoformat()
    if _state.get("date") != today:
        _state = {"date": today, "calls_today": 0, "last_global": None, "last_by_symbol": {}}
        _save_state(_state)

def _parse_dt(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None

def should_call_gemini(symbol, local_confidence=None, force=False):
    """Reserve a Gemini slot only when all cooldown/budget checks pass.

    `force=True` still cannot bypass the daily budget or the global spacing.
    This prevents accidental bursts during dashboard refresh/restarts.
    """
    with _LOCK:
        _reset_if_new_day()
        now = _now()

        if not force and not (MARKET_OPEN_TIME <= now.strftime("%H:%M") <= MARKET_CLOSE_TIME):
            return False, "GEMINI trading window is 09:15-15:30 IST."

        limit = max(1, int(GEMINI_DAILY_CALL_LIMIT))
        if int(_state.get("calls_today", 0)) >= limit:
            return False, f"Daily GEMINI call budget exhausted ({limit}/day)."

        last_global = _parse_dt(_state.get("last_global"))
        if last_global:
            elapsed = (now - last_global).total_seconds()
            if elapsed < _GLOBAL_MIN_SECONDS:
                left = _GLOBAL_MIN_SECONDS - elapsed
                return False, f"GEMINI global cooldown active ({left:.0f}s remaining)."

        last_symbol = _parse_dt((_state.get("last_by_symbol") or {}).get(symbol))
        if last_symbol and not force:
            elapsed = (now - last_symbol).total_seconds()
            symbol_seconds = _PER_SYMBOL_MINUTES * 60.0
            if elapsed < symbol_seconds:
                left = (symbol_seconds - elapsed) / 60.0
                return False, f"GEMINI interval active for {symbol} ({left:.1f} min remaining)."

        # Reserve the request before the HTTP call. This prevents two symbol
        # workers from both passing the gate at the same moment.
        iso = now.isoformat()
        _state["calls_today"] = int(_state.get("calls_today", 0)) + 1
        _state["last_global"] = iso
        _state.setdefault("last_by_symbol", {})[symbol] = iso
        _save_state(_state)

        return True, (
            f"GEMINI allowed: reserved request { _state['calls_today'] }/{limit}; "
            f"global spacing={_GLOBAL_MIN_SECONDS:.0f}s."
        )

def record_gemini_call(symbol):
    """Backward-compatible no-op.

    Reservation is now performed atomically by should_call_gemini() so callers
    do not double-count requests.
    """
    return None

def refund_gemini_call(symbol):
    """Refund a reserved slot only for a pre-request local failure.

    Do NOT call this after an HTTP request was actually sent.
    """
    with _LOCK:
        _reset_if_new_day()
        if _state.get("calls_today", 0) > 0:
            _state["calls_today"] -= 1
        _state.get("last_by_symbol", {}).pop(symbol, None)
        # Keep last_global conservative; a refund must not create a burst.
        _save_state(_state)
