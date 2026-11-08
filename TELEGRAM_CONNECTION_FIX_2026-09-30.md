# Telegram connection fix (2026-09-30)

Symptom: dashboard stuck on "TELEGRAM RECONNECTING".

Causes fixed:
1. Dashboard opened a 2nd Telegram client (chat history every 30s, group list)
   on the SAME session file while the listener was running -> session lock /
   connection fights. Now skipped while the listener runs; the listener's
   telegram_feed.json (last 100 msgs) and telegram_groups.json are used instead.
2. TelegramClient() was created outside the retry try-block, so "database is
   locked" crashed the listener. Now inside; errors are retried with backoff.
3. client.start() waited for a login code in a hidden window forever. Now the
   listener checks authorization and, if not logged in, stops with a clear
   LOGIN_REQUIRED error shown on the dashboard.
4. PID check: Windows reuses PIDs. The dashboard now confirms the PID is really
   telegram_bridge.py. psutil added to requirements.txt. The no-psutil fallback
   no longer uses os.kill(pid, 0), which TERMINATES a process on Windows.
5. Dashboard shows the listener's last error and the last errors from
   telegram_bridge.log under the badge.

## "database is locked" (orphan listener)

An older telegram_bridge.py listener kept running in the background and held
telegram_user.session open. Stop Telegram only killed the PID in
telegram_bridge.pid, so orphans survived and every new listener failed.

- New telegram_proc.py finds every telegram_bridge.py listener process.
- Stop Telegram and Connect Telegram now stop ALL old listeners first.
- The listener itself stops any older listener on startup and holds an OS lock
  (telegram_bridge.lock) so two listeners can never run at once.
