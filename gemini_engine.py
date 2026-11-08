"""Gemini trading reasoning engine for Trade Master.

Uses the official Google Gen AI Python SDK:
    client.models.generate_content(model="gemini-3.6-flash", ...)

The model is intentionally hard-set to Gemini 3.6 Flash. No model fallback is
used, so the bot never silently changes the configured Gemini model.
"""
import json
import os
import time
import threading
from datetime import datetime
from typing import Optional, List, Literal

try:
    from pydantic import ValidationError
except ImportError:
    ValidationError = ValueError

from pydantic import BaseModel, Field
from config import IST
from secure_credentials import GEMINI_API_KEY_1, GEMINI_API_KEY_2, GEMINI_CALLS_PER_KEY

try:
    from google import genai
    from google.genai import types
except ImportError as exc:
    genai = None
    types = None
    _GENAI_IMPORT_ERROR = exc
else:
    _GENAI_IMPORT_ERROR = None


GEMINI_MODEL = "gemini-3.6-flash"

# Two-key sequential rotation. Key 1 receives calls 1-18, then key 2 receives
# calls 19-36. The counter resets automatically on each IST calendar day.
_GEMINI_LOCK = threading.Lock()
_GEMINI_DAY = None
_GEMINI_CALL_COUNT = 0


def _next_gemini_key() -> tuple[str | None, int, int]:
    global _GEMINI_DAY, _GEMINI_CALL_COUNT
    today = datetime.now(IST).date().isoformat()
    with _GEMINI_LOCK:
        if _GEMINI_DAY != today:
            _GEMINI_DAY = today
            _GEMINI_CALL_COUNT = 0
        if _GEMINI_CALL_COUNT >= GEMINI_CALLS_PER_KEY * 2:
            return None, _GEMINI_CALL_COUNT, 0
        key_index = 1 if _GEMINI_CALL_COUNT < GEMINI_CALLS_PER_KEY else 2
        key = GEMINI_API_KEY_1 if key_index == 1 else GEMINI_API_KEY_2
        _GEMINI_CALL_COUNT += 1
        return (key or "").strip(), _GEMINI_CALL_COUNT, key_index


def gemini_usage_status() -> dict:
    today = datetime.now(IST).date().isoformat()
    with _GEMINI_LOCK:
        if _GEMINI_DAY != today:
            return {"date": today, "calls_today": 0, "active_key": 1, "remaining_total": GEMINI_CALLS_PER_KEY * 2}
        active_key = 1 if _GEMINI_CALL_COUNT < GEMINI_CALLS_PER_KEY else 2
        return {
            "date": today,
            "calls_today": _GEMINI_CALL_COUNT,
            "active_key": active_key if _GEMINI_CALL_COUNT < GEMINI_CALLS_PER_KEY * 2 else 0,
            "remaining_total": max(0, GEMINI_CALLS_PER_KEY * 2 - _GEMINI_CALL_COUNT),
        }


class TradeDecision(BaseModel):
    decision: Literal["BUY", "WAIT", "EXIT"]
    confidence_score: float = Field(default=0.0, ge=0.0, le=100.0)
    market_regime: str = "UNKNOWN"
    strategy_used: str = "NONE"
    reasons: List[str] = Field(default_factory=list)
    selected_strike: Optional[float] = None
    option_type: Optional[Literal["CALL", "PUT"]] = None
    entry_price: Optional[float] = None
    stop_loss: Optional[float] = None
    target_price: Optional[float] = None
    target_price_1: Optional[float] = None
    target_price_2: Optional[float] = None
    target_price_3: Optional[float] = None
    risk_reward_ratio: Optional[float] = None
    exit_conditions: List[str] = Field(default_factory=list)



