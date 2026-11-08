# Telegram chat + logs fix (2026-09-30)

## Selected group chat now loads
- Chat history was loaded with `client.get_entity(<raw id>)`. Telethon reads a bare
  positive id as a USER id, so every group/channel failed and nothing was shown.
  History now resolves the chat from your dialogs (same as the live listener).
- The group dropdown uses the Telegram id as its value, so two chats with the same
  name can no longer be mixed up.
- New button: **Load selected chat messages** (loads now, shows count or the exact error).
  Changing the selection also loads that chat immediately.

## Tables no longer freeze
- The 3-second Telegram auto-refresh used to run a blocking Telegram subprocess (up to 35 s)
  and retried it every refresh when it failed. That kept the page busy, so the AI Trader
  tables did not update when you changed date. History now loads in a background thread
  with a cache (30 s) and back-off after errors (60 s).

## Logs
- Date filter matches the date text in `Time`, so mixed time formats never drop rows.
- CSV reader tolerates rows with missing/extra columns and file locks while the bot writes.
- Telegram tab has its own **Telegram log date** selector for the activity log and
  Telegram orders tables (defaults to today).
- `telegram_messages.csv` rows are written with `MessageID` again and always in the file's
  header order (old shifted rows are re-aligned when displayed).
