"""
Exact Indian equity-derivatives (index options) charge calculator.

Replaces the old flat CHARGES_PER_LOT=40 estimate with the real line-items
that actually appear on an Upstox contract note for buying-and-selling one
option leg (our strategy is always "buy a CALL or buy a PUT and square it
off" -- never naked option selling -- so every trade has exactly one BUY
leg and one SELL leg, in either order).

Line items (all configurable in config.py, see CHARGES_* below):
  1. Brokerage            -- flat ₹ per executed order (leg). Charged on BOTH
                             the entry leg and the exit leg.
  2. STT                  -- Securities Transaction Tax. SELL side of an
                             options trade ONLY (not on the buy side), % of
                             premium turnover on that leg.
  3. Exchange txn charges -- levied by NSE or BSE, % of premium turnover,
                             on BOTH legs. Rate differs by exchange, so
                             NIFTY/BANKNIFTY (NSE) and SENSEX (BSE) are
                             computed separately.
  4. SEBI turnover fee    -- ₹10 per crore of turnover, on BOTH legs.
  5. Stamp duty           -- state levy, % of premium turnover, BUY side only.
  6. GST                  -- 18% on (brokerage + exchange txn charges + SEBI
                             fee) only -- NOT charged on STT or stamp duty.

HONEST CAVEAT: broker/exchange/government rates change (most recently the
STT hike in the Oct-2024 budget cycle) and can vary by promotional period
(e.g. BSE has at times run near-zero transaction-charge promotions on
SENSEX options to compete with NSE). The defaults below are Upstox's
published flat-brokerage model and the standard NSE/BSE/SEBI/GST/stamp-duty
rates as of mid-2026, sourced from public rate cards -- verify against
Upstox's own brokerage calculator (upstox.com/calculator/brokerage-calculator)
before trusting these numbers for real capital decisions. Every rate is a
named constant below so it's a one-line fix when a rate changes.
"""

from dataclasses import dataclass

from config import (
    BROKERAGE_PER_ORDER,
    STT_ON_SELL_PCT,
    EXCHANGE_TXN_PCT_NSE,
    EXCHANGE_TXN_PCT_BSE,
    SEBI_TURNOVER_PCT,
    STAMP_DUTY_ON_BUY_PCT,
    GST_PCT,
)

# Which exchange each index's options trade on -- determines which
# EXCHANGE_TXN_PCT_* rate applies.
EXCHANGE_BY_SYMBOL = {
    "NIFTY": "NSE",
    "BANKNIFTY": "NSE",
    "SENSEX": "BSE",
    "BANKEX": "BSE",
}


@dataclass
class ChargeBreakdown:
    symbol: str
    exchange: str
    quantity: int                  # total option units = lots * lot_size
    buy_turnover: float            # buy_premium * quantity
    sell_turnover: float           # sell_premium * quantity
    brokerage: float
    stt: float
    exchange_txn_charges: float
    sebi_charges: float
    stamp_duty: float
    gst: float
    total_charges: float

    def as_dict(self):
        return {
            "symbol": self.symbol,
            "exchange": self.exchange,
            "quantity": self.quantity,
            "buy_turnover": round(self.buy_turnover, 2),
            "sell_turnover": round(self.sell_turnover, 2),
            "brokerage": round(self.brokerage, 2),
            "stt": round(self.stt, 2),
            "exchange_txn_charges": round(self.exchange_txn_charges, 2),
            "sebi_charges": round(self.sebi_charges, 2),
            "stamp_duty": round(self.stamp_duty, 2),
            "gst": round(self.gst, 2),
            "total_charges": round(self.total_charges, 2),
        }


def compute_option_trade_charges(symbol: str, buy_premium: float, sell_premium: float,
                                  quantity: int) -> ChargeBreakdown:
    """
    Computes the exact round-trip charges for ONE option leg bought at
    `buy_premium` and sold/squared-off at `sell_premium`, for `quantity`
    total units (lots * lot_size -- NOT number of lots).

    Works regardless of whether the position was a "BUY" signal (bought a
    CALL) or a "SELL" signal (bought a PUT) -- either way we are long one
    option leg and squaring it off, so the buy leg / sell leg charge
    treatment is identical.
    """
    exchange = EXCHANGE_BY_SYMBOL.get(symbol.upper(), "NSE")
    exch_pct = EXCHANGE_TXN_PCT_NSE if exchange == "NSE" else EXCHANGE_TXN_PCT_BSE

    buy_turnover = buy_premium * quantity
    sell_turnover = sell_premium * quantity
    total_turnover = buy_turnover + sell_turnover

    brokerage = BROKERAGE_PER_ORDER * 2  # one order to open, one order to close

    stt = sell_turnover * (STT_ON_SELL_PCT / 100)

    exchange_txn_charges = total_turnover * (exch_pct / 100)

    sebi_charges = total_turnover * (SEBI_TURNOVER_PCT / 100)

    stamp_duty = buy_turnover * (STAMP_DUTY_ON_BUY_PCT / 100)

    gst = (brokerage + exchange_txn_charges + sebi_charges) * (GST_PCT / 100)

    total_charges = brokerage + stt + exchange_txn_charges + sebi_charges + stamp_duty + gst

    return ChargeBreakdown(
        symbol=symbol,
        exchange=exchange,
        quantity=quantity,
        buy_turnover=buy_turnover,
        sell_turnover=sell_turnover,
        brokerage=brokerage,
        stt=stt,
        exchange_txn_charges=exchange_txn_charges,
        sebi_charges=sebi_charges,
        stamp_duty=stamp_duty,
        gst=gst,
        total_charges=total_charges,
    )


def net_pnl(symbol: str, buy_premium: float, sell_premium: float, quantity: int) -> dict:
    """Convenience wrapper: gross P&L, total charges, and net P&L in one call.
    Positive quantity/premiums only -- side (BUY signal vs SELL signal) doesn't
    change the math since we're always long one option leg either way."""
    breakdown = compute_option_trade_charges(symbol, buy_premium, sell_premium, quantity)
    gross_pnl = (sell_premium - buy_premium) * quantity
    result = breakdown.as_dict()
    result["gross_pnl"] = round(gross_pnl, 2)
    result["net_pnl"] = round(gross_pnl - breakdown.total_charges, 2)
    return result


if __name__ == "__main__":
    # Quick sanity check / worked example.
    import json
    example = net_pnl("NIFTY", buy_premium=120.0, sell_premium=145.0, quantity=65)  # 1 lot
    print(json.dumps(example, indent=2))
