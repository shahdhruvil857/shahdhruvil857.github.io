"""Small deterministic checks for the quality-first upgrade."""
from quality_engine import classify_setup


def _bar(o, h, l, c):
    return {"open": o, "high": h, "low": l, "close": c}


def test_insufficient_data_is_safe():
    assert classify_setup([_bar(100, 101, 99, 100)] * 5, "BULLISH") == "INSUFFICIENT_DATA"


def test_bullish_breakout_is_classified():
    bars = [_bar(100, 101, 99, 100) for _ in range(21)]
    bars.append(_bar(100, 110, 100, 109))
    assert classify_setup(bars, "BULLISH") == "BREAKOUT"


def test_bearish_breakdown_is_classified():
    bars = [_bar(100, 101, 99, 100) for _ in range(21)]
    bars.append(_bar(100, 100, 90, 91))
    assert classify_setup(bars, "BEARISH") == "BREAKDOWN"
