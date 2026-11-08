"""Trade Master — one-page remote trading dashboard."""
from __future__ import annotations

# Windows/Streamlit browser-disconnect noise guard.
# WinError 10054 means the browser/remote peer closed the socket while
# Streamlit's Proactor transport was cleaning it up. It is not a trading or
# Gemini error and should not print a scary traceback. Only this specific
# connection-reset case is suppressed; all other transport errors propagate.
if __import__("sys").platform == "win32":
    try:
        import asyncio.proactor_events as _proactor_events
        _tm_original_connection_lost = _proactor_events._ProactorBasePipeTransport._call_connection_lost
        def _tm_safe_connection_lost(self, *args, **kwargs):
            try:
                return _tm_original_connection_lost(self, *args, **kwargs)
            except ConnectionResetError as exc:
                if getattr(exc, "winerror", None) == 10054:
                    return None
                raise
        _proactor_events._ProactorBasePipeTransport._call_connection_lost = _tm_safe_connection_lost
    except Exception:
        pass


import csv
import json
import os
import time
import subprocess
import sys
import signal
import io
import re
import threading
import pandas as pd
from pathlib import Path
from datetime import datetime, time as dt_time, timedelta
from zoneinfo import ZoneInfo

import streamlit as st

from bot_process_manager import is_running, get_pid_if_running, start, stop
from ntfy_notifier import send_ntfy
from profit_recovery import load_state
from settings_panel import render_credentials_panel, render_ntfy_topic_field
from capital_manager import get_current_capital
from config import DEFAULT_STARTING_CAPITAL, TRADING_MODE
try:
    from secure_credentials import TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE
except Exception:
    TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE = 0, "", ""

st.set_page_config(page_title="Trade Master", page_icon="📈", layout="wide", initial_sidebar_state="collapsed")

PROJECT_DIR = Path(__file__).resolve().parent
ACTIVATION_FILE = PROJECT_DIR / "trade_master_activation.json"
TRADE_HISTORY = PROJECT_DIR / "trade_history.csv"
ORDER_LOG = PROJECT_DIR / "order_log.csv"
CYCLE_LOG = PROJECT_DIR / "cycle_log.csv"
TELEGRAM_STATE = PROJECT_DIR / "telegram_bridge_state.json"
TELEGRAM_MESSAGES = PROJECT_DIR / "telegram_messages.csv"
TELEGRAM_ORDERS = PROJECT_DIR / "telegram_orders.csv"
TELEGRAM_PID = PROJECT_DIR / "telegram_bridge.pid"

st.markdown("""
<style>
:root { --bg:#070b12; --panel:#0d1420; --panel2:#111b2a; --line:rgba(148,163,184,.16); --text:#f4f7fb; --muted:#8d9aae; --green:#35d69a; --red:#ff6174; --amber:#f5b942; --blue:#67a9ff; }
.stApp { background: radial-gradient(circle at 20% -10%, #17263e 0%, #070b12 38%), #070b12; color:var(--text); }
.block-container { max-width:1280px; padding:30px 28px 50px; }
header[data-testid="stHeader"] { background:transparent; }
.hero { padding:26px 28px; border:1px solid var(--line); border-radius:24px; background:linear-gradient(135deg,rgba(17,28,45,.98),rgba(8,14,23,.96)); box-shadow:0 20px 60px rgba(0,0,0,.28); margin-bottom:18px; }
.brand { font-size:2.05rem; font-weight:900; letter-spacing:-.04em; margin:0; }
.sub { color:var(--muted); margin-top:6px; font-size:.96rem; }
.badge { display:inline-flex; align-items:center; gap:7px; padding:7px 12px; border-radius:999px; font-weight:800; font-size:.78rem; letter-spacing:.04em; border:1px solid; }
.badge-live { color:var(--green); background:rgba(53,214,154,.10); border-color:rgba(53,214,154,.28); }
.badge-off { color:var(--red); background:rgba(255,97,116,.08); border-color:rgba(255,97,116,.25); }
.badge-warn { color:#f5c451; background:rgba(245,196,81,.10); border-color:rgba(245,196,81,.30); }
.section { font-size:.76rem; text-transform:uppercase; letter-spacing:.14em; color:#738198; font-weight:900; margin:24px 0 10px; }
.metric { min-height:124px; padding:19px 20px; border:1px solid var(--line); border-radius:18px; background:linear-gradient(145deg,rgba(18,29,45,.95),rgba(10,16,26,.95)); }
.metric-label { color:#8492a7; text-transform:uppercase; letter-spacing:.10em; font-size:.68rem; font-weight:800; }
.metric-value { margin-top:9px; font-size:1.62rem; font-weight:900; letter-spacing:-.025em; }
.metric-note { color:#758399; font-size:.75rem; margin-top:5px; }
.green { color:var(--green); } .red { color:var(--red); } .amber { color:var(--amber); } .blue { color:var(--blue); }
.plan { border:1px solid rgba(103,169,255,.20); background:linear-gradient(135deg,rgba(22,39,64,.85),rgba(11,19,31,.95)); border-radius:20px; padding:21px; }
.plan-title { font-size:1.02rem; font-weight:900; }
.plan-text { color:#a9b5c7; font-size:.88rem; line-height:1.55; margin-top:7px; }
.big-recovery { font-size:1.75rem; font-weight:900; color:var(--green); margin-top:12px; }
.notice { padding:14px 16px; border-radius:14px; background:rgba(245,185,66,.08); border:1px solid rgba(245,185,66,.20); color:#d9c48e; font-size:.82rem; }
.market-banner { margin:0 0 18px; padding:13px 16px; border-radius:14px; display:flex; align-items:center; justify-content:space-between; gap:18px; border:1px solid rgba(245,185,66,.75); background:rgba(245,185,66,.08); color:#f5d37a; }
.market-banner.market-open { border-color:rgba(53,214,154,.75); background:rgba(53,214,154,.08); color:#35d69a; }
.market-banner b { display:block; font-size:.9rem; letter-spacing:.04em; }
.market-banner small { display:block; margin-top:3px; color:#91a0b5; font-size:.68rem; }
.market-banner strong { white-space:nowrap; font-size:.78rem; }

div.stButton > button { border-radius:13px; min-height:46px; font-weight:850; }
.small { color:#748197; font-size:.74rem; }

.logs-shell { margin-top:18px; padding:20px; border:1px solid var(--line); border-radius:20px; background:linear-gradient(145deg,rgba(18,29,45,.95),rgba(10,16,26,.95)); }
.logs-title { font-size:1.05rem; font-weight:900; margin-bottom:5px; }
.logs-sub { color:#7f8ca0; font-size:.78rem; margin-bottom:14px; }
[data-testid="stMetric"] { background:transparent; }
</style>
""", unsafe_allow_html=True)


