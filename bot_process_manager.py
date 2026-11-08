"""
Robust bot process control -- session-independent.

THE BUG THIS FIXES
-------------------
The old dashboard.py kept the running bot's `subprocess.Popen` handle in
`st.session_state["bot_process"]`. Streamlit's `session_state` is scoped to
one browser session (one browser tab's connection to the server), NOT to
the underlying OS process. Any of the following silently created a BRAND
NEW session with empty `session_state`, even though the real bot process
(candle_pipeline.py) kept running in the background, orphaned:

  - Opening the dashboard URL in a new tab / new window
  - The browser throttling a backgrounded tab long enough for its
    WebSocket heartbeat to time out, forcing a reconnect
  - The machine sleeping/waking, Wi-Fi dropping briefly, etc.
  - Streamlit's dev auto-reload restarting the script server-side

Every time that happened, the dashboard showed "STOPPED" (because
`session_state["bot_process"]` was gone) even though the *actual* bot was
often still alive. Clicking "Start Bot" again then launched a SECOND
candle_pipeline.py on top of the first. Upstox only allows ONE live
market-data WebSocket per access token, so the second (and any further)
process got an immediate "403 Forbidden" handshake and reconnect-looped
forever -- which is exactly the error spam seen in the Live Console.

THE FIX
-------
Track the bot with a PID file on disk (`bot.pid`) instead of session
state. Status is derived by checking whether that PID is an actually-alive
process -- true regardless of which browser tab, which session, or
whether the dashboard was even open when the bot started. `start()`
refuses to launch a second process while one is already alive, so
duplicate/competing WebSocket connections (and the resulting 403 loop)
can't happen anymore. The bot process itself is also launched detached
from the Streamlit server process, so it keeps running even if the
Streamlit server is restarted.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
PID_FILE = PROJECT_DIR / "bot.pid"
START_TIME_FILE = PROJECT_DIR / "bot.started_at"
LIVE_LOG_FILE = PROJECT_DIR / "logs" / "live_console.log"
BOT_SCRIPT = "candle_pipeline.py"
ENV_FILE = PROJECT_DIR / ".env"


# ---------------------------------------------------------------- liveness
def _pid_alive(pid: int) -> bool:
    """True if `pid` refers to a currently-running process."""
    if not pid or pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return exit_code.value == STILL_ACTIVE
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        else:
            os.kill(pid, 0)
            return True
    except (OSError, PermissionError, ProcessLookupError):
        return False
    except Exception:
        return False


def read_pid() -> int | None:
    if not PID_FILE.exists():
        return None
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None


def is_running() -> bool:
    """Ground truth for 'is the bot running' -- checked against the real
    OS process every time, never against any in-memory/session state."""
    pid = read_pid()
    if pid is None:
        return False
    if _pid_alive(pid):
        return True
    # Stale PID file (bot crashed / machine restarted without cleanup) -- self-heal.
    try:
        PID_FILE.unlink(missing_ok=True)
        START_TIME_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    return False


def get_pid_if_running() -> int | None:
    pid = read_pid()
    return pid if pid is not None and _pid_alive(pid) else None


def _find_existing_bot_process() -> int | None:
    """Find an already-running candle_pipeline.py even if bot.pid is stale/missing."""
    if sys.platform != "win32":
        return None
    try:
        # PowerShell is available on supported Windows installs and lets us
        # inspect the command line, unlike tasklist which only exposes python.exe.
        cmd = [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_Process | Where-Object {$_.CommandLine -like '*candle_pipeline.py*'} | Select-Object -ExpandProperty ProcessId"
        ]
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=3)
        current = os.getpid()
        for line in out.splitlines():
            try:
                found = int(line.strip())
            except ValueError:
                continue
            if found != current and _pid_alive(found):
                return found
    except Exception:
        # The OS-level mutex in candle_pipeline.py is the final guard.
        pass
    return None


# --------------------------------------------------------- stale-settings check
def settings_changed_since_start() -> bool:
    """True if .env was saved (Settings tab / toggles) AFTER the currently
    running bot process started.

    WHY THIS EXISTS: config.py (and everything that imports from it, e.g.
    SIDEWAYS_SCALPING_ENABLED) reads .env ONCE, at process import time. The
    Settings UI happily writes new values to .env at any time and reports
    "Saved" -- but a bot that was already running keeps using the values it
    started with until it is stopped and started again. Without this check,
    it's easy to flip a toggle, see it reflected in the dashboard (which
    always reads .env fresh), and wrongly assume the *running* bot picked it
    up too -- e.g. turning on Sideways Scalping but the live process never
    sees a single SIDEWAYS_SCALPING decision because it's still running with
    the flag off. This compares the .env file's last-modified time against
    the running process's start time so the dashboard can warn explicitly.
    """
    if not is_running():
        return False
    if not START_TIME_FILE.exists() or not ENV_FILE.exists():
        return False
    try:
        started_at = float(START_TIME_FILE.read_text(encoding="utf-8").strip())
        env_mtime = ENV_FILE.stat().st_mtime
    except (ValueError, OSError):
        return False
    return env_mtime > started_at


# ------------------------------------------------------------ start / stop
def start() -> tuple[bool, str]:
    if is_running():
        return False, f"Bot is already running (PID {read_pid()})."

    existing = _find_existing_bot_process()
    if existing is not None:
        PID_FILE.write_text(str(existing), encoding="utf-8")
        return False, f"Bot is already running (PID {existing})."

    LIVE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    log_handle = open(LIVE_LOG_FILE, "w", encoding="utf-8")

    popen_kwargs: dict = {}
    if sys.platform == "win32":
        # DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP: fully independent of
        # the Streamlit server process/console -- keeps running even if
        # Streamlit is restarted, and isn't killed by Ctrl+C in that console.
        # Break the bot out of any Windows Job Object owned by the Streamlit
        # process. Without this, closing/restarting the dashboard can terminate
        # the child even though it was launched as a detached process.
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", BOT_SCRIPT],
            cwd=str(PROJECT_DIR),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
    finally:
        # The child inherited its own handle to the log file; the parent
        # (Streamlit) doesn't need to keep this one open.
        log_handle.close()

    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    # Record the start time so the dashboard can tell whether .env has been
    # edited (Settings tab, toggles) SINCE this process loaded config.py --
    # see settings_changed_since_start() above.
    START_TIME_FILE.write_text(repr(time.time()), encoding="utf-8")
    return True, f"Bot started (PID {proc.pid})."


def stop() -> tuple[bool, str]:
    pid = read_pid()
    if pid is None or not _pid_alive(pid):
        PID_FILE.unlink(missing_ok=True)
        return False, "Bot is not running."

    try:
        if sys.platform == "win32":
            # /T kills the whole process tree, /F forces it -- needed because
            # the process is detached/consoleless, so a plain terminate()
            # signal has nothing to deliver to.
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=10,
            )
        else:
            import signal

            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    except Exception as e:
        return False, f"Failed to stop bot (PID {pid}): {e}"
    finally:
        PID_FILE.unlink(missing_ok=True)
        START_TIME_FILE.unlink(missing_ok=True)

    return True, f"Bot stopped (was PID {pid})."


# --------------------------------------------------------- self-shutdown
def self_terminate(reason: str) -> None:
    """Called from INSIDE the running bot process (candle_pipeline.py) --
    e.g. by risk_management.check_daily_target_or_loss_hit() right after a
    trade close pushes today's P&L past the user's "Today's Target Amount"
    or "Today's Max Loss Amount" (Settings -> Global Risk Management).

    Unlike stop() above (called from the dashboard, which signals an
    external PID), this runs in the process that's shutting itself down --
    so it cleans up bot.pid / bot.started_at directly (the dashboard then
    shows STOPPED immediately, no need to wait for is_running()'s stale-PID
    self-heal), logs the reason, and hard-exits with os._exit(). A plain
    sys.exit() only unwinds the calling thread; os._exit() ends the whole
    process immediately regardless of any other running thread (the fast
    exit monitor thread, the Upstox websocket streamer's internal thread,
    etc.) -- which is what "turn the bot off" needs to mean here.
    """
    try:
        PID_FILE.unlink(missing_ok=True)
        START_TIME_FILE.unlink(missing_ok=True)
    except OSError:
        pass

    banner = f"\n{'=' * 70}\nBOT AUTO-STOPPED: {reason}\n{'=' * 70}\n"
    print(banner, flush=True)
    try:
        logging.getLogger(__name__).warning("Bot self-terminating: %s", reason)
    except Exception:
        pass

    os._exit(0)
