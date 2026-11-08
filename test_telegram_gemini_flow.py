"""Offline regression checks for the Telegram-only Gemini calculation rules."""
from telegram_bridge import parse_signal, _telegram_exit_plan, _claim_telegram_ai_call


def check(condition, message):
    if not condition:
        raise AssertionError(message)


sig, info = parse_signal("BUY NIFTY 22550 PE Entry 38 SL 31 T1 45 T2 51")
check(info["kind"] == "COMPLETE", "Complete Telegram signal should parse")
check(sig.entry == 38.0, "Telegram entry must remain fixed")

sig2, info2 = parse_signal("BUY NIFTY 22550 PE Entry 38")
check(info2["kind"] == "COMPLETE", "SL/target are AI-calculated and must not be required by parser")
check(sig2.stop_loss is None and sig2.targets == [], "Missing message SL/targets should be allowed")

plan = _telegram_exit_plan(100, 25000, 65, [105], 600)
check(plan["raw_t2"] > 105, "Raw 4% target should exceed the message target in this case")
check(plan["target_price_2"] == 105.0, "Message target must cap T2 when 4% target goes above it")
check(plan["target_price_1"] > 100 and plan["target_price_1"] < 105, "T1 must be between entry and T2")
check(plan["stop_loss"] < 100, "Initial SL must be below BUY entry")
check(plan["pre_t2_lock_price"] > plan["target_price_1"] and plan["pre_t2_lock_price"] < plan["target_price_2"], "80% lock must be between T1 and T2")

key = "REGRESSION-TELEGRAM-ONCE"
first = _claim_telegram_ai_call(key)
second = _claim_telegram_ai_call(key)
check(first is True and second is False, "A Telegram message must be claimable only once")

print("Telegram Gemini flow regression checks: PASS")