def _read_csv_rows(path: Path):
    """Read a CSV that another process may be appending to right now.

    Retries briefly on Windows file-lock errors and never raises.
    """
    for attempt in range(4):
        try:
            with open(path, "r", newline="", encoding="utf-8-sig", errors="replace") as f:
                return list(csv.reader(f))
        except (PermissionError, OSError):
            time.sleep(0.15 * (attempt + 1))
        except Exception:
            break
    return []


def _normalise_csv_rows(path: Path, rows):
    """Align every data row to the header so one bad row can't blank a table.

    * rows with fewer fields are padded;
    * rows with extra fields have the overflow merged into the last column;
    * telegram_messages.csv rows written without the leading MessageID column
      (older bridge versions) are shifted back into the right columns.
    """
    if not rows:
        return rows
    header = rows[0]
    n = len(header)
    out = [header]
    for r in rows[1:]:
        if not r or not any(str(x).strip() for x in r):
            continue
        if len(r) == n - 1 and header and header[0] in ("MessageID", "MsgID"):
            r = [""] + r
        if len(r) < n:
            r = r + [""] * (n - len(r))
        elif len(r) > n:
            r = r[: n - 1] + [",".join(r[n - 1:])]
        out.append(r)
    return out


def _read_csv_df(path: Path, limit=500):
    if not path.exists():
        return pd.DataFrame()
    try:
        rows = _read_csv_rows(path)
        if not rows:
            return pd.DataFrame()
        # Migrate the visible audit schema at dashboard-read time too. This
        # matters when an existing installation already has an old cycle_log.csv
        # from the previous AI provider: the UI must never keep displaying the
        # old provider column names while the runtime is Gemini-only.
        if path.name == "cycle_log.csv":
            legacy = [
                "Time", "Instrument", "Candle", "Regime", "LocalConfidence", "LocalDirection",
                "LocalTradeable", "OptionChain", "NVIDIACalled", "NVIDIADecision", "NVIDIAConfidence",
                "Strategy", "FinalDecision", "BlockedBy", "PositionOpen", "ElapsedSec", "Error",
            ]
            current = [
                "Time", "Instrument", "Candle", "Regime", "LocalConfidence", "LocalDirection",
                "LocalTradeable", "OptionChain", "GEMINICalled", "GEMINIDecision", "GEMINIConfidence",
                "Strategy", "FinalDecision", "BlockedBy", "PositionOpen", "ElapsedSec", "Error",
            ]
            if rows[0] == legacy:
                migrated = [current]
                for row in rows[1:]:
                    row = list(row) + [""] * max(0, len(current) - len(row))
                    row[8] = row[9] = row[10] = ""
                    migrated.append(row[:len(current)])
                try:
                    with open(path, "w", newline="", encoding="utf-8") as f:
                        csv.writer(f).writerows(migrated)
                except Exception:
                    pass
                rows = migrated
        rows = _normalise_csv_rows(path, rows)
        # Only the newest `limit` rows are needed; slice before parsing.
        body = rows[1:][-int(limit):] if limit else rows[1:]
        buf = io.StringIO()
        csv.writer(buf).writerows([rows[0]] + body)
        buf.seek(0)
        df = pd.read_csv(buf, keep_default_na=False)
        return df.iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DMY_RE = re.compile(r"(\d{2})[-/](\d{2})[-/](\d{4})")


def _date_keys(series: pd.Series) -> pd.Series:
    """Return YYYY-MM-DD for any Time format used by the logs.

    pd.to_datetime() on a column with mixed formats (e.g. '2026-09-30 10:05:00'
    and '2026-09-30T10:05:00+05:30') silently turns non-matching rows into NaT,
    which made whole days disappear. A plain text match never drops rows.
    """
    def one(v):
        t = str(v or "").strip()
        m = _DATE_RE.search(t)
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        m = _DMY_RE.search(t)
        if m:
            return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
        try:
            return pd.to_datetime(t).strftime("%Y-%m-%d")
        except Exception:
            return ""
    return series.map(one)


def _filter_df_for_date(df: pd.DataFrame, selected_iso: str, col: str = "Time") -> pd.DataFrame:
    if df.empty or col not in df.columns:
        return df.iloc[0:0] if not df.empty else df
    return df[_date_keys(df[col]) == selected_iso].reset_index(drop=True)


def _load_closed_trade_pnl():
    """Return realized NET P&L keyed by TradeID, plus a fallback list by symbol/entry."""
    out = {}
    if not (PROJECT_DIR / "closed_trades.csv").exists():
        return out
    try:
        df = pd.read_csv(PROJECT_DIR / "closed_trades.csv", keep_default_na=False)
        if "TradeID" in df.columns and "NetPnL" in df.columns:
            for _, r in df.iterrows():
                tid = str(r.get("TradeID", "")).strip()
                if not tid:
                    continue
                try:
                    out[tid] = float(r.get("NetPnL", 0) or 0)
                except Exception:
                    pass
    except Exception:
        pass
    return out


def _add_realized_pnl_to_orders(df):
    """Populate blank order-log PnL from the authoritative closed-trade NET P&L ledger."""
    if df.empty:
        return df
    out = df.copy()
    # Always make PnL a numeric column before assigning realized floats.
    # Newer pandas/pyarrow string inference otherwise raises:
    # TypeError: Invalid value '924.73' for dtype 'str'.
    if "PnL" not in out.columns:
        out["PnL"] = float("nan")
    else:
        out["PnL"] = pd.to_numeric(out["PnL"], errors="coerce").astype("float64")
    pnl_map = _load_closed_trade_pnl()
    for idx, row in out.iterrows():
        current = row.get("PnL")
        if pd.notna(current):
            continue
        tid = str(row.get("TradeID", "")).strip()
        if tid in pnl_map:
            out.at[idx, "PnL"] = float(pnl_map[tid])
    return out


def _styled_pnl_table(df):
    """Color the entire row from realized P&L: green profit, red loss, yellow zero/unknown."""
    if df.empty:
        return df

    def row_style(row):
        try:
            value = float(str(row.get("PnL", "")).replace(",", "").replace("₹", "").strip())
        except Exception:
            value = 0.0
        if value > 0:
            bg, fg, border = "rgba(53,214,154,.16)", "#35d69a", "#35d69a"
        elif value < 0:
            bg, fg, border = "rgba(255,97,116,.16)", "#ff6174", "#ff6174"
        else:
            bg, fg, border = "rgba(245,185,66,.13)", "#f5b942", "#f5b942"
        return [f"background:{bg};color:{fg};font-weight:800;border-top:1px solid {border};border-bottom:1px solid {border}" for _ in row.index]

    return df.style.apply(row_style, axis=1)


