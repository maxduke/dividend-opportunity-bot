import asyncio
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.opportunity import (
    OpportunitySnapshot,
    _history_maturity,
    _history_spreads,
    evaluate_opportunity,
    format_opportunity_alert,
    format_opportunity_detail,
    record_rule_alert,
    record_rule_evaluation,
    save_opportunity_snapshot,
    should_send_opportunity_alert,
)
from src.valuation_fetcher import BondCurve


def _rule(**changes):
    values = {
        "id": 1,
        "user_id": 9,
        "asset_code": "510300",
        "asset_name": "红利ETF",
        "benchmark_code": "000922",
        "benchmark_name": "中证红利",
        "min_score": 60,
        "last_score": None,
        "last_level": None,
        "last_monitor_score": None,
        "last_monitor_level": None,
        "last_monitor_model": "v2",
        "last_alert_at": None,
    }
    values.update(changes)
    if "last_monitor_score" not in changes:
        values["last_monitor_score"] = values["last_score"]
    if "last_monitor_level" not in changes:
        values["last_monitor_level"] = values["last_level"]
    if "last_monitor_model" not in changes and values["last_monitor_score"] is None:
        values["last_monitor_model"] = None
    return values


def _snapshot(score, level):
    return OpportunitySnapshot(
        rule_id=1,
        asset_code="510300",
        asset_name="红利ETF",
        benchmark_code="000922",
        benchmark_name="中证红利",
        snapshot_at="2026-08-13T10:00:00+08:00",
        total_score=score,
        level=level,
        technical_price_basis="qfq_history_close",
    )


def test_alert_threshold_and_level_upgrade_logic():
    assert should_send_opportunity_alert(_rule(last_score=55, last_level="WATCH"), _snapshot(62, "MODERATE"))[0]
    assert not should_send_opportunity_alert(_rule(last_score=62, last_level="MODERATE"), _snapshot(65, "MODERATE"))[0]
    assert should_send_opportunity_alert(_rule(last_score=65, last_level="MODERATE"), _snapshot(77, "STRONG"))[0]
    assert not should_send_opportunity_alert(_rule(last_score=77, last_level="STRONG"), _snapshot(79, "STRONG"))[0]
    assert should_send_opportunity_alert(_rule(last_score=77, last_level="STRONG"), _snapshot(86, "RARE"))[0]


def test_alert_uses_monitor_baseline_even_when_display_is_newer():
    rule = _rule(min_score=70, last_score=75, last_level="STRONG",
                 last_monitor_score=65, last_monitor_level="MODERATE")
    assert should_send_opportunity_alert(rule, _snapshot(75, "STRONG")) == (True, "level-upgrade")


def test_cooldown_blocks_normal_crossing_but_upgrade_overrides():
    recent = "2026-08-13T11:00:00+08:00"
    rule = _rule(last_score=55, last_level="WATCH", last_alert_at=recent)
    now = datetime.fromisoformat("2026-08-13T12:00:00+08:00")
    assert not should_send_opportunity_alert(rule, _snapshot(62, "WATCH"), now=now)[0]
    assert should_send_opportunity_alert(rule, _snapshot(77, "STRONG"), now=now)[0]


def test_missing_valuation_cannot_create_strong_level():
    from src.metrics import classify_opportunity_level

    assert classify_opportunity_level(100, valuation_available=False) == "WATCH"


def test_alert_detail_contains_trigger_reason():
    assert "分数跨过该规则告警阈值" in format_opportunity_detail(
        _snapshot(62, "MODERATE"), alert_reason="threshold-crossing"
    )


def test_compact_alert_omits_pe_and_full_notes_but_detail_shows_dates():
    snapshot = _snapshot(78, "STRONG")
    snapshot.pe1 = 8.1
    snapshot.pe2 = 7.9
    snapshot.dividend_yield_used = 5.42
    snapshot.technical_price_date = "2026-08-24"
    snapshot.technical_price_basis = "qfq_realtime"
    snapshot.valuation_date = "2026-08-23"
    snapshot.cn10y_date = "2026-08-23"
    snapshot.cn10y_source = "chinabond"
    snapshot.data_notes = ["full audit note"]

    alert = format_opportunity_alert(snapshot, "level-upgrade")
    detail = format_opportunity_detail(snapshot)

    assert "PE1" not in alert and "PE2" not in alert and "full audit note" not in alert
    assert "使用 /opcheck 1" in alert
    assert "技术价格：2026-08-24" in detail
    assert "前复权实时价（qfq）" in detail and "中证估值：2026-08-23" in detail


@pytest.mark.parametrize("write", [record_rule_evaluation, record_rule_alert])
def test_critical_rule_state_write_propagates_sqlite_failure(monkeypatch, write):
    def fail(*args, **kwargs):
        assert kwargs["swallow_errors"] is False
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr("src.opportunity.db_execute", fail)
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        write(1, _snapshot(78, "STRONG"))


def test_alert_snapshot_is_a_critical_write(monkeypatch):
    def fail(*args, **kwargs):
        assert kwargs["swallow_errors"] is False
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr("src.opportunity.db_execute", fail)
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        save_opportunity_snapshot(_snapshot(78, "STRONG"), alert_sent=True)


def test_evaluate_opportunity_is_deterministic_with_supplied_data(
    monkeypatch, mock_calendar_preload
):
    dates = pd.date_range("2025-08-01", periods=300, freq="D")
    history = pd.DataFrame({"收盘": [100 + i * 0.01 for i in range(300)]}, index=dates)
    rule = _rule()
    valuation = {
        "valuation_date": "2026-08-13",
        "benchmark_name": "中证红利",
        "pe1": 8,
        "pe2": 7,
        "dividend_yield1": 5,
        "dividend_yield2": 5.2,
    }
    bond = {"yield_date": "2026-08-13", "cn10y": 1.8, "source": "chinabond"}
    context = SimpleNamespace(bot_data={})
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [bond])
    first = asyncio.run(evaluate_opportunity(rule, context, spot_price=102, hist_df=history))
    second = asyncio.run(evaluate_opportunity(rule, context, spot_price=102, hist_df=history))
    assert mock_calendar_preload.await_count == 2
    assert first.total_score == second.total_score
    assert first.dividend_bond_spread == pytest.approx(3.4)
    assert 0 <= first.total_score <= 100


def test_realtime_price_does_not_complete_251_day_history(monkeypatch):
    history = pd.DataFrame(
        {"收盘": [100.0] * 251},
        index=pd.date_range("2025-01-01", periods=251),
    )
    context = SimpleNamespace(bot_data={})
    monkeypatch.setattr(
        "src.opportunity.get_history_data_cached",
        AsyncMock(return_value=history),
    )
    monkeypatch.setattr(
        "src.opportunity.get_cached_valuation",
        AsyncMock(return_value=None),
    )

    snapshot = asyncio.run(
        evaluate_opportunity(_rule(), context, spot_price=90, hist_df=history)
    )

    assert snapshot.high_52w is None
    assert snapshot.drawdown_52w is None


def test_implicit_quote_fetch_uses_shared_failure_tracking(monkeypatch):
    from src.data_fetcher import RealtimeQuote

    history = pd.DataFrame(
        {"收盘": [100.0] * 300},
        index=pd.date_range("2025-01-01", periods=300),
    )
    quote = RealtimeQuote(101.0)
    fetch = AsyncMock(return_value=({"510300": quote}, True))
    monkeypatch.setattr("src.opportunity._fetch_all_realtime_quotes", fetch)
    monkeypatch.setattr(
        "src.opportunity.get_cached_valuation",
        AsyncMock(return_value=None),
    )

    snapshot = asyncio.run(
        evaluate_opportunity(_rule(), SimpleNamespace(bot_data={}), hist_df=history)
    )

    fetch.assert_awaited_once()
    assert fetch.await_args.args[1] == ["510300"]
    assert snapshot.spot_price == 101.0


def test_unadjusted_etf_fallback_disables_long_term_metrics(monkeypatch):
    monkeypatch.setattr("src.opportunity._now", lambda: datetime(2026, 8, 24, 10, tzinfo=ZoneInfo("Asia/Shanghai")))
    history = pd.DataFrame(
        {"收盘": [100.0] * 300},
        index=pd.date_range(end="2026-08-21", periods=300),
    )
    history.attrs["price_basis"] = "unadjusted_fallback"
    context = SimpleNamespace(bot_data={})
    monkeypatch.setattr(
        "src.opportunity.get_cached_valuation",
        AsyncMock(return_value=None),
    )
    history_fetch = AsyncMock(side_effect=AssertionError("supplied history must stay deterministic"))
    monkeypatch.setattr("src.opportunity.get_history_data_cached", history_fetch)

    snapshot = asyncio.run(
        evaluate_opportunity(_rule(), context, spot_price=90, hist_df=history)
    )

    assert snapshot.ma200 is None
    assert snapshot.high_52w is None
    assert snapshot.rsi6 is None
    assert snapshot.long_term_score == 0
    assert "ETF 复权历史数据不可用" in snapshot.data_notes[0]
    history_fetch.assert_not_awaited()


def test_degraded_detail_separates_spot_and_technical_price():
    snapshot = _snapshot(48, "WATCH")
    snapshot.price = 1.433
    snapshot.spot_price = 1.453
    snapshot.technical_price_date = "2026-08-21"
    snapshot.technical_price_basis = "unavailable"

    detail = format_opportunity_detail(snapshot)

    assert "⚠️ <b>部分评分</b>" in detail
    assert "现价：1.453" in detail
    assert "技术价：1.433" in detail
    assert "技术日期：2026-08-21" in detail
    assert "当前价：1.433" not in detail


def test_alert_gate_suppresses_only_missing_runtime_technical_basis():
    rule = _rule(last_score=40, min_score=60)
    degraded = _snapshot(70, "MODERATE")
    degraded.technical_price_basis = "unavailable"
    assert should_send_opportunity_alert(rule, degraded)[0] is False

    qfq_with_thin_valuation_history = _snapshot(70, "MODERATE")
    qfq_with_thin_valuation_history.technical_price_basis = "qfq_history_close"
    qfq_with_thin_valuation_history.data_quality = "INSUFFICIENT_VALUATION_HISTORY"
    assert should_send_opportunity_alert(rule, qfq_with_thin_valuation_history)[0] is True


