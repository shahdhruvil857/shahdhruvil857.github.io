"""Telegram trading bridge for Trade Master.

Runs as its OWN process (separate from the AI Trader bot) and:

  1. Listens to the selected Telegram group/channel (live events) AND polls it
     every few seconds, so no message is missed and the dashboard feed stays
     current without anyone pressing refresh.
  2. Parses each new message deterministically. A qualifying Telegram trade
     gets ONE dedicated Gemini calculation call only; the main AI Trader prompt
     and confidence/market-validation flow are never used here.
  3. Gemini receives the fixed message entry plus the Telegram target(s), current
     capital, lot size and recovery budget and calculates the Telegram exit plan.
     Execution then hard-validates the result locally using the same capital/risk
     rules as the main trader.
  4. Sizes the trade with the SAME capital/risk rules the AI Trader uses: same
     capital (capital.csv), 4% capital target objective, 70% T1, 80% T2-progress
     lock, and 80% of the latest winning NET profit as the recovery SL budget
     (₹600 before any winning trade).
  5. PAPER mode  -> simulated trade through paper_trading.open_trade_position
                    (waits for the entry price like a GTT would, then fills).
     LIVE mode   -> places an Upstox MULTIPLE GTT directly (entry + SL + target).

Every stage is written to telegram_activity.csv + telegram_bridge.log:
FETCHED -> FORMAT_MATCH / IGNORED -> SENT_TO_AI -> AI_RESPONSE -> SIZED ->
PAPER_PENDING / PAPER_TRADE_OPENED / GTT_PLACED (or the reason it stopped).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta, time as dt_time
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, Literal, List
from urllib.parse import quote

from pydantic import BaseModel, Field

from config import IST, INSTRUMENTS, TRADING_MODE, SQUARE_OFF_TIME

try:
    import requests
except Exception:
    requests = None

try:
    from telethon import TelegramClient, events
except ImportError:
    TelegramClient = None
    events = None

BASE = Path(__file__).resolve().parent
STATE = BASE / "telegram_bridge_state.json"
MESSAGES_CSV = BASE / "telegram_messages.csv"
ORDERS_CSV = BASE / "telegram_orders.csv"
ACTIVITY_CSV = BASE / "telegram_activity.csv"
FEED_FILE = BASE / "telegram_feed.json"
PENDING_FILE = BASE / "telegram_pending.json"
SESSION = BASE / "telegram_user"
LOG = BASE / "telegram_bridge.log"

# Load .env so TELEGRAM_* values set there are honoured by the constants below.
try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=BASE / ".env", override=False)
except Exception:
    pass

# ---------------- Tunables (env-overridable) ----------------
POLL_SECONDS = float(os.environ.get("TELEGRAM_POLL_SECONDS", "5"))          # chat re-check cadence
PENDING_CHECK_SECONDS = float(os.environ.get("TELEGRAM_PENDING_CHECK_SECONDS", "2"))
# Entry must happen within this many minutes of the MESSAGE being received.
# Not entered by then -> order cancelled (paper pending removed / live GTT cancelled).
PENDING_ENTRY_MINUTES = int(os.environ.get("TELEGRAM_PENDING_ENTRY_MINUTES", "60"))   # 1 hour
LIVE_GTT_WATCH_FILE = Path(__file__).resolve().parent / "telegram_live_gtt.json"
DUPLICATE_WINDOW_MINUTES = int(os.environ.get("TELEGRAM_DUPLICATE_WINDOW_MINUTES", "60"))  # >= entry window
IMMEDIATE_BAND_PCT = float(os.environ.get("TELEGRAM_IMMEDIATE_BAND_PCT", "0.5"))    # LTP within 0.5% of entry = fill now
MAX_SIGNAL_AGE_MINUTES = int(os.environ.get("TELEGRAM_MAX_SIGNAL_AGE_MINUTES", "60"))  # older messages are never traded
FEED_KEEP = 300
MARKET_OPEN = dt_time(9, 15)
try:
    _h, _m = str(SQUARE_OFF_TIME).split(":")
    ENTRY_CUTOFF = dt_time(int(_h), int(_m))
except Exception:
    ENTRY_CUTOFF = dt_time(15, 20)

logger = logging.getLogger("telegram_bridge")
_CSV_LOCK = threading.Lock()
_FEED_LOCK = threading.Lock()
_PENDING_LOCK = threading.Lock()
_TRADE_LOCK = threading.Lock()

# Statuses that push an ntfy alert for Telegram signals (set NTFY_TELEGRAM_ENABLED=false in .env to mute).
_NTFY_STATUS = {
    "PAPER_PENDING":      ("Telegram signal armed", "default", ["hourglass_flowing_sand"]),
    "PAPER_TRADE_OPENED": ("Telegram PAPER entry", "high", ["chart_with_upwards_trend"]),
    "GTT_PLACED":         ("Telegram LIVE GTT placed", "high", ["chart_with_upwards_trend"]),
    "GTT_ENTERED":        ("Telegram LIVE entry filled", "high", ["white_check_mark"]),
    "PAPER_EXPIRED":      ("Telegram entry expired", "low", ["alarm_clock"]),
    "GTT_EXPIRED":        ("Telegram GTT expired", "low", ["alarm_clock"]),
    "EXPIRED":            ("Telegram signal expired", "low", ["alarm_clock"]),
    "STALE":              ("Telegram signal too old", "low", ["alarm_clock"]),
    "REJECTED":           ("Telegram signal rejected", "low", ["no_entry_sign"]),
    "GTT_FAILED":         ("Telegram GTT FAILED", "urgent", ["warning"]),
    "PAPER_FAILED":       ("Telegram paper order failed", "default", ["warning"]),
    "PAPER_CANCELLED":    ("Telegram entry cancelled", "low", ["x"]),
    "RISK_BLOCKED":       ("Telegram entry blocked by risk", "default", ["octagonal_sign"]),
}


def _ntfy(status: str, detail: str, symbol: str = ""):
    """Fire-and-forget ntfy push for a Telegram status. Never blocks or raises."""
    cfg = _NTFY_STATUS.get(status)
    if not cfg or os.environ.get("NTFY_TELEGRAM_ENABLED", "true").strip().lower() == "false":
        return
    title, priority, tags = cfg
    if symbol:
        title = f"{title} - {symbol}"

    def _send():
        try:
            from ntfy_notifier import send_ntfy
            send_ntfy("telegram", title, detail, priority=priority, tags=tags)
        except Exception:
            logger.exception("ntfy send failed for Telegram status %s", status)

    threading.Thread(target=_send, daemon=True).start()


def _setup_logging():
    root = logging.getLogger()
    target = str(LOG)
    if not any(isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", "") == target
               for h in root.handlers):
        handler = logging.FileHandler(target, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    # Telethon's "Got difference for channel ..." chatter hides the useful lines.
    logging.getLogger("telethon").setLevel(logging.WARNING)


# ============================================================ small helpers
def _now():
    return datetime.now(IST)


def _tick(value: float, tick: float = 0.05) -> float:
    return round(round(float(value) / tick) * tick, 2)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _read_state():
    return _read_json(STATE, {})


def _write_state(data):
    _write_json(STATE, data)


def _update_state(**kwargs):
    state = _read_state()
    state.update(kwargs)
    _write_state(state)


def _append_csv(path: Path, row: dict, fieldnames: Optional[list] = None):
    with _CSV_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        exists = path.exists() and path.stat().st_size > 0
        fields = fieldnames or list(row.keys())
        if exists:
            # Always append in the column order of the file's existing header.
            # Writing a different column set than the header silently shifts
            # every value one column (this is what broke telegram_messages.csv).
            try:
                with path.open("r", newline="", encoding="utf-8") as rf:
                    header = next(csv.reader(rf), None)
                if header:
                    missing = [c for c in fields if c not in header]
                    if missing:
                        _rewrite_csv_with_header(path, header + missing)
                        header = header + missing
                    fields = header
            except Exception:
                pass
        with path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            if not exists:
                writer.writeheader()
            writer.writerow(row)


def _rewrite_csv_with_header(path: Path, header: list):
    """Rewrite a CSV with an extended header, keeping every existing row aligned."""
    with path.open("r", newline="", encoding="utf-8") as rf:
        rows = list(csv.reader(rf))
    old = rows[0] if rows else []
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as wf:
        w = csv.writer(wf)
        w.writerow(header)
        for r in rows[1:]:
            rec = dict(zip(old, r))
            w.writerow([rec.get(c, "") for c in header])
    os.replace(tmp, path)


ACTIVITY_FIELDS = ["Time", "MsgID", "Stage", "Symbol", "Detail"]


def _activity(stage: str, detail: str, msg_id="", symbol="", level=logging.INFO):
    """One line per pipeline step -> telegram_bridge.log + telegram_activity.csv."""
    detail = str(detail).replace("\n", " ").strip()
    logger.log(level, "[%s] msg=%s %s %s", stage, msg_id or "-", symbol or "", detail)
    try:
        _append_csv(ACTIVITY_CSV, {
            "Time": _now().isoformat(timespec="seconds"), "MsgID": msg_id or "",
            "Stage": stage, "Symbol": symbol or "", "Detail": detail[:600],
        }, ACTIVITY_FIELDS)
    except Exception:
        logger.exception("Could not write telegram_activity.csv")


MESSAGE_FIELDS = ["MessageID", "Time", "Chat", "Message", "Status", "Confidence", "Reason"]


def _save_message(message: str, chat: str, status: str, confidence: str = "", reason: str = "", msg_id=""):
    _append_csv(MESSAGES_CSV, {
        "MessageID": msg_id or "",
        "Time": _now().isoformat(timespec="seconds"),
        "Chat": chat, "Message": message.replace("\n", " "),
        "Status": status, "Confidence": confidence, "Reason": reason,
    }, MESSAGE_FIELDS)


ORDER_FIELDS = ["Time", "Mode", "Chat", "MsgID", "OrderID", "GTTOrderID", "Symbol", "Strike", "Call/Put",
                "Action", "Trigger", "Quantity", "Lots", "Entry", "SL", "T1", "T2", "T3",
                "AIConfidence", "Status", "Note"]


def _save_order(row: dict):
    base = {k: "" for k in ORDER_FIELDS}
    base.update(row)
    base["Time"] = base.get("Time") or _now().isoformat(timespec="seconds")
    _append_csv(ORDERS_CSV, base, ORDER_FIELDS)


# ============================================================ dashboard feed
def _feed_upsert(group_id, group_name, msg_id, stamp, text, default_status="RECEIVED", **fields):
    """Keep telegram_feed.json = the chat as the dashboard shows it (newest last)."""
    with _FEED_LOCK:
        data = _read_json(FEED_FILE, {})
        if str(data.get("group_id")) != str(group_id):
            data = {"group_id": group_id, "group": group_name, "messages": []}
        rows = {int(r.get("id") or 0): r for r in data.get("messages", [])}
        row = rows.get(int(msg_id or 0)) or {
            "id": int(msg_id or 0), "Time": stamp, "Chat": group_name, "Message": text,
            "Status": default_status, "Confidence": "", "Reason": "",
        }
        for k, v in fields.items():
            if v is not None:
                row[k] = v
        rows[int(msg_id or 0)] = row
        ordered = [rows[k] for k in sorted(rows)][-FEED_KEEP:]
        data.update({"group_id": group_id, "group": group_name, "messages": ordered,
                     "updated": _now().isoformat(timespec="seconds")})
        _write_json(FEED_FILE, data)


def _feed_status(msg_id, status, confidence="", reason=""):
    if not msg_id:
        return
    with _FEED_LOCK:
        data = _read_json(FEED_FILE, {})
        changed = False
        for row in data.get("messages", []):
            if int(row.get("id") or 0) == int(msg_id):
                row["Status"], row["Confidence"], row["Reason"] = status, str(confidence or ""), str(reason or "")
                changed = True
        if changed:
            data["updated"] = _now().isoformat(timespec="seconds")
            _write_json(FEED_FILE, data)


# ============================================================ signal parsing
@dataclass
class Signal:
    symbol: str
    option_type: str               # CALL / PUT
    strike: float
    entry: float
    stop_loss: Optional[float] = None
    targets: List[float] = field(default_factory=list)
    trigger: Optional[str] = None  # ABOVE / BELOW / NEAR / None
    source: str = "PARSER"

    def label(self):
        return f"{self.symbol} {int(self.strike) if float(self.strike).is_integer() else self.strike} {'CE' if self.option_type == 'CALL' else 'PE'}"


_NUM = r"(\d+(?:\.\d+)?)"
_SYMBOL_RE = re.compile(r"(?<![A-Z])(BANK\s*NIFTY|NIFTY\s*BANK|BNF|NIFTY(?:\s*50)?|SENSEX)(?![A-Z])")
_OPT_RE = re.compile(r"(?<![\d.])(\d{4,6})\s*(CE|PE|CALLS?|PUTS?)(?![A-Z])")
_OPT_RE2 = re.compile(r"(?<![A-Z])(CE|PE|CALL|PUT)\s*(\d{4,6})(?![\d.])")
_TYPE_ONLY_RE = re.compile(r"(?<![A-Z])(CE|PE|CALLS?|PUTS?)(?![A-Z])")
_SL_RE = re.compile(r"(?<![A-Z])(?:SL|STOP\s*-?\s*LOSS|STOPLOSS)(?![A-Z])\s*[:=\-]?\s*(?:@|AT|BELOW)?\s*[:=\-]?\s*" + _NUM)
_TN_RE = re.compile(r"(?<![A-Z])T\s*([1-5])(?![0-9])\s*[:=\-]?\s*" + _NUM)
_TGT_RE = re.compile(r"(?<![A-Z])(?:TARGETS?|TGTS?|TRGT|TP)(?![A-Z])\s*[:=\-]?\s*((?:\d+(?:\.\d+)?\+?\s*(?:[/,&\-]|AND|\s)\s*)*\d+(?:\.\d+)?)")
_ENTRY_RE = re.compile(
    r"(?:(?<![A-Z])(ONLY\s+ABOVE|ABOVE|ABV|BUY|NEAR|AROUND|ENTRY|ENTER|CMP|BELOW)(?![A-Z])|@)"
    r"\s*[:=\-]?\s*(?:(ABOVE|ABV|NEAR|AROUND|AT|BELOW)\s*)?[:=@\-]?\s*" + _NUM +
    r"(?:\s*(?:-|TO|/)\s*" + _NUM + r")?")
_AFTER_STRIKE_RE = re.compile(r"__STRIKE__\s*[:=@\-]?\s*" + _NUM + r"(?:\s*(?:-|TO|/)\s*" + _NUM + r")?")
_UPDATE_RE = re.compile(r"(?<![A-Z])(HIT|DONE|ACHIEVED|BOOKED|BOOK|TRAIL|TRAILING|EXIT|EXITED|CLOSED?|CANCEL(?:LED)?|RUNNING|SAFE|COST)(?![A-Z])")
_MONTHS = r"JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|SEPT|OCT|NOV|DEC"


def _normalise(text: str) -> str:
    t = (text or "").upper()
    t = t.replace("₹", " ").replace("RS.", " ").replace("–", "-").replace("—", "-")
    t = re.sub(r"[^\x00-\x7F]+", " ", t)                      # emojis etc.
    t = re.sub(r"(?<!\d)(\d{1,2}),(\d{3})(?!\d)", r"\1\2", t)   # 25,000 -> 25000
    t = re.sub(r"\b\d{1,2}:\d{2}\b", " ", t)                    # clock times
    t = re.sub(r"\b\d{1,2}\s*(?:ST|ND|RD|TH)?\s*(?:" + _MONTHS + r")[A-Z]*\b", " ", t)   # 30 SEP expiry
    t = re.sub(r"\b(?:" + _MONTHS + r")[A-Z]*\s*\d{1,2}\b", " ", t)
    t = re.sub(r"(?<![A-Z])(?:TARGET|TGT|TG|TP)\s*-?\s*([1-5])\s*[:=).\-]\s*", r" T\1 ", t)  # TARGET 1: 140 -> T1 140
    t = re.sub(r"(?<![A-Z])([1-5])(?:ST|ND|RD|TH)\s*(?:TARGET|TGT)(?![A-Z])\s*[:=\-]?\s*", r" T\1 ", t)
    return re.sub(r"[ \t]+", " ", t)


def _canonical_symbol(raw: str) -> Optional[str]:
    s = raw.replace(" ", "")
    if s in ("BANKNIFTY", "NIFTYBANK", "BNF"):
        return "BANKNIFTY"
    if s.startswith("NIFTY"):
        return "NIFTY"
    if s == "SENSEX":
        return "SENSEX"
    return None


def _opt_type(raw: str) -> str:
    return "CALL" if raw.startswith("C") else "PUT"


def parse_signal(text: str):
    """Return (Signal|None, info dict).

    info["kind"]: NOT_SIGNAL | UPDATE | SELL | INCOMPLETE | COMPLETE | INVALID
    """
    t = _normalise(text)
    info = {"kind": "NOT_SIGNAL", "missing": [], "reason": ""}
    sym_m = _SYMBOL_RE.search(t)
    has_type = bool(_TYPE_ONLY_RE.search(t))
    if not sym_m or not has_type:
        info["reason"] = "No NIFTY/BANKNIFTY/SENSEX option (CE/PE) in the message."
        return None, info
    symbol = _canonical_symbol(sym_m.group(1))

    has_buy = re.search(r"(?<![A-Z])BUY(?![A-Z])", t) is not None
    if re.search(r"(?<![A-Z])SELL(?![A-Z])", t) and not has_buy:
        info.update(kind="SELL", reason="SELL/short option signal -- this system opens BUY-only option trades.")
        return None, info

    strike = opt_type = None
    work = t
    m = _OPT_RE.search(t)
    if m:
        strike, opt_type = float(m.group(1)), _opt_type(m.group(2))
        work = t[:m.start()] + " __STRIKE__ " + t[m.end():]
    else:
        m = _OPT_RE2.search(t)
        if m:
            strike, opt_type = float(m.group(2)), _opt_type(m.group(1))
            work = t[:m.start()] + " __STRIKE__ " + t[m.end():]
    if opt_type is None:
        tm = _TYPE_ONLY_RE.search(t)
        opt_type = _opt_type(tm.group(1)) if tm else None

    # Stop loss
    sl = None
    slm = _SL_RE.search(work)
    if slm:
        sl = float(slm.group(1))
    sl_span = slm.span() if slm else None

    # Targets (T1 140 T2 160  or  TARGET 140/160/200)
    targets = []
    for tm_ in _TN_RE.finditer(work):
        targets.append((int(tm_.group(1)), float(tm_.group(2))))
    targets = [v for _, v in sorted(targets)]
    tgt_span = None
    if not targets:
        tg = _TGT_RE.search(work)
        if tg:
            targets = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", tg.group(1))]
            tgt_span = tg.span()

    # Entry (first entry keyword + number that is not the SL/target number)
    entry = None
    trigger = None
    for em in _ENTRY_RE.finditer(work):
        if sl_span and sl_span[0] <= em.start() < sl_span[1]:
            continue
        if tgt_span and tgt_span[0] <= em.start() < tgt_span[1]:
            continue
        entry = float(em.group(3))
        kw = (em.group(2) or em.group(1) or "@").replace("ONLY ", "")
        trigger = {"ABOVE": "ABOVE", "ABV": "ABOVE", "BELOW": "BELOW",
                   "NEAR": "NEAR", "AROUND": "NEAR", "CMP": "NEAR", "AT": "NEAR", "@": "NEAR"}.get(kw)
        break
    if entry is None:
        am = _AFTER_STRIKE_RE.search(work)
        if am:
            entry = float(am.group(1))

    is_update = _UPDATE_RE.search(t) is not None
    if is_update and not (has_buy and sl is not None and entry is not None):
        info.update(kind="UPDATE", reason="Looks like a follow-up update (target/SL hit, exit, trail), not a new entry.")
        return None, info

    missing = [name for name, val in (("symbol", symbol), ("strike", strike), ("CE/PE", opt_type),
                                      ("entry", entry)) if val is None]
    if missing:
        info.update(kind="INCOMPLETE", missing=missing,
                    reason="Looks like an option signal but missing: " + ", ".join(missing))
        return None, info

    sig = Signal(symbol=symbol, option_type=opt_type, strike=strike, entry=entry, stop_loss=sl,
                 targets=targets, trigger=trigger)
    ok, why = _validate_signal(sig)
    if not ok:
        info.update(kind="INVALID", reason=why)
        return None, info
    info.update(kind="COMPLETE", reason="All fields parsed from the message.")
    return sig, info


def _validate_signal(sig: Signal):
    if sig.symbol not in INSTRUMENTS:
        return False, f"Unsupported symbol {sig.symbol}."
    if sig.option_type not in ("CALL", "PUT"):
        return False, "Option type must be CE/CALL or PE/PUT."
    if not sig.strike or sig.strike < 1000:
        return False, f"Strike {sig.strike} does not look like an index option strike."
    if not (sig.entry and sig.entry > 0):
        return False, "Entry price missing."
    # Telegram SL/targets are informational inputs. The Telegram-only AI flow
    # calculates execution SL/T1/T2 from the fixed entry and capital rules.
    if sig.stop_loss is not None and not (0 < sig.stop_loss < sig.entry):
        return False, f"Message SL {sig.stop_loss} is invalid for a BUY entry at {sig.entry}."
    sig.targets = sorted({float(t) for t in sig.targets if float(t) > sig.entry})
    return True, "OK"


def _ladder(entry: float, targets: List[float]):
    """T1/T2/T3 for the shared exit engine (T2 = final target)."""
    ts = sorted(t for t in targets if t > entry)
    if not ts:
        return None
    if len(ts) == 1:
        t2 = _tick(ts[0])
        t1 = _tick(entry + 0.7 * (t2 - entry))           # same 70%-of-T2 rule the AI Trader uses
        if not (entry < t1 < t2):
            t1 = _tick((entry + t2) / 2)
        return t1, t2, None
    return _tick(ts[0]), _tick(ts[1]), (_tick(ts[2]) if len(ts) > 2 else None)


# ============================================================ Telegram-only AI (Gemini)
class TelegramAIPlan(BaseModel):
    is_new_trade_signal: bool = False
    symbol: Optional[Literal["NIFTY", "BANKNIFTY", "SENSEX"]] = None
    option_type: Optional[Literal["CALL", "PUT"]] = None
    strike: Optional[float] = None
    action: Optional[Literal["BUY", "SELL"]] = None
    entry_price: Optional[float] = None
    entry_condition: Optional[Literal["ABOVE", "BELOW", "NEAR"]] = None
    message_targets: List[float] = Field(default_factory=list)
    calculated_stop_loss: Optional[float] = None
    calculated_target_price_1: Optional[float] = None
    calculated_target_price_2: Optional[float] = None
    calculation_reason: str = ""


TELEGRAM_GEMINI_INSTRUCTION = """You are the Telegram Trade Calculator for Trade Master.
This is a SEPARATE Telegram-only flow. Do not use the main Trade Master AI prompt,
market-direction gate, confidence gate, option-chain analysis, or TAKE/SKIP logic.
Make exactly the calculation requested below from the Telegram message and the
provided deterministic inputs.