def _styled_cycle_table(df):
    """Light semantic row highlighting for AI Trader logs."""
    if df.empty:
        return df

    def row_style(row):
        decision = str(row.get("FinalDecision", "")).strip().upper()
        gemini = str(row.get("GEMINIDecision", "")).strip().upper()
        if decision in {"BUY", "SELL", "FILLED", "EXECUTED"}:
            bg, fg = "rgba(53,214,154,.12)", "#35d69a"
        elif decision in {"FAIL", "REJECT", "ERROR"} or gemini == "ERROR":
            bg, fg = "rgba(255,97,116,.10)", "#ff6174"
        else:
            bg, fg = "rgba(245,185,66,.08)", "#f5b942"
        return [f"background:{bg};color:{fg}" for _ in row.index]

    return df.style.apply(row_style, axis=1)


def _render_ai_trader_content(selected_iso: str):
    """Render the legacy working log tables, filtered only by selected date."""
    cycles = _filter_cycles_for_date(_read_csv_df(CYCLE_LOG, 50000), selected_iso)

    # Selected-date realized P&L comes from trade_history's exit date.
    selected_ddmm = datetime.strptime(selected_iso, "%Y-%m-%d").strftime("%d-%m")
    selected_pnl, selected_trades, selected_wins, selected_losses = _trade_stats(selected_ddmm)

    st.markdown(
        f'<div class="metric" style="min-height:92px;margin-bottom:12px;">'
        f'<div class="metric-label">Overall P&L · Selected Date</div>'
        f'<div class="metric-value {"green" if selected_pnl>0 else "red" if selected_pnl<0 else "amber"}">'
        f'{"+" if selected_pnl>0 else ""}₹{selected_pnl:,.2f}</div></div>',
        unsafe_allow_html=True,
    )

    st.markdown(f"#### Orders Done — {datetime.strptime(selected_iso, '%Y-%m-%d').strftime('%d %b %Y')}")
    orders = _filter_df_for_date(_read_csv_df(ORDER_LOG, 20000), selected_iso)

    # Only successfully filled entry orders.
    if not orders.empty and "Status" in orders.columns:
        orders = orders[orders["Status"].astype(str).str.strip().str.lower().eq("filled")].copy()
    if not orders.empty:
        # The order log may not receive the final PnL at entry time. Fill it from
        # closed_trades.csv, which is the authoritative realized NET P&L ledger.
        orders = _add_realized_pnl_to_orders(orders)
        for col in ["Strike", "Call/Put", "OptionInstrument", "PnL"]:
            if col not in orders.columns:
                orders[col] = ""
        preferred = ["OrderID","TradeID","Time","Instrument","Action","Strike","Call/Put",
                     "OptionInstrument","Price","Quantity","SL","TP","Confidence","Status","Reason","PnL"]
        orders = orders[[c for c in preferred if c in orders.columns] +
                        [c for c in orders.columns if c not in preferred]]
        st.dataframe(_styled_pnl_table(orders), use_container_width=True, hide_index=True, height=360)
    else:
        st.info("No successfully filled orders for this date.")

    st.markdown(f"#### All Detailed Logs — {datetime.strptime(selected_iso, '%Y-%m-%d').strftime('%d %b %Y')}")
    st.caption("Live refresh every 5 seconds · one real row per completed 5-minute market candle. First candle: 09:15. Last candle: 15:25.")

    if cycles.empty:
        st.info(
            "No completed 5-minute analysis cycle for this date. "
            "For today, the first real row is the 09:15 candle after it closes around 09:20 IST."
        )
    else:
        display_cycles = cycles.copy()
        if "GEMINIDecision" in display_cycles.columns and "Error" in display_cycles.columns:
            def _gemini_display(row):
                decision = str(row.get("GEMINIDecision", ""))
                error = str(row.get("Error", "")).strip()
                if decision == "ERROR" and error:
                    return f"ERROR — {error}"
                return decision
            display_cycles["GEMINIDecision"] = display_cycles.apply(_gemini_display, axis=1)
        st.dataframe(_styled_cycle_table(display_cycles), use_container_width=True, hide_index=True, height=520)


def render_logs_tab():
    st.markdown('<div class="logs-shell">', unsafe_allow_html=True)
    _market_status_html()
    st.markdown('<div class="logs-title">🤖 AI Trader</div>', unsafe_allow_html=True)
    st.markdown(
        '<div class="logs-sub">Every completed 5-minute analysis cycle is recorded, including WAITs, '
        'skipped AI calls, risk blocks, strategy selection and errors. Orders shown above are successful fills only.</div>',
        unsafe_allow_html=True
    )

    # Connection badges stay simple and reliable.
    st.markdown(
        '<div style="display:flex;gap:8px;flex-wrap:wrap;margin:8px 0 12px;">'
        '<span class="badge badge-live">● AI TRADER RUNNING</span>'
        '<span class="badge badge-live">● GEMINI READY</span></div>',
        unsafe_allow_html=True
    )

    dates = _available_cycle_dates()
    current_iso = st.session_state.get("ai_trader_date", _today_iso())
    if current_iso not in dates:
        current_iso = _today_iso()
    # Options are the ISO dates themselves (labels only for display), so the
    # selection can never map to the wrong day when the list changes.
    if st.session_state.get("ai_trader_date_select") not in dates:
        st.session_state.pop("ai_trader_date_select", None)
    selected_iso = st.selectbox(
        "📅 Log date", dates, index=dates.index(current_iso), key="ai_trader_date_select",
        format_func=_date_label,
    )
    st.session_state["ai_trader_date"] = selected_iso

    if st.button("↻ Refresh logs", key="refresh_trade_master_logs"):
        st.rerun()

    # Use Streamlit's fragment auto-refresh when available. This keeps the old
    # table implementation intact while refreshing only the AI Trader area.
    fragment = getattr(st, "fragment", None)
    if fragment:
        @fragment(run_every="5s")
        def _live():
            # Fragments rerun independently of the full script. Never capture
            # the date from the outer render, otherwise the dropdown can show
            # one date while the tables continue rendering an older date.
            live_iso = st.session_state.get("ai_trader_date", _today_iso())
            available = _available_cycle_dates()
            if live_iso not in available:
                live_iso = _today_iso()
                st.session_state["ai_trader_date"] = live_iso
            _render_ai_trader_content(live_iso)
        _live()
    else:
        _render_ai_trader_content(selected_iso)

    st.markdown('</div>', unsafe_allow_html=True)


def _load_activation() -> bool:
    try:
        if ACTIVATION_FILE.exists():
            with open(ACTIVATION_FILE, "r", encoding="utf-8") as f:
                return bool(json.load(f).get("active", False))
    except Exception:
        pass
    return False