def test_model_switch_silently_resets_baseline_and_preserves_subsequent_alerts():
    # Old V1 / migrated DB rule (last_monitor_model is None or 'v1') must not fire on first v2 run.
    for old_model in (None, "v1", "v3"):
        rule = _rule(
            min_score=60,
            last_monitor_score=55,
            last_monitor_level="WATCH",
            last_monitor_model=old_model,
        )
        first_v2 = _snapshot(78, "STRONG")
        first_v2.scoring_model = "v2"
        assert should_send_opportunity_alert(rule, first_v2) == (False, "model-baseline-reset")

    # Missing valuation cannot alert or establish a new baseline.
    no_val = _snapshot(78, "STRONG")
    no_val.data_quality = "VALUATION_UNAVAILABLE"
    assert should_send_opportunity_alert(
        _rule(min_score=60, last_monitor_score=55, last_monitor_level="WATCH", last_monitor_model="v2"),
        no_val,
    ) == (False, "valuation-unavailable")

    from src.opportunity import snapshot_is_valid_monitor_baseline
    assert snapshot_is_valid_monitor_baseline(no_val) is False
    bad_tech = _snapshot(78, "STRONG")
    bad_tech.technical_price_basis = "unavailable"
    assert snapshot_is_valid_monitor_baseline(bad_tech) is False
    for invalid_quality, expected_reason in (
        ("VALUATION_UNAVAILABLE", "valuation-unavailable"),
        ("STALE_VALUATION", "stale-valuation"),
        ("BOND_YIELD_UNAVAILABLE", "bond-yield-unavailable"),
        ("INSUFFICIENT_TECHNICAL_HISTORY", "insufficient-technical-history"),
    ):
        invalid_snap = _snapshot(78, "STRONG")
        invalid_snap.data_quality = invalid_quality
        assert snapshot_is_valid_monitor_baseline(invalid_snap) is False
        assert should_send_opportunity_alert(
            _rule(min_score=60, last_monitor_score=55, last_monitor_level="WATCH", last_monitor_model="v2"),
            invalid_snap,
        ) == (False, expected_reason)
    assert snapshot_is_valid_monitor_baseline(_snapshot(78, "STRONG")) is True

    # Once v2 baseline is recorded, subsequent crossing and level upgrade still fire.
    v2_rule = _rule(min_score=65, last_monitor_score=62, last_monitor_level="MODERATE", last_monitor_model="v2")
    assert should_send_opportunity_alert(v2_rule, _snapshot(66, "MODERATE")) == (True, "threshold-crossing")
    v2_rule_mod = _rule(min_score=65, last_monitor_score=66, last_monitor_level="MODERATE", last_monitor_model="v2")
    assert should_send_opportunity_alert(v2_rule_mod, _snapshot(78, "STRONG")) == (True, "level-upgrade")


def test_recovered_qfq_history_restores_all_technical_factors(monkeypatch):
    monkeypatch.setattr("src.opportunity._now", lambda: datetime(2026, 8, 24, 10, tzinfo=ZoneInfo("Asia/Shanghai")))
    history = pd.DataFrame(
        {"收盘": [100.0 + i * 0.01 for i in range(550)]},
        index=pd.date_range(end="2026-08-21", periods=550),
    )
    history.attrs.update(
        technical_history_days=550,
        price_basis="qfq",
        price_basis_asof="2026-08-24",
    )
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=None))
    history_fetch = AsyncMock(side_effect=AssertionError("supplied qfq history must stay deterministic"))
    monkeypatch.setattr("src.opportunity.get_history_data_cached", history_fetch)

    snapshot = asyncio.run(
        evaluate_opportunity(_rule(), SimpleNamespace(bot_data={}), spot_price=105.5, hist_df=history)
    )

    assert snapshot.technical_price_basis == "qfq_history_close"
    assert snapshot.ma200 is not None
    assert snapshot.high_52w is not None
    assert snapshot.rsi6 is not None
    history_fetch.assert_not_awaited()


def test_production_refresh_cannot_score_stale_qfq_history(monkeypatch):
    history = pd.DataFrame(
        {"收盘": [100.0 + i * 0.01 for i in range(550)]},
        index=pd.date_range("2025-01-01", periods=550),
    )
    history.attrs.update(
        technical_history_days=550,
        price_basis="qfq",
        price_basis_asof="2026-08-23",
    )
    monkeypatch.setattr(
        "src.opportunity._now",
        lambda: datetime(2026, 8, 24, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    monkeypatch.setattr(
        "src.opportunity.get_history_data_cached", AsyncMock(return_value=history)
    )
    monkeypatch.setattr(
        "src.opportunity.get_cached_valuation", AsyncMock(return_value=None)
    )

    snapshot = asyncio.run(
        evaluate_opportunity(_rule(), SimpleNamespace(bot_data={}), spot_price=105.5)
    )

    assert snapshot.technical_price_basis == "unavailable"
    assert snapshot.ma200 is None
    assert snapshot.high_52w is None
    assert snapshot.rsi6 is None


def test_future_valuation_date_is_stale_and_cannot_raise_level(monkeypatch):
    history = pd.DataFrame(
        {"收盘": [100.0] * 300},
        index=pd.date_range("2025-01-01", periods=300),
    )
    history.attrs.update(price_basis="qfq", price_basis_asof="2026-08-24")
    monkeypatch.setattr("src.data_fetcher.is_trading_day", lambda now: True)
    monkeypatch.setattr("src.opportunity._now", lambda: datetime(2026, 8, 24, 10, tzinfo=ZoneInfo("Asia/Shanghai")))
    monkeypatch.setattr(
        "src.opportunity.get_cached_valuation",
        AsyncMock(return_value={
            "valuation_date": "2026-08-25",
            "dividend_yield1": 8.0,
            "dividend_yield2": 8.0,
            "pe1": 8.0,
            "pe2": 8.0,
        }),
    )
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=None))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [])

    snapshot = asyncio.run(
        evaluate_opportunity(_rule(), SimpleNamespace(bot_data={}), spot_price=90, hist_df=history)
    )

    assert snapshot.level not in {"MODERATE", "STRONG", "RARE"}
    assert snapshot.data_quality == "STALE_VALUATION"
    assert "估值日期在未来，新鲜度无效" in snapshot.data_notes


def test_unavailable_calendar_uses_valuation_safety_gate(monkeypatch):
    history = pd.DataFrame(
        {"收盘": [100.0] * 300},
        index=pd.date_range("2025-01-01", periods=300),
    )
    history.attrs.update(price_basis="qfq", price_basis_asof="2026-08-24")
    valuation = {
        "valuation_date": "2026-08-23",
        "dividend_yield1": 8.0,
        "dividend_yield2": 8.0,
        "pe1": 8.0,
        "pe2": 8.0,
        "pb": 0.80,
    }
    bond = {"yield_date": "2026-08-23", "cn10y": 1.5, "source": "chinabond"}
    monkeypatch.setattr(
        "src.opportunity._now",
        lambda: datetime(2026, 8, 24, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: None)
    monkeypatch.setattr(
        "src.opportunity.get_cached_valuation", AsyncMock(return_value=valuation)
    )
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr(
        "src.opportunity.get_bond_history", lambda *args, **kwargs: [bond]
    )

    snapshot = asyncio.run(
        evaluate_opportunity(_rule(), SimpleNamespace(bot_data={}), spot_price=90, hist_df=history)
    )

    assert snapshot.level == "WATCH"
    assert snapshot.data_quality == "STALE_VALUATION"
    assert "交易日历新鲜度不可用，已启用估值安全门控" in snapshot.data_notes


def test_unconfirmed_qfq_basis_marks_qfq_fallback_degraded(monkeypatch):
    monkeypatch.setattr("src.opportunity._now", lambda: datetime(2026, 8, 24, 10, tzinfo=ZoneInfo("Asia/Shanghai")))
    history = pd.DataFrame(
        {"收盘": [100.0] * 300},
        index=pd.date_range(end="2026-08-21", periods=300),
    )
    history.attrs.update(price_basis="qfq", price_basis_asof="2026-08-21")
    monkeypatch.setattr(
        "src.opportunity.get_cached_valuation", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("src.opportunity._quality", lambda *args: "OK")

    snapshot = asyncio.run(
        evaluate_opportunity(_rule(), SimpleNamespace(bot_data={}), spot_price=90, hist_df=history)
    )

    assert snapshot.technical_price_basis == "qfq_history_close"
    assert snapshot.data_quality == "DEGRADED"
    assert any("基准尚未确认" in note for note in snapshot.data_notes)


def test_percentile_maturity_requires_observations_and_real_span():
    short_span = [(date(2024, 1, 1) + timedelta(days=round(i * 1.2 * 365 / 299)), 4.0) for i in range(300)]
    mature_span = [(date(2024, 1, 1) + timedelta(days=round(i * 2.2 * 365 / 299)), 4.0) for i in range(300)]

    assert _history_maturity(short_span) == pytest.approx((300, 1.2, False), abs=0.01)
    assert _history_maturity(mature_span) == pytest.approx((300, 2.2, True), abs=0.01)


def test_spread_maturity_uses_dates_of_matched_observations():
    valuation_rows = [
        {"valuation_date": (date(2024, 1, 1) + timedelta(days=round(i * 1.2 * 365 / 299))).isoformat(), "dividend_yield2": 4.0}
        for i in range(300)
    ]
    bond_rows = [
        {"yield_date": row["valuation_date"], "cn10y": 1.5}
        for row in valuation_rows
    ]

    spreads = _history_spreads(valuation_rows, BondCurve(bond_rows), "股息率2")

    assert len(spreads) == 300
    assert _history_maturity(spreads)[2] is False


def test_repeated_upgrade_cannot_bypass_daily_limit():
    now = datetime.fromisoformat('2026-08-13T14:00:00+08:00')
    rule = _rule(last_score=69, last_level='MODERATE',
                 last_alert_at='2026-08-13T13:59:00+08:00', last_alert_level='STRONG')
    assert should_send_opportunity_alert(rule, _snapshot(77, 'STRONG'), now,
        alerts_today=20, highest_alert_level_today='STRONG') == (False, 'already-alerted-level')
    assert should_send_opportunity_alert(rule, _snapshot(86, 'RARE'), now,
        alerts_today=20, highest_alert_level_today='STRONG')[0]


def test_earlier_daily_high_survives_lower_later_alert_and_restart():
    now = datetime.fromisoformat('2026-08-13T14:00:00+08:00')
    rule = _rule(last_score=69, last_level='MODERATE',
                 last_alert_at='2026-08-13T10:00:00+08:00', last_alert_level='MODERATE')
    assert not should_send_opportunity_alert(rule, _snapshot(77, 'STRONG'), now,
        alerts_today=2, highest_alert_level_today='STRONG')[0]


def test_previous_day_high_does_not_block_new_day_after_cooldown():
    now = datetime.fromisoformat('2026-08-14T10:00:00+08:00')
    rule = _rule(last_score=69, last_level='MODERATE',
                 last_alert_at='2026-08-13T14:00:00+08:00', last_alert_level='STRONG')
    assert should_send_opportunity_alert(rule, _snapshot(77, 'STRONG'), now)[0]


def test_evaluation_can_skip_failed_quote_without_retry(monkeypatch):
    from src import opportunity
    provider = AsyncMock(side_effect=AssertionError('must not retry known quote outage'))
    monkeypatch.setattr(opportunity, '_fetch_all_realtime_quotes', provider)
    monkeypatch.setattr(opportunity, 'get_history_data_cached', AsyncMock(return_value=None))
    monkeypatch.setattr(opportunity, 'get_cached_valuation', AsyncMock(return_value=None))
    snapshot = asyncio.run(evaluate_opportunity(_rule(), SimpleNamespace(bot_data={}), fetch_quote=False))
    provider.assert_not_awaited()
    assert snapshot.technical_price_basis == 'unavailable'


def test_history_spreads_use_latest_prior_bond_within_seven_days():
    valuation_rows = [
        {"valuation_date": "2026-08-10", "dividend_yield2": 5.0},
        {"valuation_date": "2026-08-20", "dividend_yield2": 5.0},
        {"valuation_date": "2026-09-10", "dividend_yield2": 5.0},
    ]
    # Unsorted on purpose; the future row must never be matched.
    bond_rows = [
        {"yield_date": "2026-08-21", "cn10y": 9.9},
        {"yield_date": "2026-08-07", "cn10y": 2.0},
        {"yield_date": "2026-08-18", "cn10y": 1.5},
        {"yield_date": "bad", "cn10y": 9.9},
        {"yield_date": "2026-08-10", "cn10y": 1.8},
    ]

    spreads = _history_spreads(valuation_rows, BondCurve(bond_rows), "股息率2")

    # 2026-09-10 has no bond within 7 days and is skipped.
    assert spreads == [
        (date(2026, 8, 10), pytest.approx(3.2)),
        (date(2026, 8, 20), pytest.approx(3.5)),
    ]


def test_bond_history_query_is_bounded_to_lookback_window(monkeypatch):
    from src import opportunity

    valuation = {
        "valuation_date": "2026-08-24", "dividend_yield1": 5.1, "dividend_yield2": 5.2,
        "pe1": 8.0, "pe2": 7.9,
    }
    bond_history = Mock(return_value=[])
    monkeypatch.setattr(opportunity, "_now", lambda: datetime.fromisoformat("2026-08-24T10:00:00+08:00"))
    monkeypatch.setattr(opportunity, "ensure_trade_days_loaded", AsyncMock())
    monkeypatch.setattr(opportunity, "get_history_data_cached", AsyncMock(return_value=None))
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr(opportunity, "get_valuation_history", lambda *args: [])
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=None))
    monkeypatch.setattr(opportunity, "get_bond_history", bond_history)
    monkeypatch.setattr(opportunity, "trading_sessions_elapsed", lambda *args: 0)

    asyncio.run(evaluate_opportunity(_rule(), SimpleNamespace(bot_data={}), fetch_quote=False))

    lookback_start = date(2026 - opportunity.VALUATION_PERCENTILE_LOOKBACK_YEARS, 8, 24)
    bond_history.assert_called_once_with(
        start_date=lookback_start - timedelta(days=7), end_date=date(2026, 8, 24)
    )


