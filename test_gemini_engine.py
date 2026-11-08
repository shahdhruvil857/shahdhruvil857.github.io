import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import gemini_engine as ge


GOOD_JSON = """{
  "decision": "WAIT",
  "confidence_score": 72,
  "market_regime": "NEUTRAL",
  "strategy_used": "test",
  "reasons": ["test"],
  "selected_strike": null,
  "option_type": null,
  "entry_price": null,
  "stop_loss": null,
  "target_price": null,
  "target_price_1": null,
  "target_price_2": null,
  "target_price_3": null,
  "risk_reward_ratio": null,
  "exit_conditions": []
}"""


class FakeSDKError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class FakeModels:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, SimpleNamespace):
            return item
        return SimpleNamespace(text=item, parsed=None, candidates=[], prompt_feedback=None)


class FakeClient:
    def __init__(self, responses):
        self.models = FakeModels(responses)


class GeminiEngineTests(unittest.TestCase):
    def test_successful_call_uses_required_model(self):
        fake = FakeClient([GOOD_JSON])
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False), patch.object(ge, "_build_client", return_value=fake), patch.object(ge, "_require_sdk", return_value=None):
            result = ge.get_trade_decision({"price": 100}, local_analysis={"confidence": 80})
        self.assertEqual(result.decision, "WAIT")
        self.assertEqual(result.confidence_score, 72)
        call = fake.models.calls[0]
        self.assertEqual(call["model"], "gemini-3.6-flash")
        self.assertIn("contents", call)
        self.assertIn("config", call)
        self.assertEqual(call["config"]["response_mime_type"], "application/json")
        self.assertIs(call["config"]["response_schema"], ge.TradeDecision)

    def test_503_retries_same_hard_set_model(self):
        fake = FakeClient([
            FakeSDKError("capacity", 503),
            FakeSDKError("capacity", 503),
            FakeSDKError("capacity", 503),
        ])
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_RETRIES": "2"}, clear=False), patch.object(ge, "_build_client", return_value=fake), patch.object(ge, "_require_sdk", return_value=None), patch.object(ge.time, "sleep"):
            result = ge.get_trade_decision({"price": 100})
        self.assertEqual(len(fake.models.calls), 3)
        self.assertTrue(all(c["model"] == "gemini-3.6-flash" for c in fake.models.calls))
        self.assertEqual(result.decision, "WAIT")

    def test_malformed_json_returns_error_instead_of_partial_repair(self):
        fake = FakeClient(['{\n  "decision": "WAIT",\n  "reasons": "unterminated'])
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_RETRIES": "0"}, clear=False), patch.object(ge, "_build_client", return_value=fake), patch.object(ge, "_require_sdk", return_value=None):
            result = ge.get_trade_decision({"price": 100})
        self.assertEqual(result.decision, "WAIT")
        self.assertEqual(result.strategy_used, "GEMINI_STRUCTURED_OUTPUT_WAIT")
        self.assertIn("invalid", " ".join(result.reasons).lower())

    def test_empty_response_is_safe_wait(self):
        fake = FakeClient([SimpleNamespace(text="", candidates=[], prompt_feedback=None)])
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_RETRIES": "0"}, clear=False), patch.object(ge, "_build_client", return_value=fake), patch.object(ge, "_require_sdk", return_value=None):
            result = ge.get_trade_decision({"price": 100})
        self.assertEqual(result.decision, "WAIT")
        self.assertEqual(result.strategy_used, "GEMINI_STRUCTURED_OUTPUT_WAIT")
        self.assertIn("no structured result", " ".join(result.reasons).lower())

    def test_429_returns_safe_wait_after_retries(self):
        fake = FakeClient([
            FakeSDKError("Resource exhausted", 429),
            FakeSDKError("Resource exhausted", 429),
            FakeSDKError("Resource exhausted", 429),
        ])
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_RETRIES": "2"}, clear=False), patch.object(ge, "_build_client", return_value=fake), patch.object(ge, "_require_sdk", return_value=None), patch.object(ge.time, "sleep"):
            result = ge.get_trade_decision({"price": 100})
        self.assertEqual(result.decision, "WAIT")
        self.assertEqual(result.strategy_used, "GEMINI_RATE_LIMIT")

    def test_missing_key_is_clear(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            with self.assertRaises(RuntimeError) as ctx:
                ge.get_trade_decision({"price": 100})
        self.assertEqual(str(ctx.exception), "GEMINI_API_KEY is not configured.")

    def test_connection_test_extracts_candidate_part_text(self):
        part = SimpleNamespace(text="OK")
        content = SimpleNamespace(parts=[part])
        candidate = SimpleNamespace(content=content, finish_reason="STOP", safety_ratings=None)
        fake = FakeClient([SimpleNamespace(text="", parsed=None, candidates=[candidate], prompt_feedback=None)])
        with patch.object(ge, "_build_client", return_value=fake), patch.object(ge, "_require_sdk", return_value=None):
            result = ge.test_gemini_api(api_key="test-key")
        self.assertTrue(result["ok"])
        self.assertEqual(result["response"], "OK")

    def test_connection_test_uses_same_model(self):
        fake = FakeClient(["OK"])
        with patch.object(ge, "_build_client", return_value=fake), patch.object(ge, "_require_sdk", return_value=None):
            result = ge.test_gemini_api(api_key="test-key")
        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "gemini-3.6-flash")
        self.assertEqual(result["response"], "OK")
        self.assertEqual(fake.models.calls[0]["model"], "gemini-3.6-flash")


if __name__ == "__main__":
    unittest.main(verbosity=2)
