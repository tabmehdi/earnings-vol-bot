from pathlib import Path

import pytest

from evbot.config import CONFIG_ENV_VAR, DEFAULT_CONFIG_PATH, load_config


def test_default_config_loads_strategy_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)

    config = load_config()

    assert config.filters.min_avg_volume_30d == 1_500_000
    assert config.filters.min_iv30_rv30 == 1.25
    assert config.filters.max_term_slope == -0.00406
    assert config.structure.back_target_days == 30
    assert config.structure.back_min_gap_days == 21


def test_default_config_loads_the_fill_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)

    fills = load_config().fills

    assert fills.label == "prior-2026-12"
    assert (fills.alpha_tight, fills.alpha_medium, fills.alpha_wide) == (0.55, 0.65, 0.75)
    assert (fills.tight_below, fills.wide_above) == (0.05, 0.15)
    assert fills.package_discount == 0.8
    assert fills.commission_per_contract == 0.65
    assert fills.starting_equity == 100_000


def test_default_config_loads_the_earnings_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)

    earnings = load_config().earnings

    assert (earnings.retry_minutes, earnings.refresh_minutes_before_close) == (60, 30)
    assert (earnings.min_rows, earnings.max_bad_row_share) == (1000, 0.01)
    assert (earnings.max_copy_age_days, earnings.max_retries) == (4, 1)
    assert earnings.max_fetch_seconds == 60


def test_default_config_loads_the_sync_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)

    sync = load_config().sync

    assert sync.eod_start == "16:15"
    assert (sync.flush_seconds, sync.retry_max_seconds, sync.stop_timeout_seconds) == (2, 300, 20)


def test_misspelled_key_is_rejected(tmp_path: Path) -> None:
    text = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
    path = tmp_path / "strategy.toml"
    path.write_text(text.replace("min_iv30_rv30", "min_iv30_rv3"), encoding="utf-8")

    with pytest.raises(TypeError):
        load_config(path)


def test_env_var_overrides_default_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    text = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
    path = tmp_path / "strategy.toml"
    path.write_text(text.replace("min_iv30_rv30 = 1.25", "min_iv30_rv30 = 2.5"), "utf-8")
    monkeypatch.setenv(CONFIG_ENV_VAR, str(path))

    assert load_config().filters.min_iv30_rv30 == 2.5


def test_default_config_loads_pricing_and_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)

    config = load_config()

    assert config.pricing.risk_free_rate == 0.045
    assert config.metrics.iv_days == 30
    assert config.metrics.rv_window == 30
    assert config.metrics.volume_window == 30
    assert config.metrics.trading_days_per_year == 252
    assert config.metrics.max_iv_input_spread_pct == 0.50


def test_default_config_loads_market_data_and_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)

    config = load_config()

    assert config.market_data.options_feed == "indicative"
    assert config.market_data.spot_feed == "iex"
    assert config.market_data.history_feed == "sip"
    assert config.market_data.strike_range_pct == 0.25
    assert config.market_data.max_quote_age_seconds == 300
    assert config.market_data.alpaca_requests_per_minute == 180
    assert config.market_data.fred_url == "https://api.stlouisfed.org/fred/series/observations"
    assert config.market_data.fred_series == "DGS3MO"
    assert config.market_data.fred_requests_per_minute == 30
    assert config.storage.snapshot_dir == "data/snapshots"
    assert config.storage.signals_dir == "data/signals"
    assert config.storage.logs_dir == "data/logs"
    assert config.storage.locks_dir == "data/locks"


def test_default_config_loads_session_and_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)

    config = load_config()

    assert config.schedule.session_start == "09:00"
    assert config.schedule.scan_minutes_before_close == 25
    assert config.schedule.entry_minutes_before_close == 16
    assert config.schedule.slow_scan_minutes == 5
    assert config.schedule.entry_cutoff_minutes_before_close == 5
    assert config.execution.max_risk_per_trade_pct == 0.02
    assert config.execution.max_contracts == 10
    assert config.execution.max_spread_cost_pct == 0.35
    assert config.execution.max_open_positions == 5
    assert config.execution.max_committed_pct == 0.20
    assert config.storage.trades_dir == "data/trades"


def test_the_risk_section_has_the_minimum_debit() -> None:
    risk = load_config().risk

    assert (risk.min_debit, risk.enforce_min_debit) == (0.50, True)
    assert risk.enforce_spread_cost is False