def test_level_icons_come_from_scoring_config():
    from src.metrics import level_icon

    assert [level_icon(level) for level in ("NEUTRAL", "WATCH", "MODERATE", "STRONG", "RARE", None)] == [
        "⚪", "🟡", "🟢", "🟢", "🔥", "⚪",
    ]


def test_alert_and_briefing_share_metric_lines():
    from src.opportunity import format_metric_lines

    snapshot = _snapshot(78, "STRONG")
    snapshot.dividend_yield_used = 5.42
    snapshot.dividend_bond_spread = 3.6
    snapshot.pb = None
    snapshot.ma200_deviation = -0.0712
    snapshot.rsi14 = 33.24

    lines = format_metric_lines(snapshot)

    assert lines == [
        "股息率：5.42%",
        "股息率—国债利差：3.60 个百分点",
        "PB 缺失，估值中该项计 0 分",
        "MA200 偏离度：-7.1%",
        "RSI14：33.2",
    ]
    assert "\n".join(lines) in format_opportunity_alert(snapshot)


def test_evaluate_opportunity_uses_pricing_proxy_and_displays_pb_and_source(monkeypatch, mock_calendar_preload):
    dates = pd.date_range("2025-08-01", periods=300, freq="D")
    history = pd.DataFrame({"收盘": [1.50] * 300}, index=dates)
    history.attrs["price_basis"] = "qfq"
    history.attrs["price_basis_asof"] = "2026-08-24"
    rule = _rule(
        asset_code="008163",
        asset_name="南方标普红利低波50ETF联接A",
        pricing_asset_code="515450",
        benchmark_code="SPCLLHCP",
        benchmark_name="标普中国A股大盘红利低波50",
    )
    valuation = {
        "valuation_date": "2026-08-24",
        "benchmark_name": "标普中国A股大盘红利低波50",
        "pe1": 10.8,
        "pe2": 10.8,
        "pb": 0.90,
        "dividend_yield1": 4.7,
        "dividend_yield2": 4.7,
        "source": "etf_holdings",
    }
    bond = {"yield_date": "2026-08-24", "cn10y": 1.8, "source": "chinabond"}
    context = SimpleNamespace(bot_data={})
    hist_fetch = AsyncMock(return_value=history)
    quote_fetch = AsyncMock(return_value=({}, True))

    monkeypatch.setattr("src.opportunity._now", lambda: datetime.fromisoformat("2026-08-24T14:50:00+08:00"))
    monkeypatch.setattr("src.opportunity.runtime_history_is_usable", lambda df, *a: df is not None)
    monkeypatch.setattr("src.opportunity.get_history_data_cached", hist_fetch)
    monkeypatch.setattr("src.opportunity._fetch_all_realtime_quotes", quote_fetch)
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [bond])
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: 0)

    snapshot = asyncio.run(evaluate_opportunity(rule, context))

    hist_fetch.assert_awaited_once()
    assert hist_fetch.await_args.args[1] == "515450"
    quote_fetch.assert_awaited_once_with(context, ["515450"])
    assert snapshot.pricing_asset_code == "515450"
    assert snapshot.pb == 0.90
    assert snapshot.valuation_source == "etf_holdings"

    detail = format_opportunity_detail(snapshot)
    assert "行情代理：<code>515450</code>" in detail
    assert "PB：0.90" in detail
    assert "指数估值：2026-08-24（ETF持仓加权）" in detail
    assert "行情代理：<code>515450</code>" in format_opportunity_alert(snapshot)


def test_v2_evaluation_crowding_gate_and_attribution(monkeypatch, mock_calendar_preload):
    from src.config import RSI_LABEL
    from src.opportunity import compute_score_attribution, format_metric_lines

    dates = pd.bdate_range("2025-07-01", periods=300)
    # Price drops on last days so MA200/RSI14 are favorable, while completed turnover spikes
    # (overheated crowding); today's unclosed 14:50 bar (20.0) must not dilute crowding_ratio.
    closes = [1.50] * 280 + [1.25] * 20
    amounts = [100.0] * 279 + [200.0] * 20 + [20.0]
    history = pd.DataFrame({"收盘": closes, "成交额": amounts}, index=dates)
    history.attrs["price_basis"] = "qfq"
    history.attrs["price_basis_asof"] = dates[-1].date().isoformat()
    market_df = pd.DataFrame({"收盘": [4000.0] * 200 + [4400.0] * 100}, index=dates)

    rule = _rule(id=0, asset_code="008163", pricing_asset_code="515450", benchmark_code="SPCLLHCP")
    valuation = {
        "valuation_date": dates[-1].date().isoformat(),
        "benchmark_name": "标普红利低波50",
        "pe1": 9.0,
        "pe2": 9.0,
        "pb": 0.80,
        "dividend_yield1": 5.2,
        "dividend_yield2": 5.2,
        "source": "etf_holdings",
    }
    bond = {"yield_date": dates[-1].date().isoformat(), "cn10y": 1.6, "source": "chinabond"}
    context = SimpleNamespace(bot_data={})

    monkeypatch.setattr("src.opportunity._now", lambda: datetime.combine(dates[-1].date(), datetime.min.time()).replace(hour=14, minute=50, tzinfo=ZoneInfo("Asia/Shanghai")))
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [bond])
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: 0)

    prev = _snapshot(78, "MODERATE")
    prev.scoring_model = "v2"
    prev.valuation_score = 40
    prev.long_term_score = 18
    prev.tactical_score = 10
    prev.crowding_score = 10

    snap = asyncio.run(
        evaluate_opportunity(
            rule,
            context,
            spot_price=1.25,
            hist_df=history,
            market_df=market_df,
            previous_snapshot=prev,
        )
    )

    assert snap.scoring_model == "v2"
    assert snap.crowding_level == "OVERHEATED"
    assert snap.valuation_score == 45.0
    assert snap.long_term_score == 25.0
    assert snap.tactical_score == 20.0
    assert snap.crowding_score == 0.0
    assert snap.total_score == 90.0
    # Overheated crowding must cap STRONG/RARE down to MODERATE
    assert snap.level == "MODERATE"
    assert any("交易拥挤过热" in note for note in snap.data_notes)
    assert snap.score_delta is not None and snap.score_delta_reason is not None
    assert "拥挤-10" in snap.score_delta_reason

    detail = format_opportunity_detail(snap)
    assert "评分模型" not in detail
    assert "MA200：25 / 25" in detail
    assert "RSI14：20 / 20" in detail
    assert "交易拥挤度：0 / 10" in detail
    assert "MA60 偏离" not in detail
    assert f"{RSI_LABEL}：" not in detail
    assert "交易拥挤度（20/120量比）：2.00x" in detail
    assert "股息率/国债比值：3.25x" in detail
    assert "较上次：" in detail

    metric_lines = format_metric_lines(snap)
    assert any(line == "PB：0.80" for line in metric_lines)
    assert any(line.startswith("RSI14：") for line in metric_lines)
    assert not any("52 周回撤" in line for line in metric_lines)

    alert = format_opportunity_alert(snap)
    assert "长期：25/25" in alert
    assert "战术：20/20" in alert
    assert "拥挤风控：0/10" in alert

    # Cross-model attribution returns None
    v1_prev = _snapshot(50, "WATCH")
    v1_prev.scoring_model = "v1"
    assert compute_score_attribution(v1_prev, snap) == (None, None)