HARD RULES
1. The Telegram message ENTRY is FIXED. Never change, reprice, average, or estimate
   the entry. If an entry was parsed and supplied as fixed_entry_price, return exactly
   that number.
2. This is BUY-only for index options. BUY CALL or BUY PUT only.
3. The FINAL T2 profit objective is 4% of the latest current balance, translated
   into option-premium movement using the exact maximum quantity affordable from
   the available capital.
4. T1 is exactly 50% of the final T2 price path from entry. T2 is the final target.
5. At 30% of the entry-to-T2 path, the protective SL becomes active. For a BUY,
   move the protective SL to the fixed entry price (breakeven).
6. The INITIAL SL risk budget is the supplied recovery_budget_rupees. That budget is
   80% of the latest winning NET profit when a winning trade exists; otherwise it is
   the normal first-trade loss budget. The execution engine is the final authority.
7. The Telegram message may contain one or more target prices. Calculate the required
   option-price movement for the 4% profit first. If that required movement is MORE
   than the message's usable target movement, do not extend beyond the Telegram target:
   use the highest usable Telegram target as final T2. Otherwise use the calculated
   4% T2. In either case, T1 is exactly half of the final T2 movement.
8. The Telegram message SL is NOT the execution SL. The initial SL is calculated from
   the recovery_budget_rupees and exact quantity. The message SL may be reported as
   an input only.
