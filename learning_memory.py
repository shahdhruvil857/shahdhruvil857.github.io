"""
Persistent self-learning memory for Trade Master.

This is deliberately an outcome-memory/RAG layer rather than uncontrolled
model self-training. It learns from CLOSED trades, retrieves similar historical
setups, and gives their measured outcomes to the GEMINI model. Risk rules remain
outside the model and are never learned/overridden.

Storage: local SQLite (stdlib), so no extra service is required.
"""
from __future__ import annotations
import json, math, os, sqlite3, uuid
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(__file__), "trade_learning.db")

FEATURE_KEYS = [
    "local_score", "trend", "momentum", "volume", "price_action",
    "volatility", "market_structure", "rsi", "adx", "atr_pct",
    "ema20", "ema50", "pcr"
]

def _db():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.execute("""CREATE TABLE IF NOT EXISTS cases (
        case_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        instrument TEXT,
        regime TEXT,
        strategy TEXT,
        decision TEXT,
        confidence REAL,
        features_json TEXT NOT NULL,
        selected_strike REAL,
        option_type TEXT,
        trade_id TEXT,
        outcome TEXT,
        pnl REAL,
        return_pct REAL
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_cases_trade ON cases(trade_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_cases_outcome ON cases(outcome)")
    c.commit()
    return c

def _num(v):
    try:
        x=float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None

def _features(summary, score_result=None):
    ind = summary.get("indicators") or {}
    factors = {}
    if score_result and getattr(score_result, "factors", None):
        for f in score_result.factors:
            if hasattr(f, "name"):
                factors[f.name] = _num(getattr(f, "score_pct", None))
            elif isinstance(f, dict):
                name = f.get("name")
                if name:
                    factors[name] = _num(f.get("score_pct"))
    return {
        "local_score": _num(getattr(score_result, "confidence", None)),
        "trend": factors.get("Trend"),
        "momentum": factors.get("Momentum"),
        "volume": factors.get("Volume"),
        "price_action": factors.get("Price Action"),
        "volatility": factors.get("Volatility"),
        "market_structure": factors.get("Market Structure"),
        "rsi": _num(ind.get("rsi14", ind.get("rsi"))),
        "adx": _num(ind.get("adx14", ind.get("adx"))),
        "atr_pct": _num((ind.get("atr14") / summary.get("last_candle", {}).get("close") * 100)
                         if ind.get("atr14") and summary.get("last_candle", {}).get("close") else ind.get("atr_pct")),
        "ema20": _num(ind.get("ema20")),
        "ema50": _num(ind.get("ema50")),
        "pcr": _num((summary.get("option_chain") or {}).get("pcr")),
    }

def record_candidate(summary, decision, score_result=None):
    case_id = "LC-" + uuid.uuid4().hex[:12].upper()
    features = _features(summary, score_result)
    regime = str(decision.market_regime or "")
    c = _db()
    c.execute("""INSERT INTO cases
        (case_id,created_at,instrument,regime,strategy,decision,confidence,
         features_json,selected_strike,option_type,outcome)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (case_id, datetime.now().isoformat(), summary.get("instrument"), regime,
         decision.strategy_used, decision.decision, float(decision.confidence_score),
         json.dumps(features), decision.selected_strike, decision.option_type, "PENDING"))
    c.commit(); c.close()
    return case_id

def attach_trade(case_id, trade_id):
    if not case_id or not trade_id: return
    c=_db()
    c.execute("UPDATE cases SET trade_id=? WHERE case_id=?", (trade_id, case_id))
    c.commit(); c.close()

def record_trade_outcome(trade_id, pnl, return_pct=None):
    if not trade_id: return
    outcome = "WIN" if float(pnl) > 0 else ("LOSS" if float(pnl) < 0 else "FLAT")
    c=_db()
    c.execute("""UPDATE cases SET outcome=?, pnl=?, return_pct=?
                 WHERE trade_id=?""", (outcome, float(pnl), return_pct, trade_id))
    c.commit(); c.close()

def _distance(a,b):
    # Conservative normalized distance; missing values are ignored.
    scales = {
        "local_score":20, "trend":30, "momentum":30, "volume":30,
        "price_action":30, "volatility":30, "market_structure":30,
        "rsi":20, "adx":15, "atr_pct":2, "ema20":5000, "ema50":5000, "pcr":0.5
    }
    vals=[]
    for k in FEATURE_KEYS:
        x,y=a.get(k),b.get(k)
        if x is None or y is None: continue
        try: vals.append(abs(float(x)-float(y))/scales[k])
        except Exception: pass
    return sum(vals)/len(vals) if vals else 999

