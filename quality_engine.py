"""Quality-first scalp intelligence.

No component here can bypass risk_management. It only rejects weak candidates
or returns a <=1.0 deployment multiplier for candidates that remain valid.
"""
from __future__ import annotations
from math import isfinite
from statistics import mean

from config import (
    QUALITY_MIN_SCORE, QUALITY_A_GRADE_SCORE, QUALITY_B_GRADE_SCORE,
    QUALITY_MIN_STAT_SAMPLE, QUALITY_MIN_WIN_RATE,
    QUALITY_CAPITAL_MULTIPLIER_A, QUALITY_CAPITAL_MULTIPLIER_B,
    QUALITY_CAPITAL_MULTIPLIER_C, SCALP_EXPECTED_UNDERLYING_POINTS_MIN,
    SCALP_EXPECTED_UNDERLYING_POINTS_MAX,
)
from learning_memory import get_setup_statistics


def _f(v, default=None):
    try:
        x=float(v)
        return x if isfinite(x) else default
    except Exception:
        return default


def _close(c): return _f(c.get("close"))
def _high(c): return _f(c.get("high"))
def _low(c): return _f(c.get("low"))


def _ema(values, period):
    vals=[_f(x) for x in values]
    vals=[x for x in vals if x is not None]
    if len(vals) < period: return None
    k=2/(period+1)
    e=mean(vals[:period])
    for x in vals[period:]: e=x*k+e*(1-k)
    return e


def _aggregate(candles, n):
    """Aggregate sequential base candles into n-bar groups; timestamps are not required."""
    out=[]
    for i in range(0, len(candles), n):
        g=candles[i:i+n]
        if len(g)<n: continue
        closes=[_close(x) for x in g]; highs=[_high(x) for x in g]; lows=[_low(x) for x in g]
        if None in closes or None in highs or None in lows: continue
        out.append({"open":_f(g[0].get("open")), "high":max(highs), "low":min(lows), "close":closes[-1]})
    return out


def _trend(candles):
    closes=[_close(x) for x in candles]
    e8=_ema(closes,8); e20=_ema(closes,20)
    if e8 is None or e20 is None or not closes: return "UNKNOWN"
    last=closes[-1]
    if last>e8>e20: return "BULLISH"
    if last<e8<e20: return "BEARISH"
    return "SIDEWAYS"


def classify_setup(candles, direction):
    if len(candles)<22: return "INSUFFICIENT_DATA"
    last=candles[-1]; prev=candles[-2]; window=candles[-21:-1]
    c=_close(last); pc=_close(prev); h=_high(last); l=_low(last)
    prior_high=max(_high(x) for x in window if _high(x) is not None)
    prior_low=min(_low(x) for x in window if _low(x) is not None)
    closes=[_close(x) for x in candles]
    e20=_ema(closes,20)
    if direction=="BULLISH":
        if c and c>prior_high: return "BREAKOUT"
        if e20 and l and c and l<=e20<=c: return "PULLBACK_CONTINUATION"
        if c and pc and c>pc and _low(prev) and l and l>_low(prev): return "MOMENTUM_CONTINUATION"
    else:
        if c and c<prior_low: return "BREAKDOWN"
        if e20 and h and c and c<=e20<=h: return "PULLBACK_CONTINUATION"
        if c and pc and c<pc and _high(prev) and h and h<_high(prev): return "MOMENTUM_CONTINUATION"
    return "GENERAL_TREND"