9. Do not invent missing symbol, strike, option type or entry. If the message is not
   a new trade signal, set is_new_trade_signal=false.
10. Do not call or reason about market data. This call is only message parsing + the
    Telegram exit/risk calculation.

CALCULATION
- target_profit_rupees = current_balance * 0.04
- target_move = target_profit_rupees / quantity
- raw_t2 = fixed_entry_price + target_move for BUY
- message_move = highest_usable_message_target - fixed_entry_price
- if target_move > message_move: final_t2 = highest_usable_message_target
  else: final_t2 = raw_t2
- t1 = entry + 0.50 * (final_t2 - entry)
- protective_sl_trigger = entry + 0.30 * (final_t2 - entry)
- protective_sl = entry when protective_sl_trigger is reached
- initial_sl = entry - (recovery_budget_rupees / quantity), rounded to the supplied
  tick size, without ever reaching/exceeding entry.
Return JSON only.
"""


def _ai_telegram_plan(payload: dict):
    """ONE Gemini call for the Telegram flow. Never invokes the main AI prompt."""
    from gemini_engine import generate_structured
    return generate_structured(
        TELEGRAM_GEMINI_INSTRUCTION, payload, TelegramAIPlan, 1000, retries=0
    )


# ============================================================ Telegram AI idempotency
_TELEGRAM_AI_DB = BASE / "telegram_ai_calls.sqlite3"
_TELEGRAM_AI_DB_LOCK = threading.Lock()

def _claim_telegram_ai_call(msg_id) -> bool:
    """Atomically reserve one Gemini calculation for a Telegram message ID.

    This survives dashboard refreshes/restarts and also protects against two
    bridge processes racing on the same Telegram event/poll message.
    """
    if not msg_id:
        return True
    with _TELEGRAM_AI_DB_LOCK:
        conn = sqlite3.connect(str(_TELEGRAM_AI_DB), timeout=10)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS ai_calls (msg_id TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
            cur = conn.execute("INSERT OR IGNORE INTO ai_calls(msg_id, created_at) VALUES (?, ?)",
                               (str(msg_id), _now().isoformat(timespec="seconds")))
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()


def _telegram_exit_plan(entry: float, balance: float, quantity: int, message_targets: list,
                        recovery_budget: float, tick: float = 0.05):
    """Deterministic hard check of the Telegram Gemini calculation rules."""
    entry = float(entry); balance = float(balance); quantity = int(quantity)
    recovery_budget = float(recovery_budget)
    if entry <= 0 or balance <= 0 or quantity <= 0 or recovery_budget <= 0:
        return None
    tick = max(float(tick or 0.05), 0.05)
    target_profit = round(balance * 0.04, 2)
    raw_t2 = entry + target_profit / quantity
    usable = sorted({float(x) for x in (message_targets or []) if float(x) > entry})
    message_cap = usable[-1] if usable else None
    final_t2 = min(raw_t2, message_cap) if message_cap is not None else raw_t2
    t2 = round(round(final_t2 / tick) * tick, 2)
    if t2 <= entry:
        return None
    # Telegram ladder: T1 is exactly half of the total T2 movement.
    t1 = round(round((entry + 0.50 * (t2 - entry)) / tick) * tick, 2)
    # At 30% progress toward T2, activate a protective breakeven SL.
    protective_sl_trigger = round(
        round((entry + 0.30 * (t2 - entry)) / tick) * tick, 2
    )
    # Recovery stop: 80% of last winning NET profit (or first-trade budget).
    distance = recovery_budget / quantity
    # Floor the risk distance to a valid tick so the theoretical loss never
    # exceeds the supplied recovery/first-trade rupee budget.
    risk_ticks = int(distance / tick)
    sl = round(entry - (risk_ticks * tick), 2)
    if sl <= 0 or sl >= entry or not (sl < entry < t1 < t2):
        return None
    return {
        "target_profit_rupees": target_profit,
        "raw_t2": round(raw_t2, 2),
        "message_target_cap": message_cap,
        "target_price_1": t1,
        "target_price_2": t2,
        "target_price_3": None,
        "stop_loss": sl,
        "protective_sl_trigger_price": protective_sl_trigger,
        "protective_sl_price": round(entry, 2),
        # Keep the existing key for compatibility with Telegram plan consumers.
        "pre_t2_lock_price": protective_sl_trigger,
        "recovery_budget_rupees": round(recovery_budget, 2),
        "quantity": quantity,
    }


# ============================================================ market data
_CONTRACT_CACHE = {}
_EXPIRY_RESOLVERS = {}


def _ensure_upstox():
    from token_manager import ensure_token
    return ensure_token()


def _active_expiry(symbol: str):
    from expiry_resolver import ExpiryResolver
    cfg = INSTRUMENTS[symbol]
    resolver = _EXPIRY_RESOLVERS.get(symbol)
    if resolver is None:
        resolver = ExpiryResolver(symbol, cfg["instrument_key"], cfg.get("expiry"))
        _EXPIRY_RESOLVERS[symbol] = resolver
    return resolver.get_active_expiry()


def _resolve_contract(underlying_key: str, expiry: str, strike: float, option_type: str):
    key = (underlying_key, expiry, float(strike), option_type)
    if key in _CONTRACT_CACHE:
        return _CONTRACT_CACHE[key]
    from broker import find_option_instrument_key
    contract = find_option_instrument_key(underlying_key, expiry, float(strike), option_type)
    if contract:
        _CONTRACT_CACHE[key] = contract
    return contract


def _ltp(instrument_key: str):
    try:
        from broker import get_live_ltp
        return get_live_ltp(instrument_key)
    except Exception as exc:
        logger.warning("LTP fetch failed for %s: %s", instrument_key, exc)
        return None


def _candles_from_state(symbol: str):
    raw = _read_json(BASE / "candle_state" / f"{symbol}.json", None)
    candles = raw.get("candles") if isinstance(raw, dict) else raw
    return candles or []


def _candles_from_upstox(symbol: str):
    if requests is None:
        return []
    token = os.environ.get("UPSTOX_ACCESS_TOKEN", "")
    if not token:
        return []
    key = quote(INSTRUMENTS[symbol]["instrument_key"], safe="")
    url = f"https://api.upstox.com/v3/historical-candle/intraday/{key}/minutes/5"
    try:
        r = requests.get(url, headers={"Accept": "application/json", "Authorization": f"Bearer {token}"}, timeout=8)
        if not r.ok:
            logger.warning("Intraday candle fetch HTTP %s for %s", r.status_code, symbol)
            return []
        rows = ((r.json() or {}).get("data") or {}).get("candles") or []
        out = [{"start": c[0], "open": c[1], "high": c[2], "low": c[3], "close": c[4]} for c in rows]
        out.sort(key=lambda c: str(c["start"]))
        return out
    except Exception as exc:
        logger.warning("Intraday candle fetch failed for %s: %s", symbol, exc)
        return []


def _candle_age_seconds(candle) -> Optional[float]:
    try:
        stamp = datetime.fromisoformat(str(candle.get("start")).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=IST)
        return (_now() - stamp.astimezone(IST)).total_seconds()
    except Exception:
        return None


def _ema(values, period):
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return round(ema, 2)


def _index_snapshot(symbol: str):
    """Fresh 5-minute index candles: the AI Trader's candle file if fresh,
    otherwise straight from Upstox (so this works even when the AI bot is off)."""
    candles = _candles_from_state(symbol)
    source = "bot candle_state"
    age = _candle_age_seconds(candles[-1]) if candles else None
    if not candles or age is None or age > 12 * 60:
        fetched = _candles_from_upstox(symbol)
        if fetched:
            candles, source = fetched, "Upstox intraday API"
            age = _candle_age_seconds(candles[-1])
    if not candles:
        return None, "No index candle data available (AI bot candle file stale and Upstox intraday fetch failed)."
    if age is None or age > 12 * 60:
        return None, (f"Index data is stale (last 5-min candle {age or 0:.0f}s old) and a fresh Upstox "
                      f"intraday fetch failed -- not trading on old data.")
    today = _now().date().isoformat()
    todays = [c for c in candles if str(c.get("start", "")).startswith(today)] or candles[-75:]
    closes = [float(c["close"]) for c in candles[-120:]]
    index_ltp = _ltp(INSTRUMENTS[symbol]["instrument_key"]) or float(candles[-1]["close"])
    snap = {
        "symbol": symbol,
        "data_source": source,
        "last_candle_age_seconds": round(age, 0) if age is not None else None,
        "index_ltp": index_ltp,
        "day_open": float(todays[0]["open"]),
        "day_high": max(float(c["high"]) for c in todays),
        "day_low": min(float(c["low"]) for c in todays),
        "change_from_open": round(index_ltp - float(todays[0]["open"]), 2),
        "ema9_5m": _ema(closes, 9),
        "ema21_5m": _ema(closes, 21),
        "last_24_candles_5m": candles[-24:],
    }
    return snap, None


# ============================================================ shared risk rules
def _today_realized_from_history():
    """Today's closed trades from trade_history.csv (written by BOTH the AI
    Trader and Telegram paper trades) -> (net_pnl, trades, consecutive_losses)."""
    path = BASE / "trade_history.csv"
    ddmm = _now().strftime("%d-%m")
    pnl, trades, streak = 0.0, 0, 0
    if not path.exists():
        return pnl, trades, streak
    try:
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if str(row.get("Date", "")).strip() != ddmm:
                    continue
                try:
                    v = float(row.get("P&L") or 0)
                except ValueError:
                    continue
                pnl += v
                trades += 1
                streak = streak + 1 if v < 0 else 0
    except Exception:
        logger.exception("Could not read trade_history.csv")
    return round(pnl, 2), trades, streak


def _shared_daily_guard():
    """Same daily stops as the AI Trader (Settings -> Global Risk Management)."""
    from risk_management import max_daily_loss_amount, daily_target_amount, daily_max_loss_amount
    from config import MAX_CONSECUTIVE_LOSSES
    pnl, trades, streak = _today_realized_from_history()
    target = daily_target_amount()
    fixed_loss = daily_max_loss_amount()
    pct_loss = max_daily_loss_amount()
    if target > 0 and pnl >= target:
        return False, f"Today's target ₹{target:,.2f} already reached (today's P&L ₹{pnl:,.2f})."
    if fixed_loss > 0 and pnl <= -fixed_loss:
        return False, f"Today's max loss ₹{fixed_loss:,.2f} reached (today's P&L ₹{pnl:,.2f})."
    if pct_loss > 0 and pnl <= -pct_loss:
        return False, f"Daily loss limit ₹{pct_loss:,.2f} reached (today's P&L ₹{pnl:,.2f})."
    if MAX_CONSECUTIVE_LOSSES and streak >= MAX_CONSECUTIVE_LOSSES:
        return False, f"{streak} consecutive losing trades today (limit {MAX_CONSECUTIVE_LOSSES})."
    return True, f"OK (today's P&L ₹{pnl:,.2f}, {trades} trades)"


def _min_confidence() -> float:
    from risk_management import effective_min_confidence
    return float(effective_min_confidence())


def _free_capital():
    """(free_capital, total_capital, used_capital, source).

    PAPER: capital.csv minus the capital locked in every open paper position
           (AI Trader + Telegram, all indices).
    LIVE : Upstox available funds (falls back to capital.csv if Upstox does not answer).
    Waiting (not yet entered) orders do NOT lock capital.
    """
    from capital_manager import get_current_capital
    total = float(get_current_capital())
    if TRADING_MODE == "LIVE":
        try:
            from broker import get_available_funds
            funds = get_available_funds()
        except Exception:
            funds = None
        if funds is not None:
            return float(funds), total, max(0.0, total - float(funds)), "Upstox available funds"
        return total, total, 0.0, "capital.csv (Upstox funds unavailable)"
    used = 0.0
    try:
        from paper_trading import get_open_position
        for sym in INSTRUMENTS:
            pos = get_open_position(sym)
            if pos:
                used += float(pos.get("entry_price") or 0) * int(pos.get("lots") or 0) * int(pos.get("lot_size") or 0)
    except Exception:
        logger.exception("Could not read open paper positions for capital check")
    return max(0.0, total - used), total, round(used, 2), "capital.csv minus open paper trades"


def _shared_sizing(entry: float, stop_loss: float, lot_size: int):
    """Telegram sizing using the same capital/recovery rules as the main trader.

    The supplied stop is treated as a proposed/AI-calculated value only. The
    execution stop is always recalculated from the active rupee budget: 80% of
    the latest winning NET profit, or the normal first-trade budget when no win
    exists. Whole lots are maximized subject to capital and tick-sized risk.
    """
    from capital_manager import get_current_capital
    from profit_recovery import current_recovery_profit, recovery_stop_for_lots
    from risk_management import _risk_params, _max_loss_per_trade_rupees

    capital, _total, _used, _src = _free_capital()   # only FREE capital can buy new lots
    recovery = float(current_recovery_profit() or 0.0)
    budget = recovery if recovery > 0 else float(_max_loss_per_trade_rupees(_risk_params()))
    budget_label = "80% of latest winning NET profit (recovery SL)" if recovery > 0 else "Settings max loss per trade"
    entry, lot_size = float(entry), int(lot_size)
    if entry <= 0 or lot_size <= 0 or capital <= 0 or budget <= 0:
        return None, "Invalid capital / entry / lot size / risk budget.", {"capital": capital, "budget": budget}

    capital_per_lot = round(entry * lot_size, 2)
    max_lots_capital = int(capital // capital_per_lot) if capital_per_lot > 0 else 0
    max_lots_budget = int(budget // (0.05 * lot_size))
    lots = min(max_lots_capital, max_lots_budget)
    if lots < 1:
        return None, (f"Free capital ₹{capital:,.2f} ({_src}; ₹{_used:,.2f} in open trades) / risk budget cannot "
                      f"support one {lot_size}-unit lot at entry ₹{entry:.2f}."), {
            "capital": capital, "budget": budget, "budget_label": budget_label,
        }

    sl = recovery_stop_for_lots(entry, "BUY", lots, lot_size)
    if sl is None:
        # First-trade budget has no recovery anchor, so calculate the exact
        # tick-sized stop directly.
        distance = int(budget / (0.05 * lots * lot_size)) * 0.05
        sl = round(entry - distance, 2)
    sl = _tick(sl)
    risk_per_unit = max(0.0, entry - sl)
    monetary_risk = round(risk_per_unit * lots * lot_size, 2)
    if not (0 < sl < entry) or monetary_risk > budget + 0.01:
        return None, f"Could not create a valid tick-sized SL within ₹{budget:,.2f} risk budget.", {
            "capital": capital, "budget": budget, "budget_label": budget_label,
        }
    sizing = {
        "lots": lots, "lot_size": lot_size, "quantity": lots * lot_size,
        "capital_required": round(capital_per_lot * lots, 2),
        "monetary_risk": monetary_risk, "risk_per_lot": round(risk_per_unit * lot_size, 2),
        "max_risk_allowed": round(budget, 2), "capital_available": capital,
        "capital_required_per_lot": capital_per_lot, "stop_loss": sl,
    }
    info = {
        "capital": capital, "budget": round(budget, 2), "budget_label": budget_label,
        "sl_adjusted": abs(float(stop_loss or sl) - sl) > 0.001,
        "original_sl": float(stop_loss or sl),
        "recovery_profit": recovery,
    }
    return sizing, None, info


def _telegram_planning_quantity(entry: float, capital: float, lot_size: int, recovery_budget: float) -> int:
    """Maximum Telegram quantity affordable from available capital.

    recovery_budget is retained in the signature for compatibility, but it does
    not reduce quantity: the Telegram 4% target is based on the maximum quantity
    that the available capital can actually purchase.
    """
    try:
        capital_per_lot = float(entry) * int(lot_size)
        max_capital_lots = int(float(capital) // capital_per_lot)
        return max(0, max_capital_lots * int(lot_size))
    except (TypeError, ValueError, ZeroDivisionError):
        return 0


def _in_entry_window():
    now = _now()
    if now.weekday() >= 5:
        return False, "Weekend -- market closed."
    if now.time() < MARKET_OPEN:
        return False, "Market not open yet (opens 09:15 IST)."
    if now.time() >= ENTRY_CUTOFF:
        return False, f"New entries blocked after {ENTRY_CUTOFF.strftime('%H:%M')} IST (same cut-off as the AI Trader)."
    return True, "OK"


# ============================================================ duplicates / pending
_RECENT_SIGNALS = {}


def _is_duplicate(sig: Signal) -> bool:
    key = (sig.symbol, float(sig.strike), sig.option_type, round(float(sig.entry), 1))
    now = time.time()
    for k in [k for k, ts in _RECENT_SIGNALS.items() if now - ts > DUPLICATE_WINDOW_MINUTES * 60]:
        _RECENT_SIGNALS.pop(k, None)
    if key in _RECENT_SIGNALS:
        return True
    _RECENT_SIGNALS[key] = now
    return False


def _load_pending():
    data = _read_json(PENDING_FILE, [])
    return data if isinstance(data, list) else []


def _save_pending(rows):
    _write_json(PENDING_FILE, rows)


# ============================================================ execution
def _paper_open(p: dict, fill_ltp: float):
    """Open a PAPER trade through the shared paper_trading engine."""
    from paper_trading import open_trade_position, get_open_position
    symbol = p["symbol"]
    if get_open_position(symbol) is not None:
        return None, f"{symbol} already has an open position -- one position per index."
    entry = float(fill_ltp)
    ladder = _ladder(entry, p["targets"])
    if ladder is None:
        return None, f"Fill price {entry} is already at/above every target."
    t1, t2, t3 = ladder
    sizing, err, info = _shared_sizing(entry, float(p["stop_loss"]), int(p["lot_size"]))
    if err:
        return None, err
    sl = sizing["stop_loss"]
    if not (sl < entry < t1 < t2):
        return None, f"Invalid ladder at fill: SL {sl} / entry {entry} / T1 {t1} / T2 {t2}."
    decision = SimpleNamespace(
        decision="BUY", entry_price=entry, stop_loss=sl, target_price=t2,
        target_price_1=t1, target_price_2=t2, target_price_3=t3,
        selected_strike=float(p["strike"]), option_type=p["option_type"],
        confidence_score=float(p.get("confidence") or 0), strategy_used="TELEGRAM_SIGNAL",
        risk_reward_ratio=round((t2 - entry) / max(entry - sl, 0.01), 2),
        reasons=[f"Telegram signal from {p.get('chat', 'Telegram')} (msg {p.get('msg_id')})",
                 f"AI confidence {p.get('confidence')}%"] + list(p.get("ai_reasons") or [])[:2],
    )
    position = open_trade_position(
        symbol, decision, sizing, expiry=p["expiry"],
        underlying_instrument_key=INSTRUMENTS[symbol]["instrument_key"],
    )
    if not position:
        return None, "paper_trading.open_trade_position refused the trade (see telegram_bridge.log)."
    # Tag the position so the bridge knows it owns it (for exits when the AI bot is off).
    try:
        path = BASE / f"open_position_{symbol}.json"
        if not path.exists():
            path = Path(f"open_position_{symbol}.json")
        pos = json.loads(path.read_text(encoding="utf-8"))
        pos.update({"source": "TELEGRAM", "telegram_msg_id": p.get("msg_id"),
                    "option_instrument_key": p.get("instrument_key")})
        path.write_text(json.dumps(pos, indent=2), encoding="utf-8")
        position = pos
    except Exception:
        logger.exception("Could not tag Telegram position file")
    return {"position": position, "sizing": sizing, "info": info, "t1": t1, "t2": t2, "t3": t3}, None


def _trigger_for(sig_trigger: Optional[str], entry: float, ltp: Optional[float]) -> str:
    if sig_trigger in ("ABOVE", "BELOW"):
        return sig_trigger
    if ltp is None:
        return "ABOVE"
    band = entry * IMMEDIATE_BAND_PCT / 100.0
    if abs(ltp - entry) <= band:
        return "IMMEDIATE"
    return "ABOVE" if ltp < entry else "BELOW"


def _trigger_met(trigger: str, entry: float, ltp: float) -> bool:
    band = entry * IMMEDIATE_BAND_PCT / 100.0
    if trigger == "ABOVE":
        return ltp >= entry
    if trigger == "BELOW":
        return ltp <= entry
    return abs(ltp - entry) <= band


def _execute_live_gtt(p: dict, ltp: Optional[float]):
    from broker import place_gtt_order
    entry = float(p["entry"])
    ladder = _ladder(entry, p["targets"])
    if ladder is None:
        return None, "No target above entry."
    t1, t2, t3 = ladder
    sizing, err, info = _shared_sizing(entry, float(p["stop_loss"]), int(p["lot_size"]))
    if err:
        return None, err
    trigger = _trigger_for(p.get("trigger"), entry, ltp)
    result = place_gtt_order(
        p["instrument_key"], "BUY", sizing["quantity"],
        entry, sizing["stop_loss"], t2, entry_trigger_type=trigger,
    )
    if not result:
        return None, "Upstox GTT placement failed (see telegram_bridge.log for the broker response)."
    return {"gtt": result, "sizing": sizing, "info": info, "t1": t1, "t2": t2, "t3": t3, "trigger": trigger}, None


# ============================================================ main pipeline
def process_message(text: str, chat: str = "Telegram", msg_id=None, received_at: Optional[str] = None):
    """Process one Telegram message. received_at = message time (ISO); the entry
    window of PENDING_ENTRY_MINUTES is counted from this moment."""
    msg_id = msg_id or ""
    try:
        received_dt = datetime.fromisoformat(received_at) if received_at else _now()
    except Exception:
        received_dt = _now()
    entry_deadline = received_dt + timedelta(minutes=PENDING_ENTRY_MINUTES)
    preview = (text or "").replace("\n", " ")[:160]
    _activity("FETCHED", f"New message from {chat}: {preview}", msg_id)

    def finish(status, reason, confidence="", symbol="", level=logging.INFO, stage=None, save=True):
        _activity(stage or status, reason, msg_id, symbol, level)
        _feed_status(msg_id, status, confidence, reason)
        _ntfy(status, reason, symbol)
        if save:
            _save_message(text, chat, status, str(confidence), reason, msg_id)
        return {"status": status, "reason": reason, "confidence": confidence}

    sig, info = parse_signal(text)
    kind = info["kind"]
    if kind in ("NOT_SIGNAL", "UPDATE"):
        return finish("IGNORED", info["reason"], save=False)
    if kind in ("SELL", "INVALID"):
        return finish("REJECTED", info["reason"])

    # If the deterministic parser cannot identify the core signal fields, the
    # SAME single Gemini call must extract them and calculate the plan. There is
    # never a second extraction/validation call.
    if kind == "INCOMPLETE":
        _activity("SENT_TO_AI", "One Telegram-only Gemini request for core signal extraction + exit calculation: "
                  + ", ".join(info["missing"]), msg_id)
        if msg_id and not _claim_telegram_ai_call(msg_id):
            return finish("ALREADY_PROCESSED", "Telegram message already claimed by another worker; no second Gemini call.", save=False)
        payload = {
            "telegram_message": text,
            "fixed_entry_price": None,
            "parsed_signal": {"symbol": None, "option_type": None, "strike": None, "entry": None,
                              "entry_condition": None, "message_targets": []},
            "current_balance": None, "quantity": None, "recovery_budget_rupees": None,
        }
        ai_plan, err = _ai_telegram_plan(payload)
        if ai_plan is None:
            return finish("AI_ERROR", f"Telegram Gemini calculation failed: {err}", level=logging.WARNING)
        _activity("AI_RESPONSE", "Telegram-only plan: " + json.dumps(ai_plan.model_dump(), default=str), msg_id)
        if not ai_plan.is_new_trade_signal:
            return finish("IGNORED", "Gemini marked the message as not a new trade signal.", save=False)
        if ai_plan.action == "SELL":
            return finish("REJECTED", "Gemini identified a SELL signal; Telegram entries are BUY-only.")
        if not all([ai_plan.symbol, ai_plan.option_type, ai_plan.strike, ai_plan.entry_price]):
            return finish("REJECTED", "Gemini could not identify the required symbol, strike, CE/PE and entry.")
        sig = Signal(symbol=ai_plan.symbol, option_type=ai_plan.option_type, strike=float(ai_plan.strike),
                     entry=float(ai_plan.entry_price), stop_loss=None, targets=[float(x) for x in (ai_plan.message_targets or [])],
                     trigger=ai_plan.entry_condition, source="TELEGRAM_GEMINI")
        ok, why = _validate_signal(sig)
        if not ok:
            return finish("REJECTED", why)
        ai_calculation = ai_plan
    else:
        ai_calculation = None

    symbol = sig.symbol
    _activity("FORMAT_MATCH", f"{sig.label()} BUY entry {sig.entry} ({sig.trigger or 'no condition'}) "
              f"message targets {sig.targets} [via {sig.source}] | mode={TRADING_MODE}", msg_id, symbol)
    _feed_status(msg_id, "SIGNAL_FOUND", "", f"{sig.label()} @ {sig.entry} | message targets {sig.targets or 'none'}")

    if _is_duplicate(sig):
        return finish("DUPLICATE", f"Same signal already handled in the last {DUPLICATE_WINDOW_MINUTES} min.", symbol=symbol)

    ok, why = _in_entry_window()
    if not ok:
        return finish("MARKET_CLOSED", why + " Signal logged, not sent to Gemini.", symbol=symbol)

    ok, why = _shared_daily_guard()
    if not ok:
        return finish("RISK_BLOCKED", "Shared daily limit: " + why, symbol=symbol)

    # Waiting (not yet entered) orders never block a new trade. An OPEN trade
    # blocks only through capital: if it has used the capital, nothing is left
    # for a new lot (checked below). PAPER stores one position per index, so a
    # second PAPER trade on the SAME index cannot be held at the same time.
    if TRADING_MODE != "LIVE":
        from paper_trading import get_open_position
        if get_open_position(symbol) is not None:
            return finish("SKIPPED", f"{symbol} already has an open PAPER position (paper engine holds one per index).", symbol=symbol)

    try:
        _ensure_upstox()
    except Exception as exc:
        return finish("ERROR", f"Upstox token unavailable: {exc}", symbol=symbol, level=logging.ERROR)

    expiry = _active_expiry(symbol)
    if not expiry:
        return finish("ERROR", f"Could not resolve the active {symbol} expiry from Upstox.", symbol=symbol, level=logging.ERROR)
    underlying_key = INSTRUMENTS[symbol]["instrument_key"]
    contract = _resolve_contract(underlying_key, expiry, sig.strike, sig.option_type)
    if not contract:
        return finish("REJECTED", f"No Upstox contract for {sig.label()} expiry {expiry}.", symbol=symbol)
    option_ltp = _ltp(contract["instrument_key"])
    lot_size = int(contract["lot_size"])
    _activity("MARKET_DATA", f"Contract {contract['instrument_key']} expiry {expiry} lot {lot_size} option LTP {option_ltp}", msg_id, symbol)

    from capital_manager import get_current_capital
    from profit_recovery import current_recovery_profit
    from risk_management import _risk_params, _max_loss_per_trade_rupees
    balance = float(get_current_capital())
    free_cap, _tot, used_cap, cap_src = _free_capital()
    lot_cost = float(sig.entry) * lot_size
    if free_cap < lot_cost:
        return finish("RISK_BLOCKED", f"Capital in use by open trade(s): free ₹{free_cap:,.2f} ({cap_src}), "
                      f"used ₹{used_cap:,.2f}; one lot needs ₹{lot_cost:,.2f}. No trade.", symbol=symbol)
    recovery_budget = float(current_recovery_profit() or 0.0)
    if recovery_budget <= 0:
        recovery_budget = float(_max_loss_per_trade_rupees(_risk_params()))
    planning_qty = _telegram_planning_quantity(sig.entry, free_cap, lot_size, recovery_budget)
    if planning_qty <= 0:
        return finish("RISK_BLOCKED", f"No affordable Telegram quantity at entry ₹{sig.entry} with current capital/risk budget.", symbol=symbol)

    # DIRECT TRADE: a fully parsed message (symbol, strike, CE/PE, entry) goes
    # straight to the local calculation below. NO Gemini call, NO analysis, NO
    # confidence/market gate. Gemini is only used above for messages the parser
    # could not read (INCOMPLETE), and only to extract the fields.
    _activity("CALCULATING", f"Direct Telegram trade (no AI): fixed entry ₹{sig.entry}, balance ₹{balance:,.2f}, "
              f"qty {planning_qty}, lot {lot_size}, recovery budget ₹{recovery_budget:,.2f}, "
              f"message targets {sig.targets or 'none'}", msg_id, symbol)

    # Local hard calculation/verification. Gemini is the Telegram calculator,
    # but execution never trusts an incorrect model arithmetic result.
    levels = _telegram_exit_plan(sig.entry, balance, planning_qty, sig.targets, recovery_budget)
    if not levels:
        return finish("REJECTED", "Telegram target/SL rules could not produce a valid ordered plan.", symbol=symbol)

    # Apply message target cap exactly as requested. If 4% target would exceed
    # the explicit message target, the message target becomes the final T2.
    targets = [levels["target_price_1"], levels["target_price_2"]]
    sig.stop_loss = levels["stop_loss"]
    sig.targets = targets
    _activity("CALCULATED",
              f"Telegram exit plan: entry ₹{sig.entry} | initial SL ₹{levels['stop_loss']} "
              f"(budget ₹{levels['recovery_budget_rupees']:,.2f}) | T1 ₹{levels['target_price_1']} "
              f"| T2 ₹{levels['target_price_2']} | 80% lock ₹{levels['pre_t2_lock_price']} "
              f"| raw 4% T2 ₹{levels['raw_t2']} | message cap {levels['message_target_cap']}", msg_id, symbol)

    # Keep the Telegram trade self-contained: no main-AI confidence gate.
    plan = {
        "id": uuid.uuid4().hex[:10], "msg_id": msg_id, "chat": chat, "symbol": symbol,
        "strike": sig.strike, "option_type": sig.option_type, "entry": sig.entry,
        "stop_loss": levels["stop_loss"], "targets": targets, "trigger": sig.trigger,
        "expiry": expiry, "instrument_key": contract["instrument_key"], "lot_size": lot_size,
        "confidence": "", "ai_reasons": [
            "Direct Telegram trade: no AI call, no analysis, no confidence/R:R gate.",
            f"4% capital T2 calculation = ₹{levels['raw_t2']}; message target cap = {levels['message_target_cap'] or 'none'}.",
            f"T1 is 50% of T2 movement; 30% progress trigger = ₹{levels['protective_sl_trigger_price']} and protective SL = entry ₹{sig.entry}.",
            f"Initial SL uses ₹{levels['recovery_budget_rupees']:,.2f} recovery/first-trade budget.",
        ],
        "created": _now().isoformat(timespec="seconds"),
        "received_at": received_dt.isoformat(timespec="seconds"),
        "expires": entry_deadline.isoformat(timespec="seconds"),
        "pre_t2_lock_price": levels["pre_t2_lock_price"],
    }

    # Telegram trades are DIRECT: no Reward:Risk ratio gate, no confidence gate,
    # no market analysis. Only the calculation above (SL / T1 / T2 / qty) is used.
    # The R:R value is logged for information only and never blocks the trade.
    try:
        _rr = (levels["target_price_2"] - sig.entry) / max(sig.entry - levels["stop_loss"], 0.01)
        _activity("CALCULATED", f"Reward:Risk {_rr:.2f} (info only, not a gate)", msg_id, symbol)
    except Exception:
        pass

    if _now() >= entry_deadline:
        return finish("EXPIRED", f"More than {PENDING_ENTRY_MINUTES} min since the message was received "
                      f"({received_dt.strftime('%H:%M:%S')}); order not placed.", symbol=symbol)

    if TRADING_MODE == "LIVE":
        with _TRADE_LOCK:
            result, err = _execute_live_gtt(plan, option_ltp)
        if err:
            return finish("GTT_FAILED", err, symbol=symbol, level=logging.ERROR)
        s, inf = result["sizing"], result["info"]
        _activity("SIZED", f"{s['lots']} lot(s) x {s['lot_size']} = {s['quantity']} qty | capital ₹{inf['capital']:,.2f} | "
                  f"loss budget ₹{inf['budget']:,.2f} ({inf['budget_label']}) | SL {s['stop_loss']}", msg_id, symbol)
        gtt_id = result["gtt"].get("gtt_order_id", "")
        _watch_live_gtt(gtt_id, plan)
        _save_order({"Mode": "LIVE", "Chat": chat, "MsgID": msg_id, "GTTOrderID": gtt_id, "Symbol": symbol,
                     "Strike": sig.strike, "Call/Put": sig.option_type, "Action": "BUY", "Trigger": result["trigger"],
                     "Quantity": s["quantity"], "Lots": s["lots"], "Entry": sig.entry, "SL": s["stop_loss"],
                     "T1": result["t1"], "T2": result["t2"], "T3": "", "AIConfidence": "",
                     "Status": "GTT_PLACED", "Note": "Direct Telegram (no AI); GTT entry + SL + T2 (final); 80% T2 path locks SL to T1"})
        return finish("GTT_PLACED", f"LIVE GTT {gtt_id}: BUY {s['quantity']} {sig.label()} {result['trigger']} {sig.entry} "
                      f"SL {s['stop_loss']} T1 {result['t1']} T2 {result['t2']} | cancelled at "
                      f"{plan['expires'][11:19]} if not entered", symbol=symbol)

    # ---------------- PAPER: fill now or wait like a GTT ----------------
    trigger = _trigger_for(sig.trigger, sig.entry, option_ltp)
    plan["trigger"] = trigger
    if option_ltp is not None and option_ltp <= sig.stop_loss:
        return finish("REJECTED", f"Option LTP {option_ltp} is already at/below the calculated Telegram SL {sig.stop_loss}.", symbol=symbol)
    if option_ltp is not None and _trigger_met(trigger, sig.entry, option_ltp):
        with _TRADE_LOCK:
            result, err = _paper_open(plan, option_ltp)
        if err:
            return finish("PAPER_FAILED", err, symbol=symbol, level=logging.WARNING)
        return _report_paper_fill(plan, result, option_ltp, finish)

    with _PENDING_LOCK:
        rows = _load_pending()
        rows.append(plan)
        _save_pending(rows)
    _save_order({"Mode": "PAPER", "Chat": chat, "MsgID": msg_id, "OrderID": plan["id"], "Symbol": symbol,
                 "Strike": sig.strike, "Call/Put": sig.option_type, "Action": "BUY", "Trigger": trigger,
                 "Entry": sig.entry, "SL": sig.stop_loss, "T1": levels["target_price_1"], "T2": levels["target_price_2"],
                 "T3": "", "AIConfidence": "", "Status": "PENDING",
                 "Note": f"Direct Telegram (no AI); waiting for LTP {trigger} {sig.entry} (now {option_ltp}); 80% T2 path locks SL to T1"})
    return finish("PAPER_PENDING", f"Paper entry armed: BUY {sig.label()} when LTP {trigger} {sig.entry} "
                  f"(now {option_ltp}); expires {plan['expires'][11:16]}. SL {sig.stop_loss} T1 {levels['target_price_1']} T2 {levels['target_price_2']}.", symbol=symbol)


def _report_paper_fill(plan, result, ltp, finish=None):
    s, inf, pos = result["sizing"], result["info"], result["position"]
    symbol, msg_id = plan["symbol"], plan.get("msg_id")
    _activity("SIZED", f"{s['lots']} lot(s) x {s['lot_size']} | capital ₹{inf['capital']:,.2f} | loss budget "
              f"₹{inf['budget']:,.2f} ({inf['budget_label']}) | SL {s['stop_loss']}"
              + (f" (tightened from {inf['original_sl']})" if inf["sl_adjusted"] else ""), msg_id, symbol)
    _save_order({"Mode": "PAPER", "Chat": plan.get("chat"), "MsgID": msg_id, "OrderID": pos.get("order_id"),
                 "Symbol": symbol, "Strike": plan["strike"], "Call/Put": plan["option_type"], "Action": "BUY",
                 "Trigger": plan.get("trigger"), "Quantity": s["lots"] * s["lot_size"], "Lots": s["lots"],
                 "Entry": pos.get("entry_price"), "SL": pos.get("stop_loss"), "T1": result["t1"],
                 "T2": result["t2"], "T3": result["t3"] or "", "AIConfidence": plan.get("confidence"),
                 "Status": "OPEN", "Note": f"Paper fill at LTP {ltp}; exits by shared exit engine (SL / 80% lock / T2)"})
    reason = (f"PAPER BUY {s['lots']} lot(s) {plan['symbol']} {plan['strike']} {plan['option_type']} @ "
              f"{pos.get('entry_price')} SL {pos.get('stop_loss')} T1 {result['t1']} T2 {result['t2']} "
              f"(order {pos.get('order_id')})")
    if finish is not None:
        return finish("PAPER_TRADE_OPENED", reason, plan.get("confidence"), symbol)
    _activity("PAPER_TRADE_OPENED", reason, msg_id, symbol)
    _feed_status(msg_id, "PAPER_TRADE_OPENED", plan.get("confidence"), reason)
    _ntfy("PAPER_TRADE_OPENED", reason, symbol)
    return {"status": "PAPER_TRADE_OPENED", "reason": reason}


# ============================================================ live GTT entry window (PENDING_ENTRY_MINUTES)
_LIVE_WATCH_LOCK = threading.Lock()
_ENTERED_STATES = {"TRIGGERED", "COMPLETED", "OPEN", "EXECUTED"}


def _watch_live_gtt(gtt_id: str, plan: dict):
    if not gtt_id:
        return
    with _LIVE_WATCH_LOCK:
        rows = _read_json(LIVE_GTT_WATCH_FILE, [])
        rows = rows if isinstance(rows, list) else []
        rows.append({"gtt_id": gtt_id, "msg_id": plan.get("msg_id"), "chat": plan.get("chat"),
                     "symbol": plan.get("symbol"), "strike": plan.get("strike"),
                     "option_type": plan.get("option_type"), "entry": plan.get("entry"),
                     "received_at": plan.get("received_at"), "expires": plan.get("expires")})
        _write_json(LIVE_GTT_WATCH_FILE, rows)


def _gtt_entry_state(details) -> tuple:
    """(entered: bool, finished: bool) from Upstox GTT details."""
    if not details:
        return False, False
    rules = details.get("rules") or []
    entry = next((r for r in rules if str(r.get("strategy", "")).upper() == "ENTRY"), None)
    st = str((entry or {}).get("status") or "").upper()
    if st in _ENTERED_STATES or (entry or {}).get("order_id"):
        return True, True
    if st in {"CANCELLED", "EXPIRED", "FAILED", "INACTIVE", "REJECTED"}:
        return False, True
    return False, False


def _check_live_gtt_once():
    """Cancel a LIVE Telegram GTT whose entry did not trigger within
    PENDING_ENTRY_MINUTES of the message. Entered GTTs are left alone."""
    if TRADING_MODE != "LIVE":
        return
    with _LIVE_WATCH_LOCK:
        rows = _read_json(LIVE_GTT_WATCH_FILE, [])
    if not rows:
        return
    from broker import get_gtt_order_details, cancel_gtt_order
    keep, changed, now = [], False, _now()
    for r in rows:
        gid, msg_id, symbol = r.get("gtt_id"), r.get("msg_id"), r.get("symbol", "")
        try:
            expires = datetime.fromisoformat(r.get("expires"))
        except Exception:
            expires = now
        if now < expires and now.time() < ENTRY_CUTOFF:
            keep.append(r)          # still inside the entry window: nothing to do
            continue
        try:
            details = get_gtt_order_details(gid)
        except Exception:
            details = None
        entered, finished = _gtt_entry_state(details)
        if entered:
            _activity("GTT_ENTERED", f"LIVE GTT {gid} entry triggered -- trade is open, managed by GTT SL/target.", msg_id, symbol)
            _ntfy("GTT_ENTERED", f"LIVE GTT {gid} entry triggered: {symbol} {r.get('strike')} {r.get('option_type')} @ {r.get('entry')}", symbol)
            changed = True
            continue
        if finished:
            changed = True
            continue
        if True:                    # window over and entry never triggered
            ok = False
            try:
                ok = cancel_gtt_order(gid)
            except Exception:
                logger.exception("GTT cancel failed")
            if ok:
                reason = (f"Not entered within {PENDING_ENTRY_MINUTES} min of the message "
                          f"({str(r.get('received_at', ''))[11:19]}) -- LIVE GTT {gid} cancelled, nothing more will happen.")
                _activity("GTT_EXPIRED", reason, msg_id, symbol)
                _feed_status(msg_id, "GTT_EXPIRED", "", reason)
                _ntfy("GTT_EXPIRED", reason, symbol)
                _save_order({"Mode": "LIVE", "Chat": r.get("chat"), "MsgID": msg_id, "GTTOrderID": gid, "Symbol": symbol,
                             "Strike": r.get("strike"), "Call/Put": r.get("option_type"), "Action": "BUY",
                             "Entry": r.get("entry"), "Status": "GTT_EXPIRED", "Note": reason})
                changed = True
                continue
            _activity("GTT_CANCEL_RETRY", f"Could not cancel LIVE GTT {gid} yet; will retry.", msg_id, symbol, logging.WARNING)
        keep.append(r)
    if changed:
        with _LIVE_WATCH_LOCK:
            current = _read_json(LIVE_GTT_WATCH_FILE, [])
            known = {x.get("gtt_id") for x in rows}
            _write_json(LIVE_GTT_WATCH_FILE, keep + [x for x in (current or []) if x.get("gtt_id") not in known])


# ============================================================ background watchers
def _check_pending_once():
    """Paper entries waiting for their price (acts like a simulated GTT)."""
    with _PENDING_LOCK:
        rows = _load_pending()
    if not rows:
        return
    keep, changed = [], False
    now = _now()
    for p in rows:
        symbol, msg_id = p["symbol"], p.get("msg_id")
        try:
            expires = datetime.fromisoformat(p["expires"])
        except Exception:
            expires = now
        if now >= expires or now.time() >= ENTRY_CUTOFF:
            _activity("PAPER_EXPIRED", f"Entry {p['trigger']} {p['entry']} not reached within {PENDING_ENTRY_MINUTES} min "
                      f"of the message ({str(p.get('received_at', ''))[11:19]}) -- order cancelled, nothing more will happen.", msg_id, symbol)
            _feed_status(msg_id, "PAPER_EXPIRED", p.get("confidence"),
                         f"Not entered within {PENDING_ENTRY_MINUTES} min of the message -- cancelled.")
            _ntfy("PAPER_EXPIRED", f"{symbol} {p.get('strike')} {p.get('option_type')} entry {p.get('entry')} not reached "
                  f"within {PENDING_ENTRY_MINUTES} min -- cancelled.", symbol)
            _save_order({"Mode": "PAPER", "Chat": p.get("chat"), "MsgID": msg_id, "OrderID": p.get("id"), "Symbol": symbol,
                         "Strike": p.get("strike"), "Call/Put": p.get("option_type"), "Action": "BUY",
                         "Entry": p.get("entry"), "Status": "EXPIRED",
                         "Note": f"Not entered within {PENDING_ENTRY_MINUTES} min of message; cancelled"})
            changed = True
            continue
        ltp = _ltp(p["instrument_key"])
        if ltp is None:
            keep.append(p)
            continue
        if ltp <= float(p["stop_loss"]):
            _activity("PAPER_CANCELLED", f"LTP {ltp} hit SL {p['stop_loss']} before entry -- cancelled.", msg_id, symbol)
            _feed_status(msg_id, "PAPER_CANCELLED", p.get("confidence"), "SL broken before entry.")
            _ntfy("PAPER_CANCELLED", f"{symbol} LTP {ltp} hit SL {p['stop_loss']} before entry -- cancelled.", symbol)
            changed = True
            continue
        ladder = _ladder(float(p["entry"]), p["targets"])
        if ladder and ltp >= ladder[0] and p.get("trigger") != "BELOW":
            _activity("PAPER_CANCELLED", f"LTP {ltp} ran past T1 {ladder[0]} before a fill -- cancelled.", msg_id, symbol)
            _feed_status(msg_id, "PAPER_CANCELLED", p.get("confidence"), "Price ran away past T1.")
            _ntfy("PAPER_CANCELLED", f"{symbol} LTP {ltp} ran past T1 {ladder[0]} before a fill -- cancelled.", symbol)
            changed = True
            continue
        if _trigger_met(p.get("trigger") or "ABOVE", float(p["entry"]), ltp):
            ok, why = _shared_daily_guard()
            if not ok:
                _activity("RISK_BLOCKED", "Pending entry cancelled -- " + why, msg_id, symbol)
                _feed_status(msg_id, "RISK_BLOCKED", p.get("confidence"), why)
                _ntfy("RISK_BLOCKED", "Pending entry cancelled -- " + why, symbol)
                changed = True
                continue
            with _TRADE_LOCK:
                result, err = _paper_open(p, ltp)
            changed = True
            if err:
                _activity("PAPER_FAILED", err, msg_id, symbol, logging.WARNING)
                _feed_status(msg_id, "PAPER_FAILED", p.get("confidence"), err)
            else:
                _report_paper_fill(p, result, ltp)
            continue
        keep.append(p)
    if changed:
        with _PENDING_LOCK:
            # keep any entries added while we were checking
            current = _load_pending()
            known = {r["id"] for r in rows}
            _save_pending(keep + [r for r in current if r["id"] not in known])


_BOT_RUNNING_CACHE = {"ts": 0.0, "value": False}


def _ai_bot_running() -> bool:
    if time.time() - _BOT_RUNNING_CACHE["ts"] > 10:
        try:
            import bot_process_manager
            _BOT_RUNNING_CACHE["value"] = bool(bot_process_manager.is_running())
        except Exception:
            _BOT_RUNNING_CACHE["value"] = False
        _BOT_RUNNING_CACHE["ts"] = time.time()
    return _BOT_RUNNING_CACHE["value"]


def _manage_own_positions_once():
    """When the AI Trader bot is OFF, nobody else watches Telegram paper
    trades, so the bridge runs the SAME exit engine on them itself.
    When the bot is ON it already manages every open_position_*.json file."""
    if TRADING_MODE == "LIVE" or _ai_bot_running():
        return
    from paper_trading import get_open_position, check_and_manage_open_position
    for symbol in INSTRUMENTS:
        pos = get_open_position(symbol)
        if not pos or pos.get("source") != "TELEGRAM":
            continue
        key = pos.get("option_instrument_key")
        if not key:
            contract = _resolve_contract(pos.get("underlying_instrument_key"), pos.get("expiry"),
                                         pos.get("strike"), pos.get("option_type"))
            key = contract and contract.get("instrument_key")
        if not key:
            continue
        ltp = _ltp(key)
        if ltp is None:
            continue
        still_open = check_and_manage_open_position(symbol, override_ltp=float(ltp))
        if not still_open:
            _activity("PAPER_TRADE_CLOSED", f"Telegram paper trade closed by the shared exit engine at LTP {ltp}.",
                      pos.get("telegram_msg_id"), symbol)


def _bridge_self_terminate(reason: str):
    """paper_trading calls bot_process_manager.self_terminate() when the daily
    target / max loss is hit. Inside the bridge that must NOT kill the Telegram
    listener -- new entries are blocked by _shared_daily_guard instead."""
    _activity("DAILY_LIMIT_HIT", f"{reason} New Telegram entries blocked for today.", level=logging.WARNING)


# ============================================================ Telegram plumbing
GROUPS_CACHE = BASE / "telegram_groups.json"


def _save_groups_cache(dialogs):
    """Write the account's groups/channels so the dashboard can list them
    without opening a second client on the live session file."""
    rows = {}
    for d in dialogs or []:
        ent = getattr(d, "entity", None)
        if ent is None or not (getattr(d, "is_group", False) or getattr(d, "is_channel", False)):
            continue
        eid = int(getattr(ent, "id", 0) or 0)
        if not eid:
            continue
        rows[eid] = {"id": eid, "name": str(getattr(d, "name", None) or getattr(ent, "title", None) or "(unnamed)"),
                     "type": "Channel" if getattr(d, "is_channel", False) and not getattr(d, "is_group", False) else "Group"}
    try:
        _write_json(GROUPS_CACHE, sorted(rows.values(), key=lambda x: x["name"].casefold()))
    except Exception:
        logger.exception("Could not save Telegram groups cache")


_TRADED_STATUSES = {"PAPER_TRADE_OPENED", "PAPER_PENDING", "GTT_PLACED"}


def _msg_stamp(msg) -> str:
    dt = getattr(msg, "date", None)
    if dt is None:
        return _now().isoformat(timespec="seconds")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).isoformat(timespec="seconds")


async def _list_dialogs_async(api_id: int, api_hash: str):
    """List all accessible Telegram groups/channels without locking the live session."""
    if TelegramClient is None:
        raise RuntimeError("Telethon is not installed. Run pip install -r requirements.txt.")
    source = Path(str(SESSION) + ".session")
    if not source.exists():
        source = Path(SESSION)
    if not source.exists():
        raise RuntimeError("Telegram session not found. Click Connect Telegram once first.")

    tmp_dir = Path(tempfile.mkdtemp(prefix="tm_telegram_list_", dir=str(BASE)))
    tmp_session_base = tmp_dir / "telegram_list_session"
    tmp_session = Path(str(tmp_session_base) + ".session")
    client = None
    try:
        src_db = sqlite3.connect(str(source), timeout=10)
        try:
            src_db.execute("PRAGMA busy_timeout=10000")
            dst_db = sqlite3.connect(str(tmp_session), timeout=10)
            try:
                src_db.backup(dst_db, pages=100, sleep=0.05)
            finally:
                dst_db.close()
        finally:
            src_db.close()

        client = TelegramClient(str(tmp_session_base), int(api_id), api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram session is not authorized yet. Click Connect Telegram once to complete the login first.")

        rows_by_id = {}
        dialogs = await client.get_dialogs(limit=None)
        for d in dialogs:
            entity = getattr(d, "entity", None)
            if entity is None:
                continue
            is_group = bool(getattr(d, "is_group", False))
            is_channel = bool(getattr(d, "is_channel", False))
            if not (is_group or is_channel):
                is_group = bool(getattr(entity, "megagroup", False))
                is_channel = bool(getattr(entity, "broadcast", False))
            if not (is_group or is_channel):
                continue
            entity_id = int(getattr(entity, "id", 0) or 0)
            if not entity_id:
                continue
            rows_by_id[entity_id] = {
                "id": entity_id,
                "name": str(getattr(d, "name", None) or getattr(entity, "title", None) or "(unnamed)"),
                "type": "Channel" if is_channel and not is_group else "Group",
            }
        rows = sorted(rows_by_id.values(), key=lambda x: x["name"].casefold())
        if not rows:
            raise RuntimeError("Telegram is authorized, but no groups/channels were found in this account's dialogs.")
        return rows
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def _telegram_history_async(api_id: int, api_hash: str, group_id: int, limit: int = 100):
    """Read recent messages for one group using a temporary session snapshot.
    Only used by the dashboard when the listener is NOT running."""
    if TelegramClient is None:
        raise RuntimeError("Telethon is not installed. Run pip install -r requirements.txt.")
    source = Path(str(SESSION) + ".session")
    if not source.exists():
        source = Path(SESSION)
    if not source.exists():
        raise RuntimeError("Telegram session not found. Click Connect Telegram once first.")

    tmp_dir = Path(tempfile.mkdtemp(prefix="tm_telegram_history_", dir=str(BASE)))
    tmp_session_base = tmp_dir / "telegram_history_session"
    tmp_session = Path(str(tmp_session_base) + ".session")
    client = None
    try:
        src_db = sqlite3.connect(str(source), timeout=15)
        try:
            src_db.execute("PRAGMA busy_timeout=15000")
            dst_db = sqlite3.connect(str(tmp_session), timeout=15)
            try:
                src_db.backup(dst_db, pages=100, sleep=0.05)
            finally:
                dst_db.close()
        finally:
            src_db.close()

        client = TelegramClient(str(tmp_session_base), int(api_id), api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram session is not authorized yet. Click Connect Telegram once to complete the login.")

        entity = await _resolve_chat_entity(client, int(group_id))
        messages = []
        async for msg in client.iter_messages(entity, limit=max(1, min(int(limit), 200))):
            text = (getattr(msg, "message", None) or "").strip() or "[NON-TEXT TELEGRAM MESSAGE]"
            messages.append({
                "id": int(getattr(msg, "id", 0) or 0),
                "Time": _msg_stamp(msg),
                "Chat": str(getattr(entity, "title", None) or getattr(entity, "username", None) or "Telegram"),
                "Message": text,
                "Status": "HISTORY",
                "Confidence": "",
                "Reason": "Historical chat message; not processed as a new trade.",
            })
        return messages
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def _resolve_chat_entity(client, group_id: int):
    """Resolve a group/channel from the id shown in the dashboard dropdown.

    The dropdown stores the raw entity id (e.g. 5350751373). Passing a bare
    positive int to client.get_entity() makes Telethon treat it as a USER id,
    which fails for every group/channel. Resolve it the same way the live
    listener does: match the id against the account's dialogs, then fall back
    to explicit channel/chat peers.
    """
    gid = int(group_id)
    raw = abs(gid)
    if raw > 1_000_000_000_000:        # a marked -100xxxxxxxxxx id was passed
        raw = raw - 1_000_000_000_000
    async for d in client.iter_dialogs():
        ent = getattr(d, "entity", None)
        if ent is None:
            continue
        if int(getattr(ent, "id", 0) or 0) == raw or int(getattr(d, "id", 0) or 0) == gid:
            return ent
    from telethon.tl.types import PeerChannel, PeerChat
    for peer in (PeerChannel(raw), PeerChat(raw)):
        try:
            return await client.get_entity(peer)
        except Exception:
            continue
    raise RuntimeError(f"Telegram group/chat {group_id} was not found in this account's chats.")


def telegram_history(api_id: int, api_hash: str, group_id: int, limit: int = 100):
    rows = asyncio.run(_telegram_history_async(api_id, api_hash, group_id, limit))
    print(json.dumps(rows, ensure_ascii=True))


def list_dialogs(api_id: int, api_hash: str):
    rows = asyncio.run(_list_dialogs_async(api_id, api_hash))
    print(json.dumps(rows, ensure_ascii=True))


_INSTANCE_LOCK = None


def _acquire_instance_lock(wait_seconds: float = 10.0):
    """OS-level exclusive lock held for the listener's lifetime (auto-released
    when the process dies, even if killed)."""
    path = BASE / "telegram_bridge.lock"
    deadline = time.time() + wait_seconds
    while True:
        fh = open(path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0); fh.truncate(); fh.write(str(os.getpid())); fh.flush()
            return fh
        except OSError:
            fh.close()
            if time.time() >= deadline:
                return None
            time.sleep(0.5)


def run(phone: str, api_id: int, api_hash: str, group: str = "", group_id: Optional[int] = None):
    """Durable listener: live events + a polling loop + pending-entry watcher.

    * On (re)connect the last 100 messages are loaded into the dashboard feed
      as HISTORY (never traded).
    * Every message with an id above the last one seen is processed exactly
      once, whether it arrives as a live event or is picked up by the poller.
    * Processing runs in a worker thread so slow AI/broker calls never block
      Telegram updates.
    """
    if TelegramClient is None:
        raise RuntimeError("Telethon is not installed. Run pip install -r requirements.txt.")

    try:
        import bot_process_manager
        bot_process_manager.self_terminate = _bridge_self_terminate
    except Exception:
        pass

    # ONE listener only. An older/orphan listener keeps telegram_user.session
    # open and every new one fails with "database is locked".
    try:
        from telegram_proc import kill_all_listeners
        killed = kill_all_listeners(exclude=[os.getpid()])
        if killed:
            _activity("LISTENING", f"Stopped old Telegram listener process(es) {killed} holding the session file.")
            time.sleep(2)
    except Exception:
        logger.exception("Could not check for old Telegram listeners")
    global _INSTANCE_LOCK
    _INSTANCE_LOCK = _acquire_instance_lock()
    if _INSTANCE_LOCK is None:
        msg = "Another Telegram listener is already running (telegram_bridge.lock is held). Click Stop Telegram, then Connect."
        _update_state(connected=False, status="DUPLICATE_LISTENER", last_error=msg, listener_pid=os.getpid())
        _activity("ERROR", msg, level=logging.ERROR)
        return

    async def serve_forever():
        backoff = 2
        queue: asyncio.Queue = asyncio.Queue()
        seen_ids = set()
        last_id = {"value": int(_read_state().get("last_message_id") or 0)}

        async def worker(chosen_name, chosen_id):
            while True:
                msg, edited = await queue.get()
                try:
                    text = (getattr(msg, "message", None) or "").strip()
                    mid = int(getattr(msg, "id", 0) or 0)
                    if not text:
                        _feed_status(mid, "IGNORED", "", "No text content.")
                        _activity("FETCHED", "Non-text message (media/sticker) -- ignored.", mid)
                        continue
                    stamp = None
                    try:
                        # For an edited message, age is measured from the EDIT time.
                        ref_dt = getattr(msg, "edit_date", None) if edited else None
                        stamp = _msg_stamp(SimpleNamespace(date=ref_dt)) if ref_dt else _msg_stamp(msg)
                        age_min = (_now() - datetime.fromisoformat(stamp)).total_seconds() / 60.0
                    except Exception:
                        age_min = 0.0
                    if age_min > MAX_SIGNAL_AGE_MINUTES:
                        _activity("FETCHED", f"Message is {age_min:.0f} min old (caught up after reconnect) -- "
                                  f"shown only, never traded (limit {MAX_SIGNAL_AGE_MINUTES} min).", mid)
                        _feed_status(mid, "STALE", "", f"{age_min:.0f} min old when picked up; not traded.")
                        _ntfy("STALE", f"Message was {age_min:.0f} min old when picked up; not traded.")
                        continue
                    result = await asyncio.to_thread(process_message, text, chosen_name, mid, stamp)
                    logger.info("Processing result msg=%s status=%s confidence=%s reason=%s", mid,
                                (result or {}).get("status"), (result or {}).get("confidence", ""),
                                (result or {}).get("reason", ""))
                except Exception as exc:
                    logger.exception("Telegram message processing failed")
                    _activity("ERROR", f"Processing crashed: {exc}", getattr(msg, "id", ""), level=logging.ERROR)
                finally:
                    queue.task_done()

        def enqueue(msg, chosen_id, chosen_name):
            mid = int(getattr(msg, "id", 0) or 0)
            if not mid or mid in seen_ids or mid <= last_id["value"]:
                return False
            seen_ids.add(mid)
            last_id["value"] = max(last_id["value"], mid)
            _update_state(last_message_id=last_id["value"], last_message_at=_now().isoformat(timespec="seconds"))
            text = (getattr(msg, "message", None) or "").strip() or "[NON-TEXT TELEGRAM MESSAGE]"
            _feed_upsert(chosen_id, chosen_name, mid, _msg_stamp(msg), text, Status="RECEIVED")
            queue.put_nowait((msg, False))
            return True

        edited_seen = {}   # msg id -> last edited text already queued

        def enqueue_edit(msg, chosen_id, chosen_name):
            """Edited Telegram messages keep the SAME id, so enqueue() skips them.
            Re-process an edit only when it is now a complete BUY signal and that
            message has not already opened/armed a trade."""
            mid = int(getattr(msg, "id", 0) or 0)
            text = (getattr(msg, "message", None) or "").strip()
            if not mid or not text or edited_seen.get(mid) == text:
                return False
            _sig, _info = parse_signal(text)
            if _info.get("kind") != "COMPLETE":
                return False
            row = next((r for r in _read_json(FEED_FILE, {}).get("messages", [])
                        if int(r.get("id") or 0) == mid), None)
            if row and str(row.get("Status")) in _TRADED_STATUSES:
                _activity("EDIT_IGNORED", f"Message {mid} was edited but already traded ({row.get('Status')}).", mid)
                return False
            edited_seen[mid] = text
            seen_ids.add(mid)
            _feed_upsert(chosen_id, chosen_name, mid, _msg_stamp(msg), text, Status="RECEIVED")
            _activity("EDITED", f"Message {mid} was edited -- processing the edited text.", mid)
            queue.put_nowait((msg, True))
            return True

        async def poller(client, chosen, chosen_id, chosen_name):
            while True:
                await asyncio.sleep(POLL_SECONDS)
                try:
                    batch = []
                    async for msg in client.iter_messages(chosen, limit=20):
                        if int(msg.id) <= last_id["value"]:
                            break
                        batch.append(msg)
                    for msg in reversed(batch):
                        if enqueue(msg, chosen_id, chosen_name):
                            _activity("POLL", f"Picked up message {msg.id} by polling.", msg.id)
                    _update_state(last_poll_at=_now().isoformat(timespec="seconds"))
                except Exception as exc:
                    logger.warning("Telegram poll failed: %s", exc)

        async def pending_loop():
            while True:
                await asyncio.sleep(PENDING_CHECK_SECONDS)
                try:
                    await asyncio.to_thread(_check_pending_once)
                    await asyncio.to_thread(_check_live_gtt_once)
                    await asyncio.to_thread(_manage_own_positions_once)
                except Exception:
                    logger.exception("Pending/exit watcher failed")

        pending_task = asyncio.create_task(pending_loop())
        try:
            while True:
                client = None
                tasks = []
                try:
                    # Created INSIDE the try: a locked session file used to crash
                    # the whole listener before the retry loop could catch it.
                    client = TelegramClient(
                        str(SESSION), int(api_id), api_hash,
                        auto_reconnect=True, connection_retries=None, retry_delay=2, request_retries=5,
                    )
                    _update_state(connected=False, status="CONNECTING", last_error="",
                                  listener_pid=os.getpid())
                    await client.connect()
                    if not await client.is_user_authorized():
                        if sys.stdin is not None and sys.stdin.isatty():
                            await client.start(phone=phone)      # interactive terminal login
                        else:
                            msg = ("Telegram session is not logged in. Run the listener once in a terminal "
                                   "(python telegram_bridge.py --phone ... --api-id ... --api-hash ... --group-id ...) "
                                   "to enter the login code, then click Connect Telegram.")
                            _update_state(connected=False, status="LOGIN_REQUIRED", last_error=msg,
                                          listener_pid=os.getpid())
                            _activity("ERROR", msg, level=logging.ERROR)
                            return
                    me = await client.get_me()
                    logger.info("Telegram user connected: %s", getattr(me, "username", None) or getattr(me, "id", None))
                    dialogs = await client.get_dialogs(limit=None)
                    _save_groups_cache(dialogs)
                    if group_id is not None:
                        matches = [d for d in dialogs if str(getattr(d.entity, "id", "")) == str(group_id)]
                    else:
                        matches = [d for d in dialogs if (group.lower() in (d.name or "").lower())]
                    if not matches:
                        raise RuntimeError(f"Telegram group/chat '{group_id or group}' was not found in the connected account.")
                    chosen, chosen_name = matches[0].entity, matches[0].name
                    chosen_id = getattr(chosen, "id", None)

                    state = _read_state()
                    if str(state.get("group_id")) != str(chosen_id):
                        last_id["value"] = 0     # new group -> start fresh
                        seen_ids.clear()

                    # Seed the dashboard feed with recent history (displayed only).
                    history = [m async for m in client.iter_messages(chosen, limit=100)]
                    for m in reversed(history):
                        text = (getattr(m, "message", None) or "").strip() or "[NON-TEXT TELEGRAM MESSAGE]"
                        _feed_upsert(chosen_id, chosen_name, m.id, _msg_stamp(m), text, default_status="HISTORY")
                    newest = max([int(m.id) for m in history] or [0])
                    if last_id["value"] == 0 or newest - last_id["value"] > 20:
                        # First start (or long downtime): don't trade old signals.
                        last_id["value"] = newest
                    _update_state(connected=True, status="CONNECTED", group=chosen_name, group_id=chosen_id, last_error="",
                                  listener_pid=os.getpid(), last_message_id=last_id["value"],
                                  mode=TRADING_MODE, connected_at=_now().isoformat(timespec="seconds"))
                    _activity("LISTENING", f"Listening to {chosen_name} ({chosen_id}) | live events + poll every "
                              f"{POLL_SECONDS:.0f}s | mode {TRADING_MODE}")

                    @client.on(events.NewMessage(chats=chosen))
                    async def handler(event):
                        try:
                            enqueue(event.message, chosen_id, chosen_name)
                        except Exception:
                            logger.exception("Telegram event handler failed")

                    @client.on(events.MessageEdited(chats=chosen))
                    async def edit_handler(event):
                        try:
                            enqueue_edit(event.message, chosen_id, chosen_name)
                        except Exception:
                            logger.exception("Telegram edit handler failed")

                    tasks = [asyncio.create_task(worker(chosen_name, chosen_id)),
                             asyncio.create_task(poller(client, chosen, chosen_id, chosen_name))]
                    backoff = 2
                    await client.run_until_disconnected()
                    logger.warning("Telegram connection ended; reconnecting in %ss", backoff)
                except (KeyboardInterrupt, SystemExit):
                    raise
                except Exception as exc:
                    logger.exception("Telegram listener disconnected/error; will retry")
                    _update_state(connected=False, status="RETRYING",
                                  last_error=f"{type(exc).__name__}: {exc}", listener_pid=os.getpid(),
                                  last_error_at=_now().isoformat(timespec="seconds"))
                    _activity("ERROR", f"Telegram connection failed, retrying in {backoff}s: {type(exc).__name__}: {exc}",
                              level=logging.WARNING)
                finally:
                    for t in tasks:
                        t.cancel()
                    if client is not None:
                        try:
                            await client.disconnect()
                        except Exception:
                            pass
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
        finally:
            pending_task.cancel()

    try:
        asyncio.run(serve_forever())
    finally:
        _update_state(connected=False, listener_pid=os.getpid())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--phone", required=True)
    parser.add_argument("--api-id", required=True, type=int)
    parser.add_argument("--api-hash", required=True)
    parser.add_argument("--group", default="")
    parser.add_argument("--group-id", type=int, default=None)
    parser.add_argument("--list-groups", action="store_true")
    parser.add_argument("--history-group-id", type=int, default=None)
    parser.add_argument("--history-limit", type=int, default=100)
    args = parser.parse_args()
    os.chdir(BASE)   # position/trade files are relative to the project folder
    if args.list_groups:
        list_dialogs(args.api_id, args.api_hash)
    elif args.history_group_id is not None:
        telegram_history(args.api_id, args.api_hash, args.history_group_id, args.history_limit)
    else:
        if not args.group and args.group_id is None:
            raise SystemExit("Provide --group or --group-id")
        # Emoji-safe stdout on Windows (the listener runs with stdout -> DEVNULL).
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        _setup_logging()
        run(args.phone, args.api_id, args.api_hash, args.group, args.group_id)


if __name__ == "__main__":
    main()