def test_intraday_crowding_excludes_unclosed_today_bar_and_includes_after_close(monkeypatch, mock_calendar_preload):
    dates = pd.bdate_range("2025-07-01", periods=300)
    today_date = dates[-1].date()
    closes = [1.50] * 280 + [1.25] * 20
    # Prior 279 days baseline 100.0, prior 20 completed days 200.0 (2.00x OVERHEATED).
    hist_without_today = pd.DataFrame(
        {"收盘": closes[:-1], "成交额": [100.0] * 279 + [200.0] * 20},
        index=dates[:-1],
    )
    hist_without_today.attrs.update(price_basis="qfq", price_basis_asof=today_date.isoformat())

    hist_with_tiny_today = pd.DataFrame(
        {"收盘": closes, "成交额": [100.0] * 279 + [200.0] * 20 + [5.0]},
        index=dates,
    )
    hist_with_tiny_today.attrs.update(price_basis="qfq", price_basis_asof=today_date.isoformat())

    hist_with_huge_today = pd.DataFrame(
        {"收盘": closes, "成交额": [100.0] * 279 + [200.0] * 20 + [999.0]},
        index=dates,
    )
    hist_with_huge_today.attrs.update(price_basis="qfq", price_basis_asof=today_date.isoformat())

    rule = _rule(id=0, asset_code="515180", benchmark_code="000922")
    valuation = {
        "valuation_date": today_date.isoformat(),
        "pe1": 9.0,
        "pe2": 9.0,
        "pb": 0.80,
        "dividend_yield1": 5.2,
        "dividend_yield2": 5.2,
    }
    bond = {"yield_date": today_date.isoformat(), "cn10y": 1.6, "source": "chinabond"}
    context = SimpleNamespace(bot_data={})

    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [bond])
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: 0)

    # During trading hours (10:30 and 14:50): today's unclosed bar must be excluded completely.
    for hour, minute in ((10, 30), (14, 50)):
        monkeypatch.setattr(
            "src.opportunity._now",
            lambda h=hour, m=minute: datetime.combine(today_date, datetime.min.time()).replace(
                hour=h, minute=m, tzinfo=ZoneInfo("Asia/Shanghai")
            ),
        )
        snap_base = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.25, hist_df=hist_without_today))
        snap_tiny = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.25, hist_df=hist_with_tiny_today))
        snap_huge = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.25, hist_df=hist_with_huge_today))

        for snap in (snap_base, snap_tiny, snap_huge):
            assert snap.crowding_ratio == pytest.approx(2.0)
            assert snap.crowding_level == "OVERHEATED"
            assert snap.crowding_score == 0.0
            assert snap.level == "MODERATE"

    # After close (15:05): freshly fetched history includes today's completed bar.
    monkeypatch.setattr(
        "src.opportunity._now",
        lambda: datetime.combine(today_date, datetime.min.time()).replace(
            hour=15, minute=5, tzinfo=ZoneInfo("Asia/Shanghai")
        ),
    )
    hist_after_close = hist_with_tiny_today.copy()
    hist_after_close.attrs["fetched_at"] = datetime.combine(today_date, datetime.min.time()).replace(
        hour=15, minute=2, tzinfo=ZoneInfo("Asia/Shanghai")
    ).isoformat()
    snap_closed = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.25, hist_df=hist_after_close))
    assert snap_closed.crowding_ratio < 2.0

    # After close (15:05): history cached earlier intraday (fetched_at 10:00) still excludes today's partial bar.
    hist_cached_intraday = hist_with_tiny_today.copy()
    hist_cached_intraday.attrs["fetched_at"] = datetime.combine(today_date, datetime.min.time()).replace(
        hour=10, minute=0, tzinfo=ZoneInfo("Asia/Shanghai")
    ).isoformat()
    snap_stale_intraday = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.25, hist_df=hist_cached_intraday))
    assert snap_stale_intraday.crowding_ratio == pytest.approx(2.0)
    assert snap_stale_intraday.crowding_level == "OVERHEATED"


def test_briefing_overview_sorting_and_high_risk_warning_formatting():
    from src.config import HIGH_RISK_WARNING_LABELS
    from src.opportunity import (
        format_briefing_overview,
        snapshot_dca_action,
        snapshot_risk_warning,
        sort_briefing_rules,
    )

    rules = [
        {"id": 1, "asset_code": "515100"},
        {"id": 2, "asset_code": "008163"},
        {"id": 3, "asset_code": "515180"},
        {"id": 4, "asset_code": "510880"},
    ]
    s1 = _snapshot(16, "NEUTRAL")
    s1.rule_id = 1
    s1.asset_code = "515100"
    s1.asset_name = "红利低波100"
    s1.valuation_score = 8
    s1.dividend_yield_percentile = 0.10
    s1.ma200_deviation = 0.13
    s1.crowding_ratio = 1.70
    s1.crowding_level = "OVERHEATED"
    s1.scoring_model = "v2"
    s1.scoring_mode = "PERCENTILE"
    s1.data_quality = "OK"
    s1.technical_price_basis = "qfq_realtime"

    s2 = _snapshot(68, "MODERATE")
    s2.rule_id = 2
    s2.asset_code = "008163"
    s2.asset_name = "南方标普红利低波50ETF联接A"
    s2.scoring_model = "v2"
    s2.scoring_mode = "PERCENTILE"
    s2.data_quality = "OK"
    s2.technical_price_basis = "qfq_realtime"

    s3 = _snapshot(80, "WATCH")
    s3.rule_id = 3
    s3.asset_code = "515180"
    s3.asset_name = "中证红利ETF"
    s3.scoring_mode = "PERCENTILE"
    s3.technical_price_basis = "unavailable"  # degraded should sort after valid rules

    snapshots = {1: s1, 2: s2, 3: s3}  # rule 4 failed (None)
    ordered = sort_briefing_rules(rules, snapshots)
    assert [r["id"] for r in ordered] == [2, 1, 3, 4]

    assert snapshot_risk_warning(s1) == "OVERHEATED_HIGH"
    assert snapshot_dca_action(s1) == "暂停定投/评估止盈"
    assert snapshot_dca_action(s2) == "1.5x"
    assert snapshot_dca_action(s3) == "数据降级/暂不建议"

    overview = format_briefing_overview(ordered, snapshots)
    assert "🏆 <b>今日优先级速览</b>" in overview
    assert overview.index("008163") < overview.index("515100") < overview.index("515180") < overview.index("510880")
    assert "68分</b>（中等机会 · 参考 1.5x）" in overview
    assert "🔥高位过热" in overview
    assert "暂停定投/评估止盈" in overview
    assert "510880</code> 查询失败" in overview

    detail = format_opportunity_detail(s1)
    assert "参考定投：暂停定投/评估止盈" in detail
    assert HIGH_RISK_WARNING_LABELS["OVERHEATED_HIGH"] in detail
    assert HIGH_RISK_WARNING_LABELS["OVERHEATED_HIGH"] in format_opportunity_alert(s1)


def test_stale_valuation_and_missing_bond_suppress_risk_warning_and_dca_advice(monkeypatch, mock_calendar_preload):
    from src.opportunity import snapshot_dca_action, snapshot_risk_warning, sort_briefing_rules

    dates = pd.bdate_range("2025-07-01", periods=300)
    today_date = dates[-1].date()
    # Stretched above MA200 (+20%) with overheated crowding (2.0x) and expensive valuation.
    closes = [1.00] * 280 + [1.25] * 20
    amounts = [100.0] * 279 + [200.0] * 20 + [20.0]
    history = pd.DataFrame({"收盘": closes, "成交额": amounts}, index=dates)
    history.attrs.update(price_basis="qfq", price_basis_asof=today_date.isoformat())

    rule = _rule(id=1, asset_code="515180", benchmark_code="000922")
    valuation = {
        "valuation_date": (today_date - timedelta(days=10)).isoformat(),
        "pe1": 15.0,
        "pe2": 15.0,
        "pb": 1.80,
        "dividend_yield1": 2.5,
        "dividend_yield2": 2.5,
    }
    bond = {"yield_date": today_date.isoformat(), "cn10y": 2.0, "source": "chinabond"}
    context = SimpleNamespace(bot_data={})

    monkeypatch.setattr(
        "src.opportunity._now",
        lambda: datetime.combine(today_date, datetime.min.time()).replace(
            hour=14, minute=50, tzinfo=ZoneInfo("Asia/Shanghai")
        ),
    )
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [bond])

    # 1. Stale valuation (> max trading days) must suppress risk warning and return degraded DCA action.
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: 5)
    snap_stale = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.25, hist_df=history))
    assert snap_stale.data_quality == "STALE_VALUATION"
    assert snapshot_risk_warning(snap_stale) is None
    assert snapshot_dca_action(snap_stale) == "数据降级/暂不建议"

    # 2. Fresh valuation but missing CN10Y bond data -> BOND_YIELD_UNAVAILABLE -> also gated.
    valuation_fresh = dict(valuation, valuation_date=today_date.isoformat())
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=valuation_fresh))
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=None))
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [])
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: 0)
    snap_no_bond = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.25, hist_df=history))
    assert snap_no_bond.data_quality == "BOND_YIELD_UNAVAILABLE"
    assert snapshot_risk_warning(snap_no_bond) is None
    assert snapshot_dca_action(snap_no_bond) == "数据降级/暂不建议"

    # Degraded quality snapshots sort after healthy rules in briefing overview.
    healthy = _snapshot(40, "WATCH")
    healthy.rule_id = 2
    healthy.scoring_mode = "PERCENTILE"
    healthy.data_quality = "OK"
    healthy.technical_price_basis = "qfq_realtime"
    snap_stale.total_score = 90
    ordered = sort_briefing_rules([{"id": 1}, {"id": 2}], {1: snap_stale, 2: healthy})
    assert [r["id"] for r in ordered] == [2, 1]


def test_missing_pb_does_not_trigger_overvalued_high_or_pause_dca(monkeypatch, mock_calendar_preload):
    from src.opportunity import snapshot_dca_action, snapshot_risk_warning

    dates = pd.bdate_range("2025-07-01", periods=300)
    today_date = dates[-1].date()
    # Stretched above MA200 (+15%, ma200_score=0), normal crowding (~1.0x, crowding_score=5),
    # RSI14 around neutral/overbought (rsi14_score=0).
    closes = [1.00] * 280 + [1.15] * 20
    amounts = [100.0] * 300
    history = pd.DataFrame({"收盘": closes, "成交额": amounts}, index=dates)
    history.attrs.update(price_basis="qfq", price_basis_asof=today_date.isoformat())

    rule = _rule(id=1, asset_code="515180", benchmark_code="000922")
    # DY=3.6% -> dy_score=8, spread=3.6-2.5=1.1 -> spread_score=0, PB=0.80 -> pb_score=10 => valuation_score=18.
    val_with_pb = {
        "valuation_date": today_date.isoformat(),
        "pe1": 12.0,
        "pe2": 12.0,
        "pb": 0.80,
        "dividend_yield1": 3.6,
        "dividend_yield2": 3.6,
    }
    val_without_pb = dict(val_with_pb, pb=None)
    bond = {"yield_date": today_date.isoformat(), "cn10y": 2.5, "source": "chinabond"}
    context = SimpleNamespace(bot_data={})

    monkeypatch.setattr(
        "src.opportunity._now",
        lambda: datetime.combine(today_date, datetime.min.time()).replace(
            hour=14, minute=50, tzinfo=ZoneInfo("Asia/Shanghai")
        ),
    )
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [bond])
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: 0)

    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=val_with_pb))
    snap_with_pb = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.15, hist_df=history))
    assert snap_with_pb.valuation_score == 18.0
    assert snapshot_risk_warning(snap_with_pb) is None
    assert snapshot_dca_action(snap_with_pb) == "0.5x/观望"

    # Removing only PB drops valuation_score to 8 (<= 10), which must NOT flip to pause-DCA.
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=val_without_pb))
    snap_without_pb = asyncio.run(evaluate_opportunity(rule, context, spot_price=1.15, hist_df=history))
    assert snap_without_pb.valuation_score == 8.0
    assert snapshot_risk_warning(snap_without_pb) is None
    assert snapshot_dca_action(snap_without_pb) == "0.5x/观望"
    assert any("PB 缺失" in note for note in snap_without_pb.data_notes)