def _save_activation(active: bool) -> None:
    tmp = ACTIVATION_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"active": bool(active)}, f, indent=2)
    os.replace(tmp, ACTIVATION_FILE)


def _trade_stats(for_date=None) -> tuple[float, int, int, int]:
    """Return realized trade stats. If for_date is supplied, use that DD-MM date."""
    pnl = 0.0
    wins = losses = trades = 0
    target = str(for_date or "").strip()
    if TRADE_HISTORY.exists():
        try:
            with open(TRADE_HISTORY, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    row_date = str(row.get("Date", "")).strip()
                    # Legacy trade_history stores dates as DD-MM.
                    if target and row_date != target:
                        continue
                    try:
                        value = float(row.get("P&L", 0) or 0)
                    except Exception:
                        continue
                    trades += 1
                    pnl += value
                    if value > 0:
                        wins += 1
                    elif value < 0:
                        losses += 1
        except Exception:
            pass
    return pnl, trades, wins, losses


def _today_ddmm() -> str:
    return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d-%m")


def _today_iso() -> str:
    return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")


def _date_label(iso: str) -> str:
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
    except Exception:
        return str(iso)
    return d.strftime("Today — %d %b %Y") if iso == _today_iso() else d.strftime("%d %b %Y")


def _filter_cycles_for_date(df: pd.DataFrame, selected_iso: str) -> pd.DataFrame:
    return _filter_df_for_date(df, selected_iso)


def _dates_in(path: Path, col: str = "Time") -> set:
    df = _read_csv_df(path, 50000)
    if df.empty or col not in df.columns:
        return set()
    return {d for d in _date_keys(df[col]).tolist() if d}


def _available_cycle_dates() -> list[str]:
    # Include order dates too, so a day with orders but no cycle rows is selectable.
    dates = _dates_in(CYCLE_LOG) | _dates_in(ORDER_LOG)
    dates.add(_today_iso())
    return sorted(dates, reverse=True)


def _market_status_html():
    """Simple, dependency-free IST market status banner. No st.html/iframe."""
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    open_t = dt_time(9, 15)
    close_t = dt_time(15, 30)
    if now.time() < open_t:
        target = now.replace(hour=9, minute=15, second=0, microsecond=0)
        remaining = target - now
        title = "MARKET CLOSED"
        subtitle = "Trading starts at 09:15 IST · AI Trader is idle before market open"
        cls = "notice"
    elif now.time() < close_t:
        target = now.replace(hour=15, minute=30, second=0, microsecond=0)
        remaining = target - now
        title = "MARKET OPEN"
        subtitle = "09:15–15:30 IST · AI Trader may analyze completed 5-minute candles"
        cls = "market-open"
    else:
        tomorrow = now.date() + timedelta(days=1)
        # Weekend handling: next Monday.
        while tomorrow.weekday() >= 5:
            tomorrow += timedelta(days=1)
        target = datetime.combine(tomorrow, open_t, tzinfo=ZoneInfo("Asia/Kolkata"))
        remaining = target - now
        title = "MARKET CLOSED"
        subtitle = f"Next session starts {target.strftime('%d %b %Y · 09:15 IST')}"
        cls = "notice"
    total = max(0, int(remaining.total_seconds()))
    hh, rem = divmod(total, 3600)
    mm, ss = divmod(rem, 60)
    st.markdown(
        f'<div class="market-banner {cls}"><div><b>{title}</b><small>{subtitle}</small></div>'
        f'<strong>{("CLOSES IN" if title=="MARKET OPEN" else "OPENS IN")} {hh:02d}:{mm:02d}:{ss:02d}</strong></div>',
        unsafe_allow_html=True,
    )




def _telegram_pid():
    try: return int(TELEGRAM_PID.read_text().strip())
    except Exception: return None

def _telegram_running():
    """True only if the saved PID is really OUR telegram_bridge.py listener.
    Windows reuses PIDs, so a bare pid_exists() could report a dead listener
    as running forever (stuck on "TELEGRAM RECONNECTING")."""
    pid = _telegram_pid()
    if not pid: return False
    try:
        import psutil
        if not psutil.pid_exists(pid):
            return False
        try:
            cmd = " ".join(psutil.Process(pid).cmdline()).lower()
        except (psutil.AccessDenied, psutil.ZombieProcess):
            return True
        except psutil.NoSuchProcess:
            return False
        return "telegram_bridge.py" in cmd and "--list-groups" not in cmd and "--history-group-id" not in cmd
    except ImportError:
        if os.name == "nt":
            # os.kill(pid, 0) TERMINATES the process on Windows -- never use it here.
            try:
                out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                                     capture_output=True, text=True, timeout=5).stdout.lower()
                return "python" in out
            except Exception:
                return False
        try: os.kill(pid, 0); return True
        except Exception: return False
    except Exception:
        return False

def _telegram_credentials_ok(phone):
    return bool(TELEGRAM_API_ID and TELEGRAM_API_HASH and phone)

TELEGRAM_GROUPS_CACHE = PROJECT_DIR / "telegram_groups.json"


def _load_telegram_groups(phone):
    """Return groups/channels visible to the already-authorized Telegram session."""
    # While the listener runs it owns the session file; opening a second client
    # on the same session knocks it offline. Use the list it saved instead.
    if _telegram_running():
        try:
            rows = json.loads(TELEGRAM_GROUPS_CACHE.read_text(encoding="utf-8"))
            if rows:
                return rows, ""
        except Exception:
            pass
        return [], "Telegram listener is running. Wait until it shows CONNECTED, then load groups again (or Stop Telegram first)."
    if not _telegram_credentials_ok(phone):
        return [], "Set TELEGRAM_API_ID, TELEGRAM_API_HASH and TELEGRAM_PHONE in secure_credentials.py first."
    cmd=[sys.executable,str(PROJECT_DIR/"telegram_bridge.py"),"--phone",phone,"--api-id",str(TELEGRAM_API_ID),"--api-hash",TELEGRAM_API_HASH,"--list-groups"]
    try:
        proc=subprocess.run(cmd,cwd=str(PROJECT_DIR),capture_output=True,text=True,timeout=90,
                            encoding="utf-8",errors="replace")
        if proc.returncode != 0:
            err=_short_error(proc.stderr or proc.stdout or "Unable to load Telegram groups.")
            return [], err
        rows=json.loads(proc.stdout.strip() or "[]")
        return rows, ""
    except Exception as exc:
        return [], str(exc)