SYSTEM_INSTRUCTION = """You are the Trade Master intraday index-options decision engine.

PRIMARY OBJECTIVE
- Use the latest supplied current balance on every call.
- Calculate T1 profit objective = current_balance * 4%.
- T1 is the first and highest-priority profit objective.
- Example: ₹10,000 balance -> T2 objective ₹400. Example: ₹25,000 -> ₹1,000.
- Never replace T1 with a random fixed target or arbitrary point target.
- If the supplied contract cannot realistically reach T1 with acceptable risk/liquidity, return WAIT.
- The objective is to deploy the MAXIMUM practical portion of the latest balance on the selected trade, subject to the hard stop-loss budget, affordability, lot size, liquidity, spread, and all other risk gates. Never under-deploy capital merely because a cheaper strike is available.

RISK / STOP-LOSS
- Opening entries are BUY ONLY. Never open a short/sell option position.
- Bullish setup -> BUY CALL. Bearish setup -> BUY PUT.
- On the first trade, the maximum intended rupee loss budget is ₹600.
- After a profitable completed trade, the latest NET profit becomes the next trade's maximum SL budget.
- Use the supplied recovery/SL budget exactly; never invent another loss budget.
- The 4% T2 is a PROFIT objective, not a 4% loss allowance.

TARGET MANAGEMENT
- The 4% capital profit objective is the FINAL T2 objective, not T1.
- T2 profit objective = current_balance * 4%.
- T1 profit objective = 70% of T2, i.e. current_balance * 2.8%.
- T1 is a protected milestone, not the final exit. The trade should continue toward T2 after T1.
- When price reaches 80% of the distance from entry to T2, the active stop must be moved to T1. This is a PRE-T2 PROFIT LOCK; do not wait for T1 itself to be reached before applying this 80%-progress rule.
- T2 is the FINAL target. When T2 is reached, exit the entire position.
- Do not create or rely on a T3 target for this strategy.
- If the market cannot realistically reach the 4% T2 objective with acceptable risk/liquidity, return WAIT.
- T2 continuation does not require a speculative third target; T2 itself is the only final objective.

ANALYSIS
- Validate market freshness and option-chain quality.
- TIMEFRAME POLICY (MANDATORY): Use ONLY 1-minute, 3-minute, 5-minute, and 15-minute data. Never use, request, infer, or mention 30-minute, 1-hour, 60-minute, daily, weekly, or any other timeframe.
- 1m + 3m are ENTRY-CONFIRMATION timeframes. They should confirm timing/momentum and should carry the strongest weight for immediate entry timing.
- 5m is the PRIMARY TRADE-DIRECTION timeframe. A BUY CALL requires bullish 5m direction; a BUY PUT requires bearish 5m direction.
- 15m is INFORMATION/CONTEXT ONLY. It may strengthen or weaken confidence and may be mentioned in the reasoning, but 15m alone must NEVER hard-reject a trade whose 1m/3m entry confirmation and 5m primary direction are valid.
- Do not reject solely because 15m opposes the trade. Treat that as a context/risk factor and require stronger 1m/3m/5m evidence if needed.
- If a permitted timeframe is not supplied, do not invent it; rely only on the permitted timeframes that are actually available.
- Analyze the supplied 1m/3m/5m/15m candles, market structure, trend/regime, momentum, volume, VWAP, EMA, RSI, ADX, Supertrend, support/resistance, CPR/ORB where supplied, SMC/liquidity, and option-chain OI/IV/spread.
- Review the local engine direction and confidence.
- If local confidence is below the configured gate, return WAIT.
- Gemini confidence must meet the configured gate.
- Local and Gemini direction must agree.
- Never invent strike, price, OI, IV, volume, or indicator values.
- STRIKE SELECTION IS A CORE DECISION: inspect ALL supplied candidate strikes for the required CALL/PUT side. Do not automatically choose the nearest ATM or cheapest premium.
- Select the strike that gives the best combination of: (1) strong directional response to the underlying move, (2) high liquidity/OI, (3) tight spread, (4) sufficient premium movement to reach the 4% T2 objective, (5) a technically valid stop that fits the current SL budget, and (6) the highest practical capital deployment/whole-lot utilization without breaking the hard risk budget.
- When multiple strikes are otherwise comparable, prefer the one that allows the highest affordable whole-lot deployment of the current balance while remaining within the SL budget.
- Do not select an unnecessarily far OTM strike just because its premium is cheap; do not select an expensive deep ITM strike merely to consume capital. Optimize for risk-adjusted capital efficiency and realistic T2 reachability.
- The selected_strike MUST be one of the exact strikes present in the supplied option chain.
- The selected option_type MUST be CALL or PUT and the entry MUST be BUY.
- Never force a trade.

DECISION
- Return BUY + CALL for bullish setups or BUY + PUT for bearish setups.
- Return WAIT for insufficient, stale, contradictory, or untradeable evidence.
- The external risk engine remains the final hard authority for position size and execution.
- Position sizing must use the maximum number of whole lots that are simultaneously affordable with the latest balance and allowed by the active SL budget. Do not intentionally reduce lots when additional lots remain affordable and within the hard risk limit.

OUTPUT
Return valid JSON only. No markdown fences and no commentary outside JSON.
Fields: decision, confidence_score, market_regime, strategy_used, reasons, selected_strike, option_type, entry_price, stop_loss, target_price, target_price_1, target_price_2, target_price_3, risk_reward_ratio, exit_conditions.
"""