def test_missing_pb_still_allows_low_dy_percentile_plus_overheat_warning(monkeypatch, mock_calendar_preload):
    from src.opportunity import snapshot_dca_action, snapshot_risk_warning

    dates = pd.bdate_range("2025-07-01", periods=300)
    today_date = dates[-1].date()
    # Mild MA200 deviation (~+3%, below +10% stretch threshold), overheated crowding (1.80x).
    closes = [1.00] * 299 + [1.03]
    amounts = [100.0] * 279 + [180.0] * 20 + [15.0]
    history = pd.DataFrame({"收盘": closes, "成交额": amounts}, index=dates)
    history.attrs.update(price_basis="qfq", price_basis_asof=today_date.isoformat())

    # Mature 2.2-year valuation history where current DY=2.0% is at the lowest percentile (< 1%).
    hist_start = today_date - timedelta(days=800)
    val_history = [
        {
            "valuation_date": (hist_start + timedelta(days=round(i * 800 / 299))).isoformat(),
            "dividend_yield1": 4.0 + i * 0.01,
            "dividend_yield2": 4.0 + i * 0.01,
            "pe2": 10.0,
            "pb": None,
        }
        for i in range(299)
    ]
    current_val = {
        "valuation_date": today_date.isoformat(),
        "dividend_yield1": 2.0,
        "dividend_yield2": 2.0,
        "pe1": 14.0,
        "pe2": 14.0,
        "pb": None,
    }
    val_history.append(current_val)
    bond_history = [
        {"yield_date": row["valuation_date"], "cn10y": 1.8, "source": "chinabond"}
        for row in val_history
    ]

    from src.data_fetcher import RealtimeQuote

    rule = _rule(id=1, asset_code="515180", benchmark_code="000922")
    now_ts = datetime.combine(today_date, datetime.min.time()).replace(
        hour=14, minute=50, tzinfo=ZoneInfo("Asia/Shanghai")
    )
    monkeypatch.setattr("src.opportunity._now", lambda: now_ts)
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=current_val))
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond_history[-1]))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: val_history)
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: bond_history)
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: 0)

    snap = asyncio.run(
        evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={}),
            quote=RealtimeQuote(1.03, now_ts),
            hist_df=history,
        )
    )
    assert snap.data_quality == "OK"
    assert snap.pb is None
    assert snap.dividend_yield_percentile is not None and snap.dividend_yield_percentile < 0.01
    assert snap.crowding_ratio == pytest.approx(1.80)
    assert snap.ma200_deviation is not None and snap.ma200_deviation < 0.10
    assert snapshot_risk_warning(snap) == "OVERHEATED_HIGH"
    assert snapshot_dca_action(snap) == "暂停定投/评估止盈"


def test_history_request_spanning_close_uses_request_start_timestamp(monkeypatch, mock_calendar_preload):
    from src import data_fetcher

    dates = pd.bdate_range("2025-07-01", periods=300)
    today_date = dates[-1].date()
    # 279 baseline days at 100, 19 days at 163 (crowding ~1.63x > 1.60x) + 1 day at 163,
    # and today's unclosed bar has small turnover (10.0) that would drop ratio below 1.60x if included.
    closes = [1.50] * 280 + [1.25] * 20
    amounts = [100.0] * 279 + [163.0] * 20 + [10.0]
    raw_df = pd.DataFrame({"日期": dates, "收盘": closes, "成交额": amounts})

    start_ts = datetime.combine(today_date, datetime.min.time()).replace(
        hour=14, minute=59, second=59, tzinfo=ZoneInfo("Asia/Shanghai")
    )
    end_ts = datetime.combine(today_date, datetime.min.time()).replace(
        hour=15, minute=0, second=1, tzinfo=ZoneInfo("Asia/Shanghai")
    )
    clock = iter([start_ts, end_ts])

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(clock, end_ts)

    with monkeypatch.context() as m:
        m.setattr(data_fetcher, "datetime", FakeDateTime)
        m.setattr(data_fetcher, "_call_akshare", AsyncMock(return_value=raw_df))
        fetched_df = asyncio.run(data_fetcher.get_history_data("515180", 300))

    assert fetched_df is not None
    assert fetched_df.attrs["fetched_at"] == start_ts.isoformat()

    # Evaluating at 15:00:01 with that fetched_df must still exclude today's partial bar.
    rule = _rule(id=1, asset_code="515180", benchmark_code="000922")
    valuation = {
        "valuation_date": today_date.isoformat(),
        "pe1": 9.0,
        "pe2": 9.0,
        "pb": 0.80,
        "dividend_yield1": 5.2,
        "dividend_yield2": 5.2,
    }
    bond = {"yield_date": today_date.isoformat(), "cn10y": 1.6, "source": "chinabond"}
    monkeypatch.setattr("src.opportunity._now", lambda: end_ts)
    monkeypatch.setattr("src.opportunity.get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr("src.opportunity.get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr("src.opportunity.get_valuation_history", lambda *args: [])
    monkeypatch.setattr("src.opportunity.get_bond_history", lambda *args, **kwargs: [bond])
    monkeypatch.setattr("src.opportunity.trading_sessions_elapsed", lambda *args: 0)

    snap = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), spot_price=1.25, hist_df=fetched_df)
    )
    assert snap.crowding_ratio == pytest.approx(1.63)
    assert snap.crowding_level == "OVERHEATED"
    assert snap.level == "MODERATE"


def test_phase1_drawdown_diagnostics_and_shadow_do_not_alter_v2(monkeypatch, mock_calendar_preload):
    from src import opportunity
    from src.data_fetcher import RealtimeQuote
    from src.market import CHINA_CALENDAR

    xshg_days = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2020-01-01", end_date="2026-12-04")]
    dates = xshg_days[-1020:]
    # Price peaks at 1.20 then settles at 1.00 (drawdown > 0, MA200 deviation < 0)
    closes = [1.00] * 700 + [1.20] * 120 + [1.00] * 200
    hist_df = pd.DataFrame(
        {"收盘": closes, "成交额": [100.0] * 1020},
        index=pd.DatetimeIndex(dates),
    )
    hist_df.attrs.update(
        price_basis="qfq",
        price_basis_asof="2026-12-04",
        technical_history_days=1800,
    )
    now_ts = datetime(2026, 12, 4, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
    val_date = dates[-1].isoformat()
    valuation = {
        "valuation_date": val_date,
        "benchmark_name": "中证红利",
        "pe1": 8.0,
        "pe2": 8.0,
        "pb": 0.85,
        "dividend_yield1": 5.2,
        "dividend_yield2": 5.2,
    }
    bond = {"yield_date": val_date, "cn10y": 1.8, "source": "chinabond"}
    rule = _rule(id=1, asset_code="515180", benchmark_code="000922")

    monkeypatch.setattr(opportunity, "_now", lambda: now_ts)
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr(opportunity, "get_valuation_history", lambda *args: [])
    monkeypatch.setattr(opportunity, "get_bond_history", lambda *args, **kwargs: [bond])
    monkeypatch.setattr(opportunity, "trading_sessions_elapsed", lambda *args: 0)

    # 1. Flags off: V2 baseline, drawdown columns remain None, detail has no research section.
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_DIAGNOSTICS", False)
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_SHADOW", False)
    snap_off = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=RealtimeQuote(0.95, now_ts), hist_df=hist_df)
    )
    assert snap_off.drawdown_status is None
    assert snap_off.shadow_total_score is None
    assert "回撤与风险（研究指标）" not in format_opportunity_detail(snap_off)

    # 2. Flags on: V2 outputs strictly identical; drawdown diagnostics & shadow populated.
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_DIAGNOSTICS", True)
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_SHADOW", True)
    snap_on = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=RealtimeQuote(0.95, now_ts), hist_df=hist_df)
    )
    assert snap_on.total_score == snap_off.total_score
    assert snap_on.level == snap_off.level
    assert snap_on.scoring_model == "v2"
    assert snap_on.data_quality == snap_off.data_quality
    assert snap_on.drawdown_status == "MATURE_FULL"
    assert snap_on.drawdown_ref_count == 756
    assert snap_on.drawdown_52w == pytest.approx(snap_off.drawdown_52w)
    assert snap_on.max_drawdown_3y == pytest.approx(1.0 - 1.00 / 1.20)
    assert snap_on.drawdown_mdd_asof_date == dates[-2].isoformat()
    assert snap_on.shadow_model_id == "v2_dd_15_10_v1"
    assert snap_on.shadow_total_score is not None
    assert snap_on.shadow_level is not None

    detail = format_opportunity_detail(snap_on)
    assert "回撤与风险（研究指标）" in detail
    assert "近3年历史最大回撤" in detail
    assert "仅验证，不作为操作信号" in detail


