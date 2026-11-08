"""Find / stop Telegram listener processes (telegram_bridge.py).

Only ONE listener may use telegram_user.session at a time. A second (orphan)
listener keeps the SQLite session file open and every new listener then fails
with "sqlite3.OperationalError: database is locked".

Used by the dashboard (Stop / Connect) and by telegram_bridge.py on startup.
Works with psutil; falls back to PowerShell on Windows / ps on Linux.
"""
from __future__ import annotations

import os
import subprocess
import json

_SKIP_FLAGS = ("--list-groups", "--history-group-id")


def _is_listener(cmdline: str) -> bool:
    c = (cmdline or "").lower()
    return "telegram_bridge.py" in c and not any(f in c for f in _SKIP_FLAGS)


def listener_pids(exclude=None) -> list[int]:
    """PIDs of every running telegram_bridge.py LISTENER (not group/history helpers)."""
    exclude = {int(p) for p in (exclude or []) if p}
    pids: list[int] = []
    try:
        import psutil
        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                if p.info["pid"] in exclude:
                    continue
                if _is_listener(" ".join(p.info.get("cmdline") or [])):
                    pids.append(int(p.info["pid"]))
            except Exception:
                continue
        return pids
    except ImportError:
        pass
    try:
        if os.name == "nt":
            ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*telegram_bridge.py*' } "
                  "| Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress")
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=15).stdout.strip()
            rows = json.loads(out) if out else []
            if isinstance(rows, dict):
                rows = [rows]
            for r in rows:
                pid = int(r.get("ProcessId") or 0)
                if pid and pid not in exclude and _is_listener(r.get("CommandLine") or ""):
                    pids.append(pid)
        else:
            out = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                pid_s, _, args = line.strip().partition(" ")
                if pid_s.isdigit() and int(pid_s) not in exclude and _is_listener(args):
                    pids.append(int(pid_s))
    except Exception:
        pass
    return pids


def kill_pids(pids) -> None:
    for pid in pids or []:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, text=True, timeout=10)
            else:
                import signal
                os.kill(int(pid), signal.SIGTERM)
        except Exception:
            pass


def kill_all_listeners(exclude=None) -> list[int]:
    """Stop every listener except the given PIDs. Returns the PIDs stopped."""
    pids = listener_pids(exclude=exclude)
    kill_pids(pids)
    return pids