def _require_sdk():
    if genai is None:
        raise RuntimeError(
            "The official Google Gen AI SDK is not installed. "
            "Run: pip install -U google-genai"
        ) from _GENAI_IMPORT_ERROR


def _parse_json(text: str) -> dict:
    """Parse Gemini JSON without attempting unsafe/truncated repairs."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Gemini returned empty text")
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Gemini JSON is incomplete/invalid at line {exc.lineno}, "
            f"column {exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(value, dict):
        raise ValueError(f"Gemini JSON root must be an object, got {type(value).__name__}")
    return value


def _extract_response_text(response) -> str:
    """Extract visible text even when SDK response.text is empty."""
    try:
        text = (getattr(response, "text", None) or "").strip()
        if text:
            return text
        candidates = getattr(response, "candidates", None) or []
        for candidate in candidates:
            content = getattr(candidate, "content", None)
            parts = getattr(content, "parts", None) or []
            chunks = []
            for part in parts:
                value = getattr(part, "text", None)
                if value:
                    chunks.append(str(value))
            if chunks:
                return "".join(chunks).strip()
    except Exception:
        pass
    return ""


def _response_diagnostics(response) -> str:
    """Return useful SDK diagnostics when response.text is empty."""
    parts = []
    try:
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            c = candidates[0]
            finish = getattr(c, "finish_reason", None)
            if finish:
                parts.append(f"finish_reason={finish}")
            finish_msg = getattr(c, "finish_message", None)
            if finish_msg:
                parts.append(f"finish_message={finish_msg}")
            content = getattr(c, "content", None)
            cparts = getattr(content, "parts", None) if content is not None else None
            if cparts is not None:
                parts.append(f"candidate_parts={len(cparts)}")
            safety = getattr(c, "safety_ratings", None)
            if safety:
                parts.append(f"safety_ratings={safety}")
        feedback = getattr(response, "prompt_feedback", None)
        if feedback:
            parts.append(f"prompt_feedback={feedback}")
    except Exception:
        pass
    return "; ".join(parts) or "no candidate/feedback diagnostics were provided by the SDK"


def _is_daily_quota_429(exc) -> bool:
    text = _sdk_error_text(exc).lower()
    return (
        "generate_content_freetier_requests" in text
        or "generaterequestsperdayperprojectpermodel-freetier" in text
        or ("quota exceeded for metric" in text and "free_tier" in text)
        or "daily quota" in text
        or "quota_exceeded" in text
    )


def _sdk_error_code(exc) -> int | None:
    for attr in ("code", "status_code", "http_status_code"):
        value = getattr(exc, attr, None)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
    return None


def _sdk_error_text(exc) -> str:
    return str(exc).strip() or exc.__class__.__name__


def _format_sdk_error(exc, model_name: str) -> str:
    code = _sdk_error_code(exc)
    message = _sdk_error_text(exc)
    if code == 404:
        hint = (
            f"Model '{model_name}' is unavailable for this API project. "
            "Check the enabled Gemini models for the API key/project."
        )
    elif code == 429:
        if _is_daily_quota_429(exc):
            hint = "Gemini daily free-tier project/model quota is exhausted; do not retry repeatedly. Increase quota/billing or wait for the quota reset."
        else:
            hint = "Gemini quota/rate limit reached; retry with backoff only when the quota is retryable."
    elif code in (500, 502, 503, 504):
        hint = "Gemini service/model capacity is temporarily unavailable; retry/backoff is appropriate."
    elif code in (401, 403):
        hint = "Check GEMINI_API_KEY permissions, the Google AI Studio project, and billing/quota."
    else:
        hint = "Check the Gemini API response and configuration."
    prefix = f"HTTP {code} " if code else ""
    return f"Gemini API error: {prefix}on {model_name}: {message}. {hint}"


def _build_client(api_key: str):
    _require_sdk()
    return genai.Client(api_key=api_key)


def test_gemini_api(api_key: str | None = None, model: str | None = None, timeout: int = 20) -> dict:
    """Make a tiny real Gemini SDK request for Settings/diagnostics."""
    del timeout  # The SDK manages request transport timeouts.
    if api_key is not None:
        key = api_key.strip()
        key_number = "manual"
    else:
        key, _, key_number = _next_gemini_key()
    if not key:
        return {"ok": False, "stage": "configuration", "error": "Both hardcoded Gemini API keys are exhausted or not configured."}

    model_name = GEMINI_MODEL
    try:
        client = _build_client(key)
        response = client.models.generate_content(
            model=model_name,
            contents="Reply with exactly OK. Do not reason or explain.",
            config={
                "thinking_config": {"thinking_level": "minimal"},
            },
        )
        text = _extract_response_text(response)
        if not text:
            diagnostics = _response_diagnostics(response)
            return {
                "ok": False,
                "stage": "response",
                "model": model_name,
                "error": f"Gemini returned no visible text. {diagnostics}",
            }
        return {
            "ok": True,
            "stage": "complete",
            "model": model_name,
            "response": text[:200],
        }
    except Exception as exc:
        code = _sdk_error_code(exc)
        return {
            "ok": False,
            "stage": "api" if code else "network",
            "model": model_name,
            "http_status": code,
            "error": _format_sdk_error(exc, model_name),
        }


def _safe_wait_for_retry(exc, attempt: int):
    """Bounded backoff. Respect a retry hint when the SDK exposes one."""
    retry_after = getattr(exc, "retry_after", None)
    try:
        if retry_after is not None and hasattr(retry_after, "total_seconds"):
            delay = float(retry_after.total_seconds())
        elif retry_after is not None:
            delay = float(retry_after)
        else:
            # Small, bounded application retry. The SDK already handles its
            # own transient retries, so this must never become a retry storm.
            delay = min(2 ** (attempt + 1), 8)
    except (TypeError, ValueError):
        delay = min(2 ** (attempt + 1), 8)
    time.sleep(max(1.0, min(delay, 15.0)))


def get_trade_decision(
    market_summary: dict,
    learning_context: dict | None = None,
    local_analysis: dict | None = None,
) -> TradeDecision:
    api_key, call_number, key_number = _next_gemini_key()
    if not api_key:
        return TradeDecision(
            decision="WAIT",
            confidence_score=0.0,
            market_regime="UNKNOWN",
            strategy_used="GEMINI_DUAL_KEY_LIMIT",
            reasons=[
                "Both configured Gemini API keys have completed their 18-call allocation for today.",
                "No further Gemini calls will be attempted until the next IST day.",
            ],
            exit_conditions=["Do not enter a new trade from this Gemini response."],
        )

    # HARD-SET: do not read another model name from the environment and do not
    # fall back to another Gemini model.
    model = GEMINI_MODEL
    retries = max(0, min(1, int(os.environ.get("GEMINI_RETRIES", "1"))))

    context = {
        "current_market": market_summary,
        "local_engine": local_analysis or {},
        "validated_learning_memory": learning_context or {},
        "decision_contract": {
            "provider": "Gemini",
            "model": GEMINI_MODEL,
            "gemini_is_trade_second_stage": True,
            "both_confidences_must_pass": True,
            "direction_must_agree": True,
            "entry_side": "BUY_ONLY",
            "bearish_setup_action": "BUY_PUT",
            "hard_risk_rules_are_external": True,
        },
    }

    contents = json.dumps(context, default=str, separators=(",", ":"))

    _require_sdk()
    client = _build_client(api_key)

    for attempt in range(retries + 1):
        try:
            # REQUIRED OFFICIAL SDK CALL:
            response = client.models.generate_content(
                model="gemini-3.6-flash",
                contents=contents,
                config={
                    "system_instruction": SYSTEM_INSTRUCTION,
                    "max_output_tokens": 1200,
                    "thinking_config": {"thinking_level": "minimal"},
                    "response_mime_type": "application/json",
                    "response_schema": TradeDecision,
                },
            )

            # Structured output is the primary path. The SDK can parse the
            # response directly into our Pydantic model. Only fall back to
            # response.text when parsed is unavailable.
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, TradeDecision):
                return parsed
            if parsed is not None:
                return TradeDecision.model_validate(parsed)

            text = _extract_response_text(response)
            if not text:
                raise ValueError(
                    "Gemini returned no structured result. " + _response_diagnostics(response)
                )
            decision = TradeDecision.model_validate(_parse_json(text))
            return decision

        except Exception as exc:
            code = _sdk_error_code(exc)
            detail = _format_sdk_error(exc, model)

            # Daily free-tier quota exhaustion is not fixed by a short retry.
            if code == 429 and _is_daily_quota_429(exc):
                return TradeDecision(
                    decision="WAIT",
                    confidence_score=0.0,
                    market_regime="UNKNOWN",
                    strategy_used="GEMINI_DAILY_QUOTA_EXHAUSTED",
                    reasons=[detail, "Gemini daily project/model quota is exhausted; no further Gemini calls will be attempted in this cycle."],
                    exit_conditions=["Do not enter a new trade from this Gemini response."],
                )

            if code == 429 and attempt < retries:
                _safe_wait_for_retry(exc, attempt)
                continue

            if code in (408, 500, 502, 503, 504) and attempt < retries:
                _safe_wait_for_retry(exc, attempt)
                continue

            if code == 429:
                return TradeDecision(
                    decision="WAIT",
                    confidence_score=0.0,
                    market_regime="UNKNOWN",
                    strategy_used="GEMINI_RATE_LIMIT",
                    reasons=[detail, "Gemini request was rate-limited; this cycle is safely WAIT."],
                    exit_conditions=["Do not enter a new trade from this Gemini response."],
                )

            # A malformed/empty structured response is a model-response problem,
            # not a reason to stop the trading engine. Fail closed to WAIT.
            return TradeDecision(
                decision="WAIT",
                confidence_score=0.0,
                market_regime="UNKNOWN",
                strategy_used="GEMINI_STRUCTURED_OUTPUT_WAIT",
                reasons=[
                    f"Gemini response could not be validated: {exc}",
                    "No trade is allowed from an invalid or incomplete Gemini response.",
                ],
                exit_conditions=["Do not enter a new trade from this Gemini response."],
            )

    raise RuntimeError(f"Gemini AI call failed on the hard-set model {GEMINI_MODEL}.")


def generate_structured(system_instruction: str, payload: dict, schema, max_output_tokens: int = 900, retries: int | None = None):
    """Generic structured Gemini call used by the Telegram bridge.

    Uses the same hard-set model and the same two-key rotation as the AI
    Trader, but with a caller-supplied system instruction + response schema,
    so a Telegram signal is judged on its own terms instead of through the
    AI Trader's full capital-ladder decision prompt.

    Returns (parsed_model_or_None, error_text). Never raises.
    """
    api_key, call_number, key_number = _next_gemini_key()
    if not api_key:
        return None, "Gemini daily call allocation for both keys is used up for today."
    try:
        _require_sdk()
        client = _build_client(api_key)
    except Exception as exc:
        return None, f"Gemini SDK/client error: {exc}"

    contents = json.dumps(payload, default=str, separators=(",", ":"))
    # Callers may force a strict one-attempt flow. The Telegram bridge uses
    # retries=0 so one Telegram message can never create a retry storm or a
    # second Gemini API request.
    if retries is None:
        retries = max(0, min(1, int(os.environ.get("GEMINI_RETRIES", "1"))))
    else:
        retries = max(0, int(retries))
    last_error = ""
    for attempt in range(retries + 1):
        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=contents,
                config={
                    "system_instruction": system_instruction,
                    "max_output_tokens": max_output_tokens,
                    "thinking_config": {"thinking_level": "minimal"},
                    "response_mime_type": "application/json",
                    "response_schema": schema,
                },
            )
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, schema):
                return parsed, ""
            if parsed is not None:
                return schema.model_validate(parsed), ""
            text = _extract_response_text(response)
            if not text:
                raise ValueError("Gemini returned no structured result. " + _response_diagnostics(response))
            return schema.model_validate(_parse_json(text)), ""
        except Exception as exc:
            code = _sdk_error_code(exc)
            last_error = _format_sdk_error(exc, GEMINI_MODEL)
            if code == 429 and _is_daily_quota_429(exc):
                return None, last_error
            if code in (408, 429, 500, 502, 503, 504) and attempt < retries:
                _safe_wait_for_retry(exc, attempt)
                continue
            return None, last_error
    return None, last_error or "Gemini call failed."