def test_optional_active_candidate_gating_transition_attribution_and_rollback(monkeypatch, mock_calendar_preload):
    from src import opportunity
    from src.data_fetcher import RealtimeQuote
    from src.market import CHINA_CALENDAR

    xshg_days = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2020-01-01", end_date="2026-12-04")]
    dates = xshg_days[-1020:]
    closes = [1.00] * 700 + [1.20] * 120 + [1.00] * 200
    hist_long = pd.DataFrame({"收盘": closes, "成交额": [100.0] * 1020}, index=pd.DatetimeIndex(dates))
    hist_long.attrs.update(price_basis="qfq", price_basis_asof="2026-12-04", technical_history_days=1800)
    hist_short = hist_long.iloc[-300:].copy()
    hist_short.attrs.update(price_basis="qfq", price_basis_asof="2026-12-04", technical_history_days=550)

    now_ts = datetime(2026, 12, 4, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
    val_date = dates[-1].isoformat()
    valuation = {
        "valuation_date": val_date,
        "benchmark_name": "中证红利",
        "pe1": 8.0,
        "pe2": 8.0,
        "pb": 0.85,
        "dividend_yield1": 5.2,
        "dividend_yield2": 5.2,
    }
    bond = {"yield_date": val_date, "cn10y": 1.8, "source": "chinabond"}
    rule = _rule(id=1, asset_code="515180", benchmark_code="000922", min_score=60, last_score=50, last_level="WATCH", last_monitor_score=50, last_monitor_level="WATCH", last_monitor_model="v2")

    monkeypatch.setattr(opportunity, "_now", lambda: now_ts)
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=valuation))
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=bond))
    monkeypatch.setattr(opportunity, "get_valuation_history", lambda *args: [])
    monkeypatch.setattr(opportunity, "get_bond_history", lambda *args, **kwargs: [bond])
    monkeypatch.setattr(opportunity, "trading_sessions_elapsed", lambda *args: 0)
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_DIAGNOSTICS", True)
    monkeypatch.setattr(opportunity, "OPPORTUNITY_ACTIVE_MODEL", "v2_dd_15_10_v1")

    # 1. Unavailable drawdown history marks candidate unavailable & blocks alert/DCA/baseline
    snap_unavail = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=RealtimeQuote(0.95, now_ts), hist_df=hist_short)
    )
    assert snap_unavail.scoring_model == "v2_dd_15_10_v1"
    assert snap_unavail.active_model_available is False
    assert opportunity.monitor_snapshot_validity(snap_unavail) == (False, "candidate-drawdown-unavailable")
    assert opportunity.snapshot_dca_action(snap_unavail) == "数据降级/暂不建议"
    assert should_send_opportunity_alert(rule, snap_unavail, now=now_ts) == (False, "candidate-drawdown-unavailable")
    assert "候选模型降级" in format_opportunity_detail(snap_unavail)

    # 2. Mature drawdown history activates candidate score cleanly and resets baseline silently on switch
    snap_active = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=RealtimeQuote(0.95, now_ts), hist_df=hist_long)
    )
    assert snap_active.scoring_model == "v2_dd_15_10_v1"
    assert snap_active.active_model_available is True
    assert snap_active.ma200_score is not None
    assert snap_active.drawdown_score is not None
    assert "回撤分位：" in format_opportunity_detail(snap_active)
    assert should_send_opportunity_alert(rule, snap_active, now=now_ts) == (False, "model-baseline-reset")

    # 3. Same-version attribution includes MA200 & 回撤; cross-model returns None
    prev_same = OpportunitySnapshot(
        rule_id=1, asset_code="515180", asset_name="ETF", benchmark_code="000922", benchmark_name="BM",
        snapshot_at=now_ts.isoformat(), scoring_model="v2_dd_15_10_v1", drawdown_feature_version="dd_v1",
        valuation_score=snap_active.valuation_score, ma200_score=snap_active.ma200_score,
        drawdown_score=max(0.0, (snap_active.drawdown_score or 0.0) - 4.0),
        long_term_score=max(0.0, snap_active.long_term_score - 4.0),
        tactical_score=snap_active.tactical_score, crowding_score=snap_active.crowding_score,
        total_score=snap_active.total_score - 4.0,
    )
    delta, reason = opportunity.compute_score_attribution(prev_same, snap_active)
    assert delta == pytest.approx(4.0)
    assert "回撤+4" in (reason or "")

    prev_v2 = _snapshot(50, "WATCH")
    prev_v2.scoring_model = "v2"
    assert opportunity.compute_score_attribution(prev_v2, snap_active) == (None, None)

    # 4. Rollback to v2 triggers silent model-baseline-reset
    monkeypatch.setattr(opportunity, "OPPORTUNITY_ACTIVE_MODEL", "v2")
    snap_rollback = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=RealtimeQuote(0.95, now_ts), hist_df=hist_long)
    )
    switched_rule = _rule(last_monitor_score=65, last_monitor_level="MODERATE", last_monitor_model="v2_dd_15_10_v1", last_monitor_feature_version="dd_v1")
    assert snap_rollback.scoring_model == "v2"
    assert should_send_opportunity_alert(switched_rule, snap_rollback, now=now_ts) == (False, "model-baseline-reset")


def test_benchmark_methodology_revision_note_appears_only_on_or_after_effective_date(
    monkeypatch, mock_calendar_preload
):
    from src import opportunity
    from src.data_fetcher import RealtimeQuote
    from src.market import CHINA_CALENDAR

    xshg_days = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2025-01-01", end_date="2026-12-15")]
    dates_pre = [d for d in xshg_days if d <= date(2026, 12, 11)][-300:]
    dates_post = [d for d in xshg_days if d <= date(2026, 12, 14)][-300:]

    def make_hist(dates_list):
        df = pd.DataFrame({"收盘": [1.0] * len(dates_list), "成交额": [100.0] * len(dates_list)}, index=pd.DatetimeIndex(dates_list))
        df.attrs.update(price_basis="qfq", price_basis_asof=dates_list[-1].isoformat(), technical_history_days=550)
        return df

    rule = _rule(id=1, asset_code="512890", benchmark_code="H30269", benchmark_name="红利低波")
    monkeypatch.setattr(opportunity, "get_valuation_history", lambda *args: [])
    monkeypatch.setattr(opportunity, "trading_sessions_elapsed", lambda *args: 0)

    # Pre-effective date: 2026-12-11 -> no revision note
    now_pre = datetime(2026, 12, 11, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
    val_pre = {"valuation_date": "2026-12-11", "benchmark_name": "红利低波", "pe1": 8.0, "pe2": 8.0, "pb": 0.9, "dividend_yield1": 5.0, "dividend_yield2": 5.0}
    bond_pre = {"yield_date": "2026-12-11", "cn10y": 1.8, "source": "chinabond"}
    monkeypatch.setattr(opportunity, "_now", lambda: now_pre)
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=val_pre))
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=bond_pre))
    monkeypatch.setattr(opportunity, "get_bond_history", lambda *args, **kwargs: [bond_pre])
    snap_pre = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=RealtimeQuote(1.0, now_pre), hist_df=make_hist(dates_pre))
    )
    assert all("2026-12-14" not in note for note in snap_pre.data_notes)

    # Effective date: 2026-12-14 -> advisory note included without changing V2 score/level/quality
    now_post = datetime(2026, 12, 14, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
    val_post = {**val_pre, "valuation_date": "2026-12-14"}
    bond_post = {**bond_pre, "yield_date": "2026-12-14"}
    monkeypatch.setattr(opportunity, "_now", lambda: now_post)
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=val_post))
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=bond_post))
    monkeypatch.setattr(opportunity, "get_bond_history", lambda *args, **kwargs: [bond_post])
    snap_post = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=RealtimeQuote(1.0, now_post), hist_df=make_hist(dates_post))
    )
    assert snap_post.total_score == snap_pre.total_score
    assert snap_post.level == snap_pre.level
    assert snap_post.data_quality == snap_pre.data_quality
    assert any("2026-12-14 实施编制方案修订" in note for note in snap_post.data_notes)
    assert "2026-12-14 实施编制方案修订" in format_opportunity_detail(snap_post)


def test_detail_shows_52w_position_reference_prices_and_valuation_ranges():
    snap = _snapshot(68, "MODERATE")
    snap.price = 1.579
    snap.spot_price = 1.579
    snap.ma200 = 1.546
    snap.ma200_deviation = 0.0214
    snap.low_52w = 1.363
    snap.high_52w = 1.662
    snap.position_52w = 0.722
    snap.dividend_yield_used = 4.78
    snap.dividend_bond_spread = 3.27
    snap.spread_percentile = 0.54
    snap.dy_history_mean = 4.92
    snap.dy_history_min = 3.80
    snap.dy_history_max = 6.10
    snap.spread_history_mean = 2.95
    snap.spread_history_min = 1.50
    snap.spread_history_max = 4.80
    snap.rsi14 = 42.1
    snap.crowding_level = "NORMAL"

    detail = format_opportunity_detail(snap)
    assert "结论：" in detail
    assert "利差 +3.27（分位 54%）" in detail
    assert "股息率区间（近5年）：均值 4.92%（3.80% ~ 6.10%）" in detail
    assert "利差区间（近5年）：均值 2.95（1.50 ~ 4.80）" in detail
    assert "52周位置：72%" in detail and "低 1.363 ~ 高 1.662" in detail
    assert "MA200：1.546" in detail and "-5% 1.469" not in detail
    assert "+10%警戒" not in detail

    snap.ma200_deviation = 0.08
    assert "+10%警戒 1.701" in format_opportunity_detail(snap)


def test_compact_detail_deduplicates_and_shows_key_drivers():
    from src.opportunity import snapshot_key_drivers

    snap = _snapshot(46, "WATCH")
    snap.asset_code = "008163"
    snap.asset_name = "南方标普红利低波50ETF联接A"
    snap.pricing_asset_code = "515450"
    snap.benchmark_code = "SPCLLHCP"
    snap.benchmark_name = "标普中国A股大盘红利低波50"
    snap.dividend_yield1 = 4.59
    snap.dividend_yield2 = 4.59
    snap.dividend_yield_used = 4.59
    snap.pe1 = 10.92
    snap.pe2 = 10.92
    snap.pb = 0.90
    snap.cn10y = 1.51
    snap.cn10y_source = "chinabond"
    snap.dividend_bond_spread = 3.08
    snap.dividend_bond_ratio = 3.03
    snap.valuation_score = 39.0
    snap.dividend_yield_score = 16.0
    snap.spread_score = 15.0
    snap.long_term_score = 3.0
    snap.tactical_score = 4.0
    snap.crowding_score = 0.0
    snap.ma200 = 1.395
    snap.ma200_deviation = 0.0865
    snap.rsi14 = 55.89
    snap.crowding_ratio = 1.59
    snap.crowding_level = "ELEVATED"
    snap.scoring_mode = "ABSOLUTE_FALLBACK"
    snap.technical_price_basis = "qfq_history_close"

    drivers = snapshot_key_drivers(snap)
    assert drivers is not None
    assert "看点：估值偏优(39/45)" in drivers
    assert "拖累：" in drivers
    assert "高于年线(MA200 +8.6%)" in drivers
    assert "RSI14 56(中性)" in drivers
    assert "拥挤偏热(1.59x)" in drivers

    detail = format_opportunity_detail(snap)
    assert f"重点：{drivers}" in detail
    assert "D/P1" not in detail and "D/P2" not in detail
    assert "PE1" not in detail and "PE2" not in detail
    assert "PE：10.92 · PB：0.90" in detail
    assert "股息率：16 / 20 ｜ 利差/比值：15 / 15" in detail
    assert "历史分位：暂无（<code>绝对值回退</code>）" in detail
    assert "总分：<b>46 / 100</b>" not in detail

    # Different DP1/DP2 or PE1/PE2 are still displayed cleanly
    snap.dividend_yield1 = 4.20
    snap.pe1 = 9.50
    detail_diff = format_opportunity_detail(snap)
    assert "D/P1 4.20%" in detail_diff and "D/P2 4.59%" in detail_diff
    assert "PE1：9.50 / PE2：10.92" in detail_diff

    # One-sided missing DP2 must still display available DP1
    snap.dividend_yield1 = 4.25
    snap.dividend_yield2 = None
    snap.dividend_yield_used = None
    detail_one_side = format_opportunity_detail(snap)
    assert "D/P1 4.25%" in detail_one_side and "D/P2 暂无" in detail_one_side
    snap.dividend_yield1 = 4.59
    snap.dividend_yield2 = 4.59
    snap.dividend_yield_used = 4.59

    # Degraded technicals suppress key drivers
    snap.technical_price_basis = "unavailable"
    assert snapshot_key_drivers(snap) is None

    # Degraded V2 fallback suppresses key drivers
    snap.technical_price_basis = "qfq_history_close"
    snap.active_model_available = False
    assert snapshot_key_drivers(snap) is None

    # Missing MA200/RSI14 (e.g. newly listed ETF) must not emit false drags
    snap.active_model_available = True
    snap.ma200_deviation = None
    snap.rsi14 = None
    snap.long_term_score = 0.0
    snap.tactical_score = 0.0
    snap.drawdown_score = None
    drivers_new = snapshot_key_drivers(snap)
    assert drivers_new is not None
    assert "高于年线" not in drivers_new and "贴近均线" not in drivers_new
    assert "RSI14" not in drivers_new
    assert "估值偏优(39/45)" in drivers_new


