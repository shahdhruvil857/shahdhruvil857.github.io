"""
Builds the WhatsApp message text for trade lifecycle events, matching the
requested format: emoji header, Date/Time lines, action line, key:value
fields, capital line(s).
"""

from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))


def _now_date_str() -> str:
    return datetime.now(IST).strftime("%d-%b-%Y")


def _now_time_str() -> str:
    return datetime.now(IST).strftime("%I:%M:%S %p")


def format_trade_opened(symbol: str, position: dict, capital_before: float, broker: str) -> str:
    option_word = "CALL" if position["option_type"] == "CALL" else "PUT"
    return (
        f"🟢 TRADE OPENED\n\n"
        f"📅 Date : {_now_date_str()}\n"
        f"🕐 Time : {_now_time_str()}\n\n"
        f"📝 {position['direction']} {int(position['strike'])} {option_word}\n\n"
        f"Entry     : ₹{position['entry_price']}\n"
        f"Target    : ₹{position['target_price']}\n"
        f"Stop Loss : ₹{position['stop_loss']}\n"
        f"Lots      : {position['lots']}\n\n"
        f"Capital   : ₹{capital_before:,.2f}"
    )


def format_trade_closed(
    symbol: str,
    position: dict,
    exit_price: float,
    exit_reason: str,
    gross_pnl: float,
    charges: float,
    net_pnl: float,
    capital_before: float,
    capital_after: float,
    duration_str: str,
    roi_pct: float,
) -> str:
    option_word = "CALL" if position["option_type"] == "CALL" else "PUT"
    reason_icon = "✅" if net_pnl >= 0 else "❌"
    pnl_str = f"+₹{net_pnl:,.2f}" if net_pnl >= 0 else f"-₹{abs(net_pnl):,.2f}"

    return (
        f"🔴 TRADE CLOSED\n\n"
        f"📅 Date : {_now_date_str()}\n"
        f"🕐 Exit Time : {_now_time_str()}\n\n"
        f"📝 {position['direction']} {int(position['strike'])} {option_word}\n\n"
        f"Entry : ₹{position['entry_price']}\n"
        f"Exit  : ₹{exit_price}\n\n"
        f"Reason : {reason_icon} {exit_reason}\n\n"
        f"P&L : {pnl_str}\n\n"
        f"Capital Before : ₹{capital_before:,.2f}\n"
        f"Capital After  : ₹{capital_after:,.2f}\n\n"
        f"Trade Duration : {duration_str}"
    )


def format_order_skipped(symbol: str, decision, reason: str) -> str:
    """Sent when a BUY/SELL signal is generated but risk management rejects it
    (equivalent to an order being 'cancelled' before it's placed)."""
    return (
        f"🟡 ORDER SKIPPED\n\n"
        f"📅 Date : {_now_date_str()}\n"
        f"🕐 Time : {_now_time_str()}\n\n"
        f"Symbol : {symbol}\n"
        f"Signal : {decision.decision}\n\n"
        f"Reason : {reason}"
    )