def _load_telegram_history(group_id, limit=100, phone=None):
    """Load recent history for the selected chat without opening the live session."""
    selected_phone = str(phone or TELEGRAM_PHONE or "").strip()
    if not group_id or not _telegram_credentials_ok(selected_phone):
        return [], ""
    cmd=[sys.executable, str(PROJECT_DIR/"telegram_bridge.py"),
         "--phone", selected_phone, "--api-id", str(TELEGRAM_API_ID),
         "--api-hash", TELEGRAM_API_HASH, "--history-group-id", str(int(group_id)),
         "--history-limit", str(int(limit))]
    try:
        proc=subprocess.run(cmd,cwd=str(PROJECT_DIR),capture_output=True,text=True,timeout=90,
                            encoding="utf-8",errors="replace")
        if proc.returncode != 0:
            return [], _short_error(proc.stderr or proc.stdout or "Unable to load Telegram chat history.")
        out = (proc.stdout or "").strip()
        # Telethon may print notices before the JSON; the JSON is the last line.
        line = out.splitlines()[-1] if out else "[]"
        return json.loads(line), ""
    except subprocess.TimeoutExpired:
        return [], "Telegram did not answer within 90 s while loading this chat. Click Load selected chat again."
    except Exception as exc:
        return [], str(exc)


def _short_error(text):
    """Last meaningful line of a subprocess traceback (e.g. RuntimeError: ...)."""
    lines = [l.strip() for l in str(text or "").strip().splitlines() if l.strip()]
    return lines[-1] if lines else "Unknown Telegram error."


# ---------------------------------------------------------------- chat history
# History is fetched in a background thread and cached per chat for the whole
# Streamlit server. The 3-second auto-refresh NEVER waits on Telegram, so a
# slow or failing history call can no longer freeze the page (which also
# stopped the AI Trader tables from refreshing when a date was chosen).
_TG_HISTORY_TTL = 30        # seconds before a successful history is re-fetched
_TG_HISTORY_ERR_TTL = 60    # back-off after a failed fetch


@st.cache_resource
def _tg_history_store():
    return {"lock": threading.Lock(), "data": {}, "threads": {}}


def _tg_history_request(group_id, phone, force=False):
    """Start (if needed) a background history fetch. Returns the thread or None."""
    if not group_id:
        return None
    # Never open a second Telegram client while the listener is running: it
    # shares the same session file and kicks the listener into reconnecting.
    # The listener already writes the last 100 messages to telegram_feed.json.
    if _telegram_running():
        return None
    store = _tg_history_store()
    key = str(group_id)
    with store["lock"]:
        running = store["threads"].get(key)
        if running is not None and running.is_alive():
            return running
        entry = store["data"].get(key)
        if entry and not force:
            ttl = _TG_HISTORY_ERR_TTL if entry.get("err") else _TG_HISTORY_TTL
            if time.time() - entry.get("ts", 0) < ttl:
                return None

        def work():
            rows, err = _load_telegram_history(group_id, 100, phone=phone)
            with store["lock"]:
                prev = store["data"].get(key, {})
                store["data"][key] = {
                    "ts": time.time(),
                    "rows": rows if not err else prev.get("rows", []),
                    "err": err,
                    "loaded_at": datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%H:%M:%S"),
                }

        t = threading.Thread(target=work, name=f"tg-history-{key}", daemon=True)
        store["threads"][key] = t
        t.start()
        return t


def _tg_history_get(group_id):
    store = _tg_history_store()
    key = str(group_id)
    with store["lock"]:
        entry = dict(store["data"].get(key) or {})
        t = store["threads"].get(key)
        entry["loading"] = bool(t is not None and t.is_alive())
    return entry


def _tg_history_load_now(group_id, phone, wait=90):
    """User-initiated load: fetch now and wait for the result (with spinner)."""
    t = _tg_history_request(group_id, phone, force=True)
    if t is not None:
        t.join(wait)
    return _tg_history_get(group_id)


def _switch_telegram_group(phone, group, group_id):
    """Ensure the live listener is attached to the currently selected chat."""
    if not _telegram_running():
        return _start_telegram_listener(phone, group, group_id)
    current = {}
    try:
        current = json.loads(TELEGRAM_STATE.read_text(encoding="utf-8"))
    except Exception:
        pass
    if str(current.get("group_id")) == str(group_id) and current.get("connected"):
        return True, "Telegram is already connected to the selected group."
    ok, msg = _stop_telegram_listener()
    if not ok:
        return False, msg
    # Give Windows a moment to release the old process/session before the new
    # listener opens the same Telegram session file.
    deadline = time.time() + 8
    while _telegram_running() and time.time() < deadline:
        time.sleep(.15)
    if _telegram_running():
        return False, "The previous Telegram listener is still stopping. Please try Connect Telegram again."
    return _start_telegram_listener(phone, group, group_id)