def test_key_drivers_valuation_completeness_and_aligned_labels():
    from src.opportunity import snapshot_key_drivers

    # 1. Incomplete valuation components (missing cn10y and pb) must NOT flag 估值偏贵
    incomplete = _snapshot(40, "NEUTRAL")
    incomplete.dividend_yield_used = 4.20
    incomplete.cn10y = None
    incomplete.pb = None
    incomplete.valuation_score = 12.0
    incomplete.scoring_mode = "ABSOLUTE_FALLBACK"
    incomplete.technical_price_basis = "qfq_realtime"
    drivers_inc = snapshot_key_drivers(incomplete)
    assert drivers_inc is None or "估值偏贵" not in drivers_inc

    # 1b. Monotone strong valuation: even without PB, 31/45 (>=60%) still highlights 看点
    strong_no_pb = _snapshot(47, "WATCH")
    strong_no_pb.dividend_yield_used = 4.77
    strong_no_pb.cn10y = 1.52
    strong_no_pb.pb = None
    strong_no_pb.valuation_score = 31.0
    strong_no_pb.scoring_mode = "ABSOLUTE_FALLBACK"
    strong_no_pb.technical_price_basis = "qfq_history_close"
    drivers_strong = snapshot_key_drivers(strong_no_pb) or ""
    assert "看点：估值偏优(31/45)" in drivers_strong

    # 2. PE/PB percentile alone must NOT collapse to 历史分位：暂无
    pb_only = _snapshot(55, "WATCH")
    pb_only.dividend_yield_percentile = None
    pb_only.spread_percentile = None
    pb_only.pe_percentile = None
    pb_only.pb_percentile = 0.90
    pb_only.scoring_mode = "ABSOLUTE_FALLBACK"
    detail_pb = format_opportunity_detail(pb_only)
    assert "分位：PB 90%" in detail_pb
    assert "历史分位：暂无" not in detail_pb

    # 3. All 5 review classification cases align strictly with existing labels
    def _scored_snap(score, level):
        s = _snapshot(score, level)
        s.scoring_mode = "ABSOLUTE_FALLBACK"
        return s

    s_rsi40 = _scored_snap(60, "MODERATE")
    s_rsi40.rsi14 = 40.0
    s_rsi40.tactical_score = 14.0
    d_rsi40 = snapshot_key_drivers(s_rsi40) or ""
    assert "RSI14 40(偏弱)" in d_rsi40 and "偏超卖" not in d_rsi40

    s_rsi60 = _scored_snap(50, "WATCH")
    s_rsi60.rsi14 = 60.0
    s_rsi60.tactical_score = 4.0
    d_rsi60 = snapshot_key_drivers(s_rsi60) or ""
    assert "RSI14 60(中性)" in d_rsi60 and "RSI偏高" not in d_rsi60

    s_rsi65 = _scored_snap(45, "WATCH")
    s_rsi65.rsi14 = 65.0
    s_rsi65.tactical_score = 0.0
    d_rsi65 = snapshot_key_drivers(s_rsi65) or ""
    assert "RSI14 65(中性)" in d_rsi65 and "偏强" not in d_rsi65

    s_crowd = _scored_snap(50, "WATCH")
    s_crowd.crowding_ratio = 1.20
    s_crowd.crowding_level = "NORMAL"
    s_crowd.crowding_score = 2.0
    d_crowd = snapshot_key_drivers(s_crowd) or ""
    assert "拥挤正常(1.20x)" in d_crowd and "拥挤偏热" not in d_crowd

    s_ma = _scored_snap(50, "WATCH")
    s_ma.ma200_deviation = 0.01
    s_ma.long_term_score = 7.0
    d_ma = snapshot_key_drivers(s_ma) or ""
    assert "贴近均线(MA200 +1.0%)" in d_ma and "位置偏高" not in d_ma


def test_evaluate_opportunity_computes_trend_channel_z_and_stretched_high(monkeypatch):
    import numpy as np
    from src import opportunity
    from src.config import HIGH_RISK_WARNING_LABELS
    from src.data_fetcher import RealtimeQuote
    from src.market import CHINA_CALENDAR
    from src.opportunity import (
        format_briefing_overview,
        smart_briefing_triggers,
        snapshot_dca_action,
        snapshot_risk_warning,
    )

    xshg_days = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2023-01-01", end_date="2026-12-15")]
    dates = xshg_days[-600:]
    # Gentle uptrend followed by a sharp rally so MA200 >= +10% and causal log-trend Z >= +1.0σ
    t = np.arange(len(dates), dtype=float)
    closes = np.exp(0.0002 * t)
    closes[-40:] *= np.linspace(1.0, 1.22, 40)
    hist_df = pd.DataFrame(
        {"收盘": closes, "成交额": np.full(len(dates), 1e8)},
        index=pd.DatetimeIndex(dates),
    )
    hist_df.attrs.update(
        price_basis="qfq",
        price_basis_asof=dates[-1].isoformat(),
        technical_history_days=1800,
    )

    now = datetime.fromisoformat(f"{dates[-1].isoformat()}T14:50:00+08:00")
    monkeypatch.setattr(opportunity, "_now", lambda: now)
    monkeypatch.setattr(opportunity, "ensure_trade_days_loaded", AsyncMock())
    val_row = {
        "benchmark_code": "000922",
        "valuation_date": dates[-1].isoformat(),
        "benchmark_name": "中证红利",
        "pe1": 7.5,
        "pe2": 7.5,
        "pb": 0.85,
        "dividend_yield1": 4.8,
        "dividend_yield2": 4.8,
        "source": "csindex",
    }
    bond_row = {"yield_date": dates[-1].isoformat(), "cn10y": 1.8, "source": "chinabond"}
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=val_row))
    monkeypatch.setattr(opportunity, "get_valuation_history", lambda *args, **kwargs: [val_row])
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=bond_row))
    monkeypatch.setattr(opportunity, "get_bond_history", lambda *args, **kwargs: [bond_row])

    rule = _rule(id=1, asset_code="515180", benchmark_code="000922", min_score=60)
    snap = asyncio.run(
        evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={}),
            quote=RealtimeQuote(float(closes[-1]), now),
            hist_df=hist_df,
        )
    )
    assert snap.trend_channel_z is not None and snap.trend_channel_z >= 1.0
    assert snap.ma200_deviation is not None and snap.ma200_deviation >= 0.10
    assert snapshot_risk_warning(snap) == "STRETCHED_HIGH"
    assert snapshot_dca_action(snap) == "暂停定投/等回落"

    detail = format_opportunity_detail(snap)
    assert f"对数趋势通道：Z={snap.trend_channel_z:+.2f}σ（近5年因果口径）" in detail
    assert HIGH_RISK_WARNING_LABELS["STRETCHED_HIGH"] in detail

    overview = format_briefing_overview([rule], {1: snap})
    assert "⏸️趋势高位" in overview

    # Smart briefing remains silent for STRETCHED_HIGH when below threshold & healthy
    should_send, reasons = smart_briefing_triggers([rule], {1: snap}, now=now)
    assert should_send is False and reasons == []