def get_learning_context(summary, score_result=None, instrument=None, top_k=8):
    current=_features(summary, score_result)
    instrument = instrument or summary.get("instrument")
    c=_db()
    rows=c.execute("""SELECT case_id,instrument,regime,strategy,decision,confidence,
                             features_json,outcome,pnl,return_pct
                      FROM cases
                      WHERE outcome IN ('WIN','LOSS','FLAT') AND instrument=?
                      ORDER BY rowid DESC LIMIT 1000""",(instrument,)).fetchall()
    scored=[]
    for r in rows:
        try: feat=json.loads(r[6])
        except Exception: continue
        d=_distance(current,feat)
        scored.append((d,r,feat))
    scored.sort(key=lambda x:x[0])
    examples=[]
    for d,r,feat in scored[:max(1,int(top_k))]:
        examples.append({
            "similarity_distance": round(d,3),
            "regime":r[2],"strategy":r[3],"decision":r[4],
            "confidence":r[5],"outcome":r[7],
            "pnl":r[8],"return_pct":r[9],
        })
    stats=c.execute("""SELECT
          COUNT(*),
          SUM(CASE WHEN outcome='WIN' THEN 1 ELSE 0 END),
          SUM(CASE WHEN outcome='LOSS' THEN 1 ELSE 0 END),
          COALESCE(AVG(pnl),0),
          COALESCE(SUM(CASE WHEN pnl>0 THEN pnl ELSE 0 END),0),
          COALESCE(ABS(SUM(CASE WHEN pnl<0 THEN pnl ELSE 0 END)),0)
        FROM cases WHERE instrument=? AND outcome IN ('WIN','LOSS','FLAT')""",(instrument,)).fetchone()
    c.close()
    total,wins,losses,avg_pnl,gross_wins,gross_losses=stats
    return {
        "sample_size": int(total or 0),
        "win_rate_pct": round((wins/total)*100,2) if total else None,
        "average_pnl": round(float(avg_pnl or 0),2),
        "profit_factor": round(float(gross_wins)/float(gross_losses),2) if gross_losses else None,
        "similar_historical_cases": examples,
        "learning_note": "Use only as supporting evidence; current market data and hard risk rules take precedence."
    }


def get_setup_statistics(instrument, setup=None, regime=None):
    """Outcome statistics used by the deterministic quality gate.

    Strategy labels are imperfect historical proxies for setup classification;
    if an exact setup label has no sample, this falls back to regime+instrument,
    then instrument-wide data rather than inventing confidence.
    """
    c=_db()
    clauses=["instrument=?", "outcome IN ('WIN','LOSS','FLAT')"]
    args=[instrument]
    if regime:
        clauses.append("regime=?"); args.append(str(regime))
    if setup:
        # Newer cases may store setup in strategy; older data still contributes via fallback below.
        clauses.append("strategy=?"); args.append(str(setup))
    def q(cl,args):
        return c.execute(f"""SELECT COUNT(*),
          SUM(CASE WHEN outcome='WIN' THEN 1 ELSE 0 END),
          SUM(CASE WHEN outcome='LOSS' THEN 1 ELSE 0 END),
          COALESCE(AVG(pnl),0),
          COALESCE(SUM(CASE WHEN pnl>0 THEN pnl ELSE 0 END),0),
          COALESCE(ABS(SUM(CASE WHEN pnl<0 THEN pnl ELSE 0 END)),0)
          FROM cases WHERE {' AND '.join(cl)}""",args).fetchone()
    row=q(clauses,args)
    if (row[0] or 0)==0 and setup:
        clauses=["instrument=?", "outcome IN ('WIN','LOSS','FLAT')"]
        args=[instrument]
        if regime: clauses.append("regime=?"); args.append(str(regime))
        row=q(clauses,args)
    if (row[0] or 0)==0:
        row=q(["instrument=?", "outcome IN ('WIN','LOSS','FLAT')"],[instrument])
    c.close()
    total,wins,losses,avg_pnl,gross_wins,gross_losses=row
    return {
      "sample_size":int(total or 0),
      "wins":int(wins or 0), "losses":int(losses or 0),
      "win_rate_pct":round((wins/total)*100,2) if total else None,
      "average_pnl":round(float(avg_pnl or 0),2),
      "profit_factor":round(float(gross_wins)/float(gross_losses),2) if gross_losses else None,
    }