def evaluate_trade_quality(summary, candles, score_result, decision, option_data):
    direction = "BULLISH" if decision.decision=="BUY" else "BEARISH"
    # Timeframe policy: only 1m/3m/5m/15m are permitted.
    # This quality engine currently receives 5m base candles, so 15m is derived
    # from the base series. No 30m/1h/60m context is used or referenced.
    bars15=_aggregate(candles,3)
    t5=_trend(candles)
    t15=_trend(bars15)
    setup=classify_setup(candles,direction)

    # Timeframe hierarchy: 1m/3m are entry-confirmation when genuine data is
    # supplied upstream; 5m is the primary direction; 15m is context only and
    # can never hard-reject a valid 1m/3m + 5m setup. This quality engine
    # currently has 5m base candles and derives 15m context from them; it does
    # not invent 1m/3m data.
    opposite="BEARISH" if direction=="BULLISH" else "BULLISH"
    hard_conflict = False
    if t5 == direction:
        mtf_score = 100 if t15 == direction else 88
    elif t5 == opposite:
        mtf_score = 45 if t15 == opposite else 58
    else:
        mtf_score = 68

    stats=get_setup_statistics(summary.get("instrument"), setup=setup, regime=getattr(score_result,"regime",None))
    n=stats.get("sample_size",0); wr=stats.get("win_rate_pct")
    stat_score=70.0  # neutral prior while learning warms up; history is not trusted until mature
    if n>=QUALITY_MIN_STAT_SAMPLE and wr is not None:
        stat_score=max(30,min(100,float(wr)))

    local=float(getattr(score_result,"confidence",0) or 0)
    ai=float(getattr(decision,"confidence_score",0) or 0)

    # Feasibility: translate T1 premium move through option delta back to underlying points.
    delta=abs(_f(option_data.get("delta"),0.5) or 0.5)
    atr=_f((summary.get("indicators") or {}).get("atr14"),0) or 0
    t1=_f(getattr(decision,"target_price_2",None), None)
    entry=_f(decision.entry_price,0) or 0
    required_underlying=(abs(t1-entry)/max(delta,0.10)) if t1 is not None else 0
    feasible_cap=max(SCALP_EXPECTED_UNDERLYING_POINTS_MAX, atr*1.35)
    feasible = required_underlying<=feasible_cap if required_underlying>0 else True
    feasibility_score=90 if feasible else 35
    if required_underlying and required_underlying < SCALP_EXPECTED_UNDERLYING_POINTS_MIN*0.35:
        feasibility_score=80  # reachable, but likely dominated by spread/charges

    # Weighted, evidence-aware quality score. Historical evidence is supporting, never sole authority.
    score=0.30*local + 0.20*ai + 0.25*mtf_score + 0.15*stat_score + 0.10*feasibility_score
    overall_confidence=round(score,2)
    score=overall_confidence

    reasons=[f"setup={setup}", f"5m={t5}", f"15m={t15}",
             f"history={n} trades / win_rate={wr if wr is not None else 'n/a'}",
             f"T2 (4% capital objective) requires ~{required_underlying:.1f} underlying pts; feasibility cap ~{feasible_cap:.1f}"]
    if t5 == opposite:
        return {"approved":False,"score":score,"overall_confidence":overall_confidence,"grade":"REJECT","capital_multiplier":0.0,
                "setup":setup,"mtf_5m":t5,"mtf_15m":t15,"statistics":stats,
                "required_underlying_points":round(required_underlying,2),"reasons":reasons+["5m primary direction opposes trade direction"]}
    if not feasible:
        return {"approved":False,"score":score,"overall_confidence":overall_confidence,"grade":"REJECT","capital_multiplier":0.0,
                "setup":setup,"mtf_5m":t5,"mtf_15m":t15,"statistics":stats,
                "required_underlying_points":round(required_underlying,2),"reasons":reasons+["target movement not feasible for current ATR/delta"]}
    if n>=QUALITY_MIN_STAT_SAMPLE and wr is not None and wr<QUALITY_MIN_WIN_RATE:
        return {"approved":False,"score":score,"overall_confidence":overall_confidence,"grade":"REJECT","capital_multiplier":0.0,
                "setup":setup,"mtf_5m":t5,"mtf_15m":t15,"statistics":stats,
                "required_underlying_points":round(required_underlying,2),"reasons":reasons+["mature setup sample is below minimum historical win-rate"]}
    if score<QUALITY_MIN_SCORE:
        return {"approved":False,"score":score,"overall_confidence":overall_confidence,"grade":"C","capital_multiplier":0.0,
                "setup":setup,"mtf_5m":t5,"mtf_15m":t15,"statistics":stats,
                "required_underlying_points":round(required_underlying,2),"reasons":reasons+[f"quality {score} < {QUALITY_MIN_SCORE}"]}
    if score>=QUALITY_A_GRADE_SCORE:
        grade,m="A",QUALITY_CAPITAL_MULTIPLIER_A
    elif score>=QUALITY_B_GRADE_SCORE:
        grade,m="B",QUALITY_CAPITAL_MULTIPLIER_B
    else:
        grade,m="C+",QUALITY_CAPITAL_MULTIPLIER_C
    return {"approved":True,"score":score,"overall_confidence":overall_confidence,"grade":grade,"capital_multiplier":max(0.1,min(1.0,m)),
            "setup":setup,"mtf_5m":t5,"mtf_15m":t15,"statistics":stats,
            "required_underlying_points":round(required_underlying,2),"reasons":reasons}
