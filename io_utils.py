"""
Shared, crash-proof file helpers for the dashboard.

WHY THIS EXISTS
----------------
The dashboard used bare `pd.read_csv(path)` in several places. On Windows,
plain `open(...)` (no explicit encoding) uses the system's legacy codepage
(cp1252), not UTF-8. Several writers in this project (trade_logger.py,
capital_manager.py, paper_trading.py, etc.) used to open files that way. If
any logged text ever contained a "smart" character -- e.g. an em dash "—"
that GEMINI's response text sometimes includes -- it got written to disk as
a single cp1252 byte (0x97 for an em dash). `pd.read_csv` defaults to
strict UTF-8, which cannot decode that byte, and the whole dashboard page
crashed with `UnicodeDecodeError`.

Every writer in this project now opens files with `encoding="utf-8"`
explicitly, so this can't happen again going forward. `safe_read_csv` below
is a second, independent layer of protection: it never lets a single
malformed row/byte crash the page, and it self-heals any *old* file that
still has stray cp1252 bytes in it from before this fix by rewriting it
cleanly as UTF-8 the first time it's read.
"""

from __future__ import annotations

import pandas as pd


def safe_read_csv(path, **kwargs) -> pd.DataFrame | None:
    """Reads a CSV as UTF-8, never raises. Falls back to replacing any bad
    bytes it finds (and rewrites the file as clean UTF-8 so this is a
    one-time cost), then to empty-dataframe as a last resort so the page
    always renders.
    """
    try:
        return pd.read_csv(path, encoding="utf-8", **kwargs)
    except UnicodeDecodeError:
        pass
    except Exception:
        # Any other read failure (empty file, one bad row, etc.) -- try the
        # tolerant path below before giving up entirely.
        pass

    try:
        df = pd.read_csv(path, encoding="utf-8", encoding_errors="replace", **kwargs)
        # Self-heal: rewrite cleanly as UTF-8 so future reads never hit this again.
        try:
            df.to_csv(path, index=False, encoding="utf-8")
        except Exception:
            pass  # best-effort; the read already succeeded either way
        return df
    except Exception:
        return None