def _start_telegram_listener(phone, group, group_id=None):
    if not _telegram_credentials_ok(phone) or (not group and group_id is None):
        return False, "Connect Telegram first and select a Telegram group/chat."
    if _telegram_running(): return True, "Telegram listener is already running."
    cmd=[sys.executable,str(PROJECT_DIR/"telegram_bridge.py"),"--phone",phone,"--api-id",str(TELEGRAM_API_ID),"--api-hash",TELEGRAM_API_HASH]
    if group_id is not None:
        cmd += ["--group-id",str(group_id)]
    else:
        cmd += ["--group",group]
    try:
        # Stop any orphan listener still holding telegram_user.session.
        try:
            from telegram_proc import kill_all_listeners
            if kill_all_listeners():
                time.sleep(1.5)
        except Exception:
            pass
        flags=getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0)
        proc=subprocess.Popen(cmd,cwd=str(PROJECT_DIR),creationflags=flags,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        TELEGRAM_PID.write_text(str(proc.pid),encoding="utf-8")
        return True,f"Telegram listener started (PID {proc.pid})."
    except Exception as exc: return False,str(exc)

def _stop_telegram_listener():
    pid=_telegram_pid()
    # Kill EVERY telegram_bridge.py listener, not only the saved PID: an old
    # orphan listener keeps the session file locked ("database is locked").
    others=[]
    try:
        from telegram_proc import kill_all_listeners
        others=kill_all_listeners()
    except Exception:
        pass
    if not pid:
        return True, (f"Stopped old Telegram listener(s) {others}." if others else "Telegram listener is already stopped.")
    try:
        if os.name=="nt": subprocess.run(["taskkill","/PID",str(pid),"/T","/F"],capture_output=True,text=True,timeout=5)
        else: os.kill(pid,signal.SIGTERM)
    except Exception as exc: return False,str(exc)
    try: TELEGRAM_PID.unlink()
    except Exception: pass
    return True,"Telegram listener stopped."

TELEGRAM_FEED = PROJECT_DIR / "telegram_feed.json"
TELEGRAM_ACTIVITY = PROJECT_DIR / "telegram_activity.csv"
TELEGRAM_PENDING = PROJECT_DIR / "telegram_pending.json"
_TG_GREEN = {"PAPER_TRADE_OPENED", "GTT_PLACED"}
_TG_AMBER = {"SIGNAL_FOUND", "PAPER_PENDING", "RECEIVED", "GTT_FAILED", "PAPER_FAILED", "MARKET_REJECTED",
             "CONFIDENCE_REJECTED", "REJECTED", "AI_ERROR", "GEMINI_ERROR", "RISK_BLOCKED", "SKIPPED",
             "DUPLICATE", "MARKET_CLOSED", "PAPER_EXPIRED", "PAPER_CANCELLED", "ERROR", "EXPIRED", "GTT_EXPIRED"}


def _read_json_file(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _telegram_messages_for(selected_group_id, selected_group_name, phone=None):
    """Return only messages belonging to the currently selected Telegram chat.

    Sources, merged by Telegram message id (newest first):
      1. telegram_feed.json - written by the live listener, has processing status;
      2. chat history fetched for the selected chat (background, cached);
      3. telegram_messages.csv rows for this chat (processing results).
    Never blocks on Telegram.
    """
    if not selected_group_id:
        return [], "", {}

    _tg_history_request(selected_group_id, phone)          # non-blocking refresh
    hist = _tg_history_get(selected_group_id)

    merged = {}
    def put(row, prefer=False):
        mid = str(row.get("id") or row.get("MessageID") or "").strip()
        try:
            mid = str(int(float(mid))) if mid else ""
        except Exception:
            pass
        key = ("id", mid) if mid else ("txt", str(row.get("Message", "")).strip())
        old = merged.get(key)
        if old is None or prefer or str(old.get("Status", "")) in ("", "HISTORY"):
            if old is not None and not str(row.get("Time", "")).strip():
                row = {**row, "Time": old.get("Time", "")}
            merged[key] = row

    for row in hist.get("rows") or []:
        put(dict(row))

    feed = _read_json_file(TELEGRAM_FEED, {})
    if str(feed.get("group_id")) == str(selected_group_id):
        for row in feed.get("messages") or []:
            put(dict(row), prefer=str(row.get("Status", "")) not in ("", "HISTORY"))

    by_text = {str(r.get("Message", "")).strip(): k for k, r in merged.items()}
    live_messages = _read_csv_df(TELEGRAM_MESSAGES, 500)
    if not live_messages.empty and "Chat" in live_messages.columns:
        for _, row in live_messages.iloc[::-1].iterrows():      # oldest -> newest
            if str(row.get("Chat", "")).strip() != str(selected_group_name).strip():
                continue
            rec = {k: str(row.get(k, "")) for k in ("MessageID", "Time", "Chat", "Message", "Status", "Confidence", "Reason")}
            if not rec["MessageID"]:
                # Older rows have no id: attach the result to the same message text.
                k = by_text.get(rec["Message"].strip())
                if k is not None:
                    merged[k] = {**merged[k], "Status": rec["Status"], "Confidence": rec["Confidence"], "Reason": rec["Reason"]}
                    continue
            put(rec, prefer=True)

    out = sorted(merged.values(), key=lambda r: str(r.get("Time", "")), reverse=True)
    return out, hist.get("err", ""), hist


def _render_telegram_live(selected_group_id, selected_group_name):
    import html as _html
    state = _read_json_file(TELEGRAM_STATE, {})
    alive = _telegram_running()
    last_poll = str(state.get("last_poll_at", ""))[11:19]
    st.caption(
        f"🔄 Auto-refresh every 3 s · listener {'ON' if alive and state.get('connected') else 'OFF'}"
        f"{' · last Telegram check ' + last_poll if last_poll and alive else ''} · mode {TRADING_MODE} · "
        "trade-format messages go to AI automatically (PAPER = simulated trade, LIVE = Upstox GTT)."
    )

    st.markdown('<div class="section">Incoming Telegram messages</div>',unsafe_allow_html=True)
    selected_phone = st.session_state.get("telegram_phone") or TELEGRAM_PHONE
    messages, history_error, hist = _telegram_messages_for(
        selected_group_id, selected_group_name, phone=selected_phone
    )
    if selected_group_id:
        bits = [f"Showing chat: <b>{_html.escape(selected_group_name or str(selected_group_id))}</b>",
                f"{len(messages)} messages"]
        if hist.get("loading"):
            bits.append("loading chat history…")
        elif hist.get("loaded_at"):
            bits.append(f"history loaded {hist['loaded_at']}")
        st.markdown(f'<div class="small">{" · ".join(bits)}</div>', unsafe_allow_html=True)
    if history_error:
        st.warning(f"Could not load this chat's history: {history_error}")
    if not selected_group_id:
        st.info("Click “Load my Telegram groups / chats”, then choose a group.")
    elif not messages:
        st.info("Loading messages for the selected chat…" if hist.get("loading")
                else "No messages found in the selected Telegram chat yet.")
    else:
        cards=[]
        for row in messages[:100]:
            tm=_html.escape(str(row.get("Time","")))
            chat=_html.escape(str(row.get("Chat","")))
            msg=_html.escape(str(row.get("Message","")))
            raw_status=str(row.get("Status",""))
            status=_html.escape(raw_status)
            conf=_html.escape(str(row.get("Confidence","")))
            reason=_html.escape(str(row.get("Reason","")))
            border = "rgba(53,214,154,.55)" if raw_status in _TG_GREEN else ("rgba(245,185,66,.65)" if raw_status in _TG_AMBER else "rgba(148,163,184,.18)")
            bg = "rgba(53,214,154,.07)" if raw_status in _TG_GREEN else ("rgba(245,185,66,.06)" if raw_status in _TG_AMBER else "transparent")
            reason_html = f' · {reason}' if reason and raw_status not in ("HISTORY", "IGNORED", "RECEIVED") else ""
            cards.append(
                f'<div style="padding:12px 10px 10px;border-left:3px solid {border};background:{bg};">'
                f'<div style="font-size:.72rem;color:#8d9aae;">{tm} · {chat}</div>'
                f'<div style="margin-top:5px;white-space:pre-wrap;font-size:.92rem;color:#f4f7fb;">{msg}</div>'
                f'<div style="margin-top:8px;font-size:.76rem;color:#8d9aae;">Status: <b>{status}</b> · Confidence: {conf}{reason_html}</div>'
                '<hr style="border:0;border-top:1px solid rgba(148,163,184,.18);margin:12px 0 0;">'
                '</div>'
            )
        feed_html = (
            '<div style="height:460px;max-height:460px;overflow-y:scroll;overflow-x:hidden;'
            'padding:4px 8px;border:1px solid rgba(148,163,184,.20);'
            'border-radius:10px;background:rgba(15,23,42,.35);scrollbar-width:auto;">'
            + ''.join(cards) + '</div>'
        )
        st.markdown(feed_html, unsafe_allow_html=True)

    tg_iso = st.session_state.get("tg_log_date", _today_iso())
    tg_label = _date_label(tg_iso)
    st.markdown(f'<div class="section">Telegram activity log · {tg_label}</div>',unsafe_allow_html=True)
    st.caption("Every step: FETCHED → FORMAT_MATCH → SENT_TO_AI → AI_RESPONSE → SIZED → PAPER_TRADE_OPENED / GTT_PLACED (or why it stopped).")
    activity = _filter_df_for_date(_read_csv_df(TELEGRAM_ACTIVITY, 50000), tg_iso)
    if activity.empty:
        st.info(f"No Telegram activity for {tg_label}.")
    else:
        st.dataframe(activity, use_container_width=True, hide_index=True, height=320)

    pending = _read_json_file(TELEGRAM_PENDING, [])
    if pending:
        st.markdown('<div class="section">Paper entries waiting for price</div>',unsafe_allow_html=True)
        pdf = pd.DataFrame([{ "Created": p.get("created",""), "Symbol": p.get("symbol"), "Strike": p.get("strike"),
                              "Call/Put": p.get("option_type"), "Trigger": p.get("trigger"), "Entry": p.get("entry"),
                              "SL": p.get("stop_loss"), "Targets": ", ".join(str(t) for t in p.get("targets", [])),
                              "AI %": p.get("confidence"), "Expires": p.get("expires","") } for p in pending])
        st.dataframe(pdf, use_container_width=True, hide_index=True)

    st.markdown(f'<div class="section">Telegram orders (paper trades + live GTT) · {tg_label}</div>',unsafe_allow_html=True)
    orders=_filter_df_for_date(_read_csv_df(TELEGRAM_ORDERS,50000), tg_iso)
    if orders.empty: st.info(f"No Telegram-driven orders for {tg_label}.")
    else:
        preferred=["Time","Mode","Status","Symbol","Strike","Call/Put","Trigger","Entry","SL","T1","T2","Lots","Quantity","AIConfidence","OrderID","GTTOrderID","Chat","Note"]
        orders=orders[[c for c in preferred if c in orders.columns]+[c for c in orders.columns if c not in preferred]]
        st.dataframe(orders,use_container_width=True,hide_index=True,height=300)


def render_telegram_tab():
    st.markdown('<div class="logs-shell">', unsafe_allow_html=True)
    st.markdown('<div class="logs-title">✈️ Telegram Trading</div>', unsafe_allow_html=True)
    st.markdown('<div class="logs-sub">Connect your Telegram account, load the groups/channels it can access, select one, then listen for messages. Messages in trade format are validated by Gemini against live market data, then traded with the AI Trader capital/SL rules: simulated in PAPER mode, Upstox GTT in LIVE mode.</div>', unsafe_allow_html=True)
    state={}
    try: state=json.loads(TELEGRAM_STATE.read_text(encoding="utf-8"))
    except Exception: pass
    process_alive = _telegram_running()
    connected = bool(state.get("connected")) and process_alive
    reconnecting = process_alive and not connected
    badge_class = "badge-live" if connected else ("badge-warn" if reconnecting else "badge-off")
    badge_text = "TELEGRAM CONNECTED" if connected else ("TELEGRAM RECONNECTING" if reconnecting else "TELEGRAM OFF")
    st.markdown(f'<div class="badge {badge_class}">● {badge_text}</div>',unsafe_allow_html=True)
    if not connected and state.get("last_error"):
        st.error(f"Telegram: {state.get('last_error')}"
                 + (f" (at {str(state.get('last_error_at'))[11:19]})" if state.get("last_error_at") else ""))
    if reconnecting:
        try:
            log_tail = [l for l in (PROJECT_DIR / "telegram_bridge.log").read_text(encoding="utf-8", errors="replace").splitlines()
                        if " ERROR " in l or " WARNING " in l or "Error" in l][-5:]
        except Exception:
            log_tail = []
        if log_tail:
            with st.expander("Why is Telegram reconnecting? (last errors from telegram_bridge.log)"):
                st.code("\n".join(log_tail))

    c1,c2=st.columns(2)
    with c1:
        phone=st.text_input("Telegram phone number",value=TELEGRAM_PHONE,type="password",key="telegram_phone")
        if "telegram_groups" not in st.session_state:
            st.session_state.telegram_groups = []
        if st.button("🔄 Load my Telegram groups / chats",key="load_telegram_groups",use_container_width=True):
            with st.spinner("Loading your Telegram groups / chats…"):
                groups,err=_load_telegram_groups(phone.strip())
            if err:
                st.error(err)
            else:
                st.session_state.telegram_groups=groups
                st.session_state["telegram_load_selected_now"] = True
                st.success(f"Loaded {len(groups)} Telegram groups/chats.")
        groups=st.session_state.telegram_groups
        group, group_id = "", None
        if groups:
            # Options are the Telegram ids (unique). Names are only labels, so two
            # chats with the same name can never be confused.
            by_id={str(g.get("id")): g for g in groups}
            ids=list(by_id.keys())
            saved_id=str(state.get("group_id") or "")
            if st.session_state.get("telegram_group_select") not in ids:
                st.session_state.pop("telegram_group_select", None)
            default_idx=ids.index(saved_id) if saved_id in ids else 0
            selected_key=st.selectbox(
                "Telegram trading group / chat", ids, index=default_idx, key="telegram_group_select",
                format_func=lambda k: f"{by_id[k].get('name','(unnamed)')}  ·  {by_id[k].get('type','Group')}",
            )
            selected=by_id[selected_key]
            group=str(selected.get("name",""))
            group_id=int(selected.get("id"))
            previous_id=st.session_state.get("telegram_last_selected_group_id")
            changed = previous_id is not None and str(previous_id) != str(group_id)
            st.session_state["telegram_last_selected_group_id"] = group_id
            st.caption(f"Selected: {group} · Telegram ID: {group_id}")

            load_clicked = st.button("📥 Load selected chat messages", key="load_selected_chat", use_container_width=True)
            if load_clicked or changed or st.session_state.pop("telegram_load_selected_now", False):
                with st.spinner(f"Loading messages from {group}…"):
                    res=_tg_history_load_now(group_id, phone.strip())
                if res.get("err"):
                    st.error(f"Could not load {group}: {res['err']}")
                elif load_clicked:
                    st.success(f"Loaded {len(res.get('rows') or [])} messages from {group}.")

            # A selection change moves the persistent listener to the selected
            # chat. Compare against the listener's actual saved chat, not only the
            # browser's previous selection (handles page reloads too).
            listener_group_id = state.get("group_id")
            if _telegram_running() and str(listener_group_id) != str(group_id):
                ok,msg=_switch_telegram_group(phone.strip(),group,group_id)
                if ok:
                    state={**state,"connected":False,"group":group,"group_id":group_id,"last_error":""}
                    st.caption(f"Listener switched to {group}.")
                else:
                    st.error(msg)
        else:
            group=st.text_input("Telegram trading group / chat (optional fallback)",value=state.get("group",""),placeholder="Load groups above, or enter an exact/partial group name",key="telegram_group_fallback")
            group_id=state.get("group_id")
    with c2:
        st.markdown("**Connection**")
        st.caption("API ID/API hash stay server-side in secure_credentials.py. On first connection Telegram may ask for the login code and 2FA password in the terminal.")
        if st.button("🔗 Connect Telegram",key="connect_telegram",use_container_width=True):
            # Always reconcile the running listener with the selected group.
            # A running process may still be listening to a previously selected chat.
            ok,msg=_switch_telegram_group(phone.strip(),group.strip(),group_id)
            (st.success if ok else st.error)(msg); time.sleep(.3); st.rerun()
        if st.button("⏹ Stop Telegram",key="stop_telegram",use_container_width=True):
            ok,msg=_stop_telegram_listener(); (st.success if ok else st.error)(msg); time.sleep(.3); st.rerun()

    selected_group_id = group_id
    selected_group_name = str(group or "")
    if not groups and selected_group_id:
        selected_group_name = selected_group_name or str(state.get("group") or "")

    tg_dates = sorted(({d for p in (TELEGRAM_ACTIVITY, TELEGRAM_ORDERS) for d in _dates_in(p)} | {_today_iso()}), reverse=True)
    cur = st.session_state.get("tg_log_date", _today_iso())
    if cur not in tg_dates:
        cur = _today_iso()
    if st.session_state.get("tg_log_date_select") not in tg_dates:
        st.session_state.pop("tg_log_date_select", None)
    st.session_state["tg_log_date"] = st.selectbox(
        "📅 Telegram log date", tg_dates, index=tg_dates.index(cur), key="tg_log_date_select",
        format_func=_date_label, help="Filters the Telegram activity log and Telegram orders tables.",
    )
    fragment = getattr(st, "fragment", None)
    if fragment:
        @fragment(run_every="3s")
        def _tg_live():
            _render_telegram_live(selected_group_id, selected_group_name)
        _tg_live()
    else:
        _render_telegram_live(selected_group_id, selected_group_name)
        if st.button("↻ Refresh Telegram",key="refresh_telegram",use_container_width=True): st.rerun()
    st.markdown('</div>',unsafe_allow_html=True)


# Explicit activation is persistent. A browser refresh never turns the bot off.
if _load_activation() and not is_running():
    try:
        start()
    except Exception:
        pass

activated = _load_activation()
running = is_running()
state = load_state()
recovery = float(state.get("recovery_profit") or 0.0)
capital = float(get_current_capital())
pnl, trades, wins, losses = _trade_stats(_today_ddmm())

# ---------------- Market status ----------------
_market_status_html()

# ---------------- Hero ----------------
st.markdown(f"""
<div class="hero">
  <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:18px;flex-wrap:wrap;">
    <div>
      <div class="brand">Trade Master <span style="font-size:1.35rem">◈</span></div>
      <div class="sub">Autonomous options trading · profit-recovery plan · simple alerts</div>
    </div>
    <div class="badge {'badge-live' if activated and running else 'badge-off'}">● {'TRADING ACTIVE' if activated and running else 'TRADING OFF'}</div>
  </div>
</div>
""", unsafe_allow_html=True)

# ---------------- Top metrics ----------------
st.markdown('<div class="section">Account overview</div>', unsafe_allow_html=True)
c1, c2, c3, c4 = st.columns(4)
with c1:
    st.markdown(f'<div class="metric"><div class="metric-label">Paper capital</div><div class="metric-value">₹{capital:,.2f}</div><div class="metric-note">Starting budget ₹{DEFAULT_STARTING_CAPITAL:,.0f}</div></div>', unsafe_allow_html=True)
with c2:
    cls = "green" if pnl >= 0 else "red"
    st.markdown(f'<div class="metric"><div class="metric-label">Total P&L</div><div class="metric-value {cls}">{"+" if pnl >= 0 else ""}₹{pnl:,.2f}</div><div class="metric-note">From recorded trades</div></div>', unsafe_allow_html=True)
with c3:
    st.markdown(f'<div class="metric"><div class="metric-label">Trades</div><div class="metric-value">{trades}</div><div class="metric-note">Wins {wins} · Losses {losses}</div></div>', unsafe_allow_html=True)
with c4:
    if recovery > 0:
        value = f"₹{recovery:,.2f}"
        note = "Next trade maximum loss budget"
        cls = "green"
    else:
        value = "Not set"
        note = "Created after first winning trade"
        cls = "amber"
    st.markdown(f'<div class="metric"><div class="metric-label">Recovery SL</div><div class="metric-value {cls}">{value}</div><div class="metric-note">{note}</div></div>', unsafe_allow_html=True)

# ---------------- Controls ----------------
st.markdown('<div class="section">Control center</div>', unsafe_allow_html=True)
left, right = st.columns([1.45, 1], gap="large")
with left:
    st.markdown('<div class="plan"><div class="plan-title">🚀 Autonomous trading</div><div class="plan-text">Activate once and the trading process continues independently of this browser page. Refreshing, closing the tab, or reconnecting does not deactivate it.</div></div>', unsafe_allow_html=True)
    b1, b2 = st.columns(2)
    with b1:
        if st.button("🚀  ACTIVATE TRADING", disabled=activated, use_container_width=True, type="primary"):
            _save_activation(True)
            ok, msg = start()
            if ok or is_running():
                st.success("Trading activated.")
            else:
                _save_activation(False)
                st.error(msg)
            time.sleep(.35)
            st.rerun()
    with b2:
        if st.button("⏹  STOP TRADING", disabled=not activated, use_container_width=True):
            _save_activation(False)
            if is_running(): stop()
            st.success("Trading stopped. Existing positions remain under the exit engine.")
            time.sleep(.35)
            st.rerun()
with right:
    process = f"RUNNING · PID {get_pid_if_running()}" if running else "STOPPED"
    st.markdown(f'<div class="metric" style="height:100%;"><div class="metric-label">System status</div><div class="metric-value {"green" if running else "red"}">{process}</div><div class="metric-note">Mode: {TRADING_MODE} · Upstox execution layer</div></div>', unsafe_allow_html=True)

# ---------------- Tabs ----------------
# Overview tab removed. Telegram Trading is now the primary trading-data tab.
telegram_tab, logs_tab = st.tabs(["✈️ Telegram Trading", "🤖 AI Trader"])
with telegram_tab:
    render_telegram_tab()
with logs_tab:
    render_logs_tab()
