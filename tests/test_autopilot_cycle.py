"""
Unit Tests for Headless Auto-Pilot Cycle Runner (GitHub Actions)
"""

from datetime import datetime
from pathlib import Path

from scripts.run_autopilot_cycle import (
    build_config_from_env,
    check_market_day,
    load_meta,
    run_cycle_once,
)


def test_check_market_day_weekday_weekend_and_holiday():
    # Regular Monday
    is_open, reason = check_market_day(datetime(2026, 12, 28, 10, 0), holidays={"2026-12-25"})
    assert is_open is True
    assert "Regular" in reason

    # Saturday
    is_open, reason = check_market_day(datetime(2026, 12, 26, 10, 0), holidays=set())
    assert is_open is False
    assert "Weekend" in reason

    # Sunday
    is_open, reason = check_market_day(datetime(2026, 12, 27, 10, 0), holidays=set())
    assert is_open is False
    assert "Weekend" in reason

    # Holiday on Friday
    is_open, reason = check_market_day(datetime(2026, 12, 25, 10, 0), holidays={"2026-12-25"})
    assert is_open is False
    assert "Holiday" in reason


def test_build_config_from_env_defaults_and_overrides(monkeypatch):
    monkeypatch.setenv("TRADING_STYLE", "DELIVERY")
    monkeypatch.setenv("ALLOCATED_CAPITAL", "250000")
    monkeypatch.setenv("RISK_PER_TRADE_PCT", "2.0")
    monkeypatch.setenv("MAX_ACTIVE_POSITIONS", "4")
    monkeypatch.setenv("MIN_CONFIDENCE", "0.70")

    cfg = build_config_from_env()
    assert cfg.trading_style == "DELIVERY"
    assert cfg.allocated_capital == 250000.0
    assert cfg.risk_per_trade_pct == 2.0
    assert cfg.max_active_positions == 4
    assert cfg.min_confidence == 0.70

    # Invalid trading style safely defaults to INTRADAY
    monkeypatch.setenv("TRADING_STYLE", "SCALPING")
    cfg_invalid = build_config_from_env()
    assert cfg_invalid.trading_style == "INTRADAY"


def test_run_cycle_once_skips_weekend_without_force(tmp_path):
    acc_file = tmp_path / "paper_account.json"
    meta_file = tmp_path / "autopilot_state.json"

    sunday = datetime(2026, 12, 27, 10, 0)
    res = run_cycle_once(
        account_file=acc_file,
        meta_file=meta_file,
        ist_now=sunday,
        force=False,
    )
    assert res["status"].startswith("SKIPPED_MARKET_CLOSED")
    assert res["trades_placed"] == 0
    assert not meta_file.exists()


def test_run_cycle_once_persists_state_and_summary(tmp_path, monkeypatch):
    acc_file = tmp_path / "paper_account.json"
    meta_file = tmp_path / "autopilot_state.json"
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    monday = datetime(2026, 12, 28, 10, 30)
    res = run_cycle_once(
        account_file=acc_file,
        meta_file=meta_file,
        ist_now=monday,
        force=True,
        price_fetcher=lambda syms: {s: 1500.0 for s in syms},
    )

    assert acc_file.exists()
    assert meta_file.exists()
    assert summary_file.exists()

    meta = load_meta(meta_file)
    assert meta["total_cycles"] == 1
    assert "cash_balance" in meta
    assert "Quant_Bot Auto-Pilot Cycle #1" in summary_file.read_text(encoding="utf-8")
    assert res["open_positions"] >= 0
