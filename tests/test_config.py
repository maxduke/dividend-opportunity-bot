import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CHECK_INTERVAL_SECONDS", "１２"),
        ("VALUATION_CACHE_HOURS", "nan"),
        ("BOND_CACHE_HOURS", "inf"),
        ("ENABLE_INTRADAY_MONITOR", "yes"),
        ("ENABLE_AKSHARE_PROXY_PATCH", "1"),
        ("FETCH_FAILURE_THRESHOLD", "0"),
        ("FETCH_RETRY_DELAY_SECONDS", "-1"),
        ("DAILY_BRIEFING_TIMES", "25:00"),
        ("DAILY_BRIEFING_TIMES", "a:b"),
        ("BROAD_MARKET_SYMBOL", ""),
        ("MIN_VALUATION_SCORE_FOR_OPPORTUNITY", "46"),
        ("ENABLE_DRAWDOWN_DIAGNOSTICS", "maybe"),
        ("ENABLE_DRAWDOWN_SHADOW", "true"),
        ("DRAWDOWN_HISTORY_DAYS", "500"),
        ("OPPORTUNITY_ACTIVE_MODEL", "unknown_model"),
        ("OPPORTUNITY_ACTIVE_MODEL", "v2_dd_0_25_v1"),
        ("OPPORTUNITY_ACTIVE_MODEL", "v2_dd_15_10_v1"),
        ("MARKET_DATA_PROVIDER", "unknown_provider"),
        ("MARKET_DATA_PROVIDER", "hithink"),
    ],
)
def test_invalid_config_is_reported_without_traceback(name, value):
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            name: value,
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "配置错误" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("briefing_times", ["", "9:30,1:2"])
def test_valid_briefing_times_are_accepted(briefing_times):
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "DAILY_BRIEFING_TIMES": briefing_times,
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_active_candidate_model_passes_validation_with_diagnostics():
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "ENABLE_DRAWDOWN_DIAGNOSTICS": "true",
            "OPPORTUNITY_ACTIVE_MODEL": "v2_dd_15_10_v1",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_drawdown_diagnostics_and_shadow_together_pass_validation():
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "ENABLE_DRAWDOWN_DIAGNOSTICS": "true",
            "ENABLE_DRAWDOWN_SHADOW": "true",
            "DRAWDOWN_HISTORY_DAYS": "1800",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_hithink_config_passes_with_key_file_and_skips_proxy_token_check(tmp_path):
    key_file = tmp_path / "fuyao.key"
    key_file.write_text("dummy-test-key\n", encoding="utf-8")
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "MARKET_DATA_PROVIDER": "hithink",
            "HITHINK_API_KEY": "",
            "HITHINK_API_KEY_FILE": str(key_file),
            "ENABLE_AKSHARE_PROXY_PATCH": "true",
            "AKSHARE_PROXY_AUTH_TOKEN": "",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_active_candidate_model_passes_validation_with_diagnostics():
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "ENABLE_DRAWDOWN_DIAGNOSTICS": "true",
            "OPPORTUNITY_ACTIVE_MODEL": "v2_dd_15_10_v1",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("model", ["v1", "v2", "V2"])
def test_legacy_scoring_model_env_is_ignored_without_error(model):
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "SCORING_MODEL": model,
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_active_candidate_model_passes_validation_with_diagnostics():
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "ENABLE_DRAWDOWN_DIAGNOSTICS": "true",
            "OPPORTUNITY_ACTIVE_MODEL": "v2_dd_15_10_v1",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_drawdown_diagnostics_and_shadow_together_pass_validation():
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "ENABLE_DRAWDOWN_DIAGNOSTICS": "true",
            "ENABLE_DRAWDOWN_SHADOW": "true",
            "DRAWDOWN_HISTORY_DAYS": "1800",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_hithink_config_passes_with_key_file_and_skips_proxy_token_check(tmp_path):
    key_file = tmp_path / "fuyao.key"
    key_file.write_text("dummy-test-key\n", encoding="utf-8")
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "MARKET_DATA_PROVIDER": "hithink",
            "HITHINK_API_KEY": "",
            "HITHINK_API_KEY_FILE": str(key_file),
            "ENABLE_AKSHARE_PROXY_PATCH": "true",
            "AKSHARE_PROXY_AUTH_TOKEN": "",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_active_candidate_model_passes_validation_with_diagnostics():
    environment = os.environ.copy()
    environment.update(
        {
            "TELEGRAM_TOKEN": "test-token",
            "ADMIN_USER_ID": "12345",
            "ENABLE_DRAWDOWN_DIAGNOSTICS": "true",
            "OPPORTUNITY_ACTIVE_MODEL": "v2_dd_15_10_v1",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import validate_config; validate_config()"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
