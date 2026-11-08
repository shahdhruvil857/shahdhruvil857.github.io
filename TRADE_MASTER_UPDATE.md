# Trade Master update

## Applied fixes

- Removed the artificial 5-minute startup entry wait. Historical candles are still backfilled first, and live analysis can start immediately.
- Changed the live Upstox WebSocket lifecycle to the stable single-streamer pattern from the supplied reference build.
- Removed the separate socket-health watchdog that could force-disconnect the active streamer and create connection churn / Windows socket errors.
- Kept the current exit-protection, daily guard, target/SL and dashboard functionality from the main build.
- Renamed the project folder and visible dashboard branding to **Trade Master**.
- Removed stale Python bytecode and stale bot PID/start-time markers from the package.

The supplied reference build was used only as the model for the WebSocket lifecycle; the rest of the current build was retained.