def test_trend_channel_z_cache_isolation_chart_parity_and_raw_precision(monkeypatch):
    import numpy as np
    from src import opportunity
    from src.chart_renderer import build_chart_series_for_snapshot
    from src.data_fetcher import KEY_HIST_CACHE, KEY_LONG_HIST_CACHE, RealtimeQuote
    from src.market import CHINA_CALENDAR
    from src.metrics import LogTrendChannel
    from src.opportunity import snapshot_dca_action, snapshot_risk_warning

    xshg_days = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2019-01-01", end_date="2026-12-15")]
    dates_1500 = xshg_days[-1500:]
    t = np.arange(len(dates_1500), dtype=float)
    closes = np.exp(0.0002 * t)
    closes[:240] *= 2.8  # earlier regime that would skew an uncapped regression
    closes[-40:] *= np.linspace(1.0, 1.22, 40)

    hist_long = pd.DataFrame(
        {"收盘": closes, "成交额": np.full(len(dates_1500), 1e8)},
        index=pd.DatetimeIndex(dates_1500),
    )
    hist_long.attrs.update(
        price_basis="qfq",
        price_basis_asof=dates_1500[-1].isoformat(),
        technical_history_days=1800,
    )
    hist_short = hist_long.iloc[-360:].copy()
    hist_short.attrs.update(
        price_basis="qfq",
        price_basis_asof=dates_1500[-1].isoformat(),
        technical_history_days=550,
    )

    now = datetime.fromisoformat(f"{dates_1500[-1].isoformat()}T14:50:00+08:00")
    monkeypatch.setattr(opportunity, "_now", lambda: now)
    monkeypatch.setattr(opportunity, "ensure_trade_days_loaded", AsyncMock())
    val_row = {
        "benchmark_code": "000922",
        "valuation_date": dates_1500[-1].isoformat(),
        "benchmark_name": "中证红利",
        "pe1": 7.5,
        "pe2": 7.5,
        "pb": 0.85,
        "dividend_yield1": 4.8,
        "dividend_yield2": 4.8,
        "source": "csindex",
    }
    bond_row = {"yield_date": dates_1500[-1].isoformat(), "cn10y": 1.8, "source": "chinabond"}
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=val_row))
    monkeypatch.setattr(opportunity, "get_valuation_history", lambda *args, **kwargs: [val_row])
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=bond_row))
    monkeypatch.setattr(opportunity, "get_bond_history", lambda *args, **kwargs: [bond_row])
    rule = _rule(id=1, asset_code="515180", benchmark_code="000922", min_score=60)
    quote = RealtimeQuote(float(closes[-1]), now)

    # 1. P2 #1: Legacy TECHNICAL_HISTORY_DAYS=550 & ENABLE_DRAWDOWN_DIAGNOSTICS=False:
    # Viewing /opchart (populating KEY_LONG_HIST_CACHE or even KEY_HIST_CACHE with 1800d)
    # must NOT change trend_channel_z or DCA advice.
    monkeypatch.setattr(opportunity, "TECHNICAL_HISTORY_DAYS", 550)
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_DIAGNOSTICS", False)
    snap_before = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={KEY_HIST_CACHE: {"515180": hist_short}}), quote=quote, hist_df=hist_short)
    )
    snap_after_long_cache = asyncio.run(
        evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={KEY_HIST_CACHE: {"515180": hist_short}, KEY_LONG_HIST_CACHE: {"515180": hist_long}}),
            quote=quote,
            hist_df=hist_short,
        )
    )
    snap_after_shared_cache = asyncio.run(
        evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={KEY_HIST_CACHE: {"515180": hist_long}}),
            quote=quote,
            hist_df=hist_long,
        )
    )
    snap_opchart_short_plus_long = asyncio.run(
        evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={}),
            quote=quote,
            hist_df=hist_short,
            long_hist_df=hist_long,
        )
    )
    snap_opchart_long_plus_long = asyncio.run(
        evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={}),
            quote=quote,
            hist_df=hist_long,
            long_hist_df=hist_long,
        )
    )
    for snap in (
        snap_before,
        snap_after_long_cache,
        snap_after_shared_cache,
        snap_opchart_short_plus_long,
        snap_opchart_long_plus_long,
    ):
        assert snap.trend_channel_z is None
        assert snapshot_dca_action(snap) == snapshot_dca_action(snap_before)

    # 2. P2 #2: On 1,500 bars inside the decision window, snapshot and chart produce the exact same Z over 1260 sessions.
    monkeypatch.setattr(opportunity, "TECHNICAL_HISTORY_DAYS", 2500)
    snap_1500 = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=quote, hist_df=hist_long)
    )
    _, channel = build_chart_series_for_snapshot(snap_1500, hist_long)
    assert channel is not None and channel.obs_count == 1260
    assert snap_1500.trend_channel_z == pytest.approx(channel.current_z)

    # 3. P3: Raw precision (0.9996) must NOT be prematurely rounded to 1.000 before risk check.
    fake_channel = LogTrendChannel(
        dates=dates_1500[-600:],
        prices=closes[-600:],
        trend=closes[-600:],
        upper_1=closes[-600:],
        lower_1=closes[-600:],
        upper_2=closes[-600:],
        lower_2=closes[-600:],
        current_z=0.9996,
        annualized_growth=0.05,
        sigma_pct=0.10,
        start_date=dates_1500[-600],
        end_date=dates_1500[-1],
        obs_count=600,
        span_years=2.4,
    )
    monkeypatch.setattr(opportunity, "calculate_log_trend_channel", lambda *args, **kwargs: fake_channel)
    snap_raw = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=quote, hist_df=hist_long)
    )
    assert snap_raw.ma200_deviation is not None and snap_raw.ma200_deviation >= 0.10
    assert snap_raw.trend_channel_z == pytest.approx(0.9996)
    assert snapshot_risk_warning(snap_raw) is None
    monkeypatch.undo()

    # 4. P2 #1 (round 2): TECHNICAL_HISTORY_DAYS=550 & ENABLE_DRAWDOWN_DIAGNOSTICS=True:
    # Briefing passing short hist_df with populated KEY_LONG_HIST_CACHE must match /opchart passing long_hist_df.
    monkeypatch.setattr(opportunity, "_now", lambda: now)
    monkeypatch.setattr(opportunity, "ensure_trade_days_loaded", AsyncMock())
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=val_row))
    monkeypatch.setattr(opportunity, "get_valuation_history", lambda *args, **kwargs: [val_row])
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=bond_row))
    monkeypatch.setattr(opportunity, "get_bond_history", lambda *args, **kwargs: [bond_row])
    monkeypatch.setattr(opportunity, "TECHNICAL_HISTORY_DAYS", 550)
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_DIAGNOSTICS", True)
    hist_long_fresh = hist_long.copy()
    hist_long_fresh.attrs.update(
        provider="akshare",
        fetched_at=now.isoformat(),
        technical_history_days=1800,
    )
    snap_briefing_dd = asyncio.run(
        evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={KEY_LONG_HIST_CACHE: {"515180": hist_long_fresh}}),
            quote=quote,
            hist_df=hist_short,
        )
    )
    snap_opchart_dd = asyncio.run(
        evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={}),
            quote=quote,
            hist_df=hist_short,
            long_hist_df=hist_long_fresh,
        )
    )
    _, chart_ch_dd = build_chart_series_for_snapshot(snap_opchart_dd, hist_long_fresh)
    assert snap_briefing_dd.trend_channel_z is not None
    assert snap_briefing_dd.trend_channel_z == pytest.approx(snap_opchart_dd.trend_channel_z)
    assert snapshot_dca_action(snap_briefing_dd) == snapshot_dca_action(snap_opchart_dd)
    assert chart_ch_dd is not None
    assert snap_opchart_dd.trend_channel_z == pytest.approx(chart_ch_dd.current_z)

    # 5. P2 #2 (round 2): Custom TECHNICAL_HISTORY_DAYS=1000 & ENABLE_DRAWDOWN_DIAGNOSTICS=False:
    # Decision and chart share the exact same 1000-calendar-day window.
    monkeypatch.setattr(opportunity, "TECHNICAL_HISTORY_DAYS", 1000)
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_DIAGNOSTICS", False)
    snap_1000 = asyncio.run(
        evaluate_opportunity(rule, SimpleNamespace(bot_data={}), quote=quote, hist_df=hist_long)
    )
    _, chart_ch_1000 = build_chart_series_for_snapshot(snap_1000, hist_long)
    assert chart_ch_1000 is not None
    assert (chart_ch_1000.end_date - chart_ch_1000.start_date).days <= 1000
    assert snap_1000.trend_channel_z == pytest.approx(chart_ch_1000.current_z)


def test_valuation_attribution_explains_pb_recovery_even_if_score_flat():
    from src.opportunity import compute_score_attribution

    old = _snapshot(55, "WATCH")
    old.dividend_yield_score, old.spread_score, old.valuation_score = 16, 15, 31
    old.crowding_score = 8
    new = _snapshot(55, "WATCH")
    new.dividend_yield_score, new.spread_score, new.valuation_score = 16, 15, 39
    new.pb = .91
    delta, text = compute_score_attribution(old, new)
    assert delta == 0 and "PB补齐+8" in text and "估值+8" in text and "拥挤-8" in text
    assert "PB缺失-8" in compute_score_attribution(new, old)[1]
    old.pb = .92
    old.dividend_yield_score = 8
    assert "股息率+8" in compute_score_attribution(old, new)[1]
    assert "PB" not in compute_score_attribution(old, new)[1]


def test_drawdown_targets_and_briefing_crossing():
    from src import opportunity as op

    snap = _snapshot(41, "NEUTRAL")
    snap.asset_code, snap.pricing_asset_code = "008163", "515450"
    snap.high_52w, snap.drawdown_52w = 1.56, 1 - .92
    rule = _rule(last_score=40, last_level="NEUTRAL", last_drawdown_tier=5)
    assert "代理ETF 252日回撤 8.00%" in op.format_drawdown_targets(snap)
    assert "下档 12% ≈ 1.373" in op.format_drawdown_targets(snap, compact=True)
    assert "8% ≈ 1.435" in op.format_opportunity_detail(snap)
    snap.technical_price_basis = "qfq_realtime"
    now = datetime.fromisoformat(snap.snapshot_at)
    snap.technical_price_date = now.date().isoformat()
    snap.data_quality = "OK"
    snap.scoring_mode = "ABSOLUTE_FALLBACK"
    assert not op.should_send_opportunity_alert(rule, snap)[0]
    assert op.briefing_drawdown_change(rule, snap, now) == 8
    assert op.smart_briefing_triggers([rule], {rule["id"]: snap}, now) == (
        True, ["008163 触及 8% 回撤观察档"]
    )
    assert op.briefing_drawdown_change(dict(rule, last_drawdown_tier=8), snap, now) is None
    snap.technical_price_date = "2026-08-12"
    assert op.briefing_drawdown_change(rule, snap, now) is None
    snap.technical_price_date = now.date().isoformat()
    for key, value in [
        ("data_quality", "STALE_VALUATION"), ("scoring_mode", "NONE"),
        ("technical_price_basis", "qfq_history_close"), ("active_model_available", False),
        ("drawdown_52w", None),
    ]:
        old = getattr(snap, key)
        setattr(snap, key, value)
        assert op.briefing_drawdown_change(rule, snap, now) is None
        setattr(snap, key, old)
    for changed in (dict(rule, last_monitor_model="v1"),
                    dict(rule, last_monitor_model_reset_date=snap.technical_price_date)):
        assert op.briefing_drawdown_change(changed, snap, now) is None
    snap.technical_price_basis = "unavailable"
    assert op.format_drawdown_targets(snap) == ""


def test_small_change_persists_pb_and_source_transitions(monkeypatch):
    from src import opportunity as op

    old = _snapshot(55, "WATCH")
    old.valuation_source = "csindex"
    monkeypatch.setattr(op, "latest_opportunity_snapshot", lambda _: vars(old))
    new = _snapshot(56, "WATCH")
    new.valuation_source = "csindex"
    assert not op.snapshot_should_persist(1, new)
    new.pb = 1.6  # remains zero points
    assert op.snapshot_should_persist(1, new)
    new.pb = None
    new.valuation_source = "csv_import"
    assert op.snapshot_should_persist(1, new)


def test_invalid_drawdown_can_neither_alert_nor_rearm():
    from src import opportunity as op

    snap = _snapshot(55, "WATCH")
    snap.technical_price_basis, snap.technical_price_date = "qfq_realtime", "2026-08-13"
    snap.scoring_mode, snap.data_quality = "PERCENTILE", "OK"
    rule = _rule(last_drawdown_tier=5)
    for high, dd in [(float("nan"), 0), (-1, .12), (float("inf"), .12), (2, float("nan")), (2, -.1)]:
        snap.high_52w, snap.drawdown_52w = high, dd
        assert not op.format_drawdown_targets(snap)
        assert op.briefing_drawdown_change(rule, snap, None) is None


def test_confirmed_close_eligibility_comes_from_price_series(monkeypatch, mock_calendar_preload):
    from src import opportunity as op

    now = datetime.fromisoformat("2026-08-24T15:05:00+08:00")
    monkeypatch.setattr(op, "_now", lambda: now)
    monkeypatch.setattr(op, "get_cached_valuation", AsyncMock(return_value=None))
    df = pd.DataFrame({"收盘": [100.0] * 549 + [91.0]}, index=pd.bdate_range(end=now.date(), periods=550))
    rule = _rule(last_monitor_score=50)
    for fetched, confirmed in [("14:59", False), ("15:00", True)]:
        df.attrs.update(price_basis="qfq", price_basis_asof="2026-08-24",
                        fetched_at=f"2026-08-24T{fetched}:00+08:00")
        snap = asyncio.run(evaluate_opportunity(rule, SimpleNamespace(bot_data={}), hist_df=df, fetch_quote=False))
        assert snap.confirmed_close is confirmed
        assert snap.technical_price_basis == "qfq_history_close"
        # Isolate the price gate with otherwise eligible valuation inputs.
        snap.data_quality, snap.scoring_mode, snap.total_score = "INSUFFICIENT_VALUATION_HISTORY", "ABSOLUTE_FALLBACK", 65
        _, reasons = op.smart_briefing_triggers([rule], {1: snap}, now)
        assert any("仅有历史" in r for r in reasons) is not confirmed
        assert any("达到补仓阈值" in r for r in reasons) is confirmed
        assert any("触及 8%" in r for r in reasons) is confirmed
        changed = dict(rule, last_monitor_model="v1")
        assert op.should_rebaseline_monitor_in_briefing(changed, snap, intraday_monitor_enabled=False) is confirmed
        assert op.briefing_drawdown_change(rule, snap, now + timedelta(days=1)) is None
