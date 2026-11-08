from pathlib import Path


def test_no_legacy_exit_engine_call():
    source = Path(__file__).with_name("paper_trading.py").read_text(encoding="utf-8")
    assert "exit_engine.evaluate_exit" not in source


def test_no_forced_square_off():
    source = Path(__file__).with_name("candle_pipeline.py").read_text(encoding="utf-8")
    assert "force_time_exit=True" not in source


def test_no_user_target_controls():
    source = Path(__file__).with_name("settings_panel.py").read_text(encoding="utf-8")
    for label in ("Target 1 Premium", "Target 2 Premium", "Target 3 Premium", "Initial Stop Loss Premium", "Trailing Distance"):
        assert label not in source


def test_t3_is_not_manual_exit_only():
    source = Path(__file__).with_name("paper_trading.py").read_text(encoding="utf-8")
    assert 'position["manual_exit_only"] = False' in source
    assert 'Strategy T3 target achieved' in source
