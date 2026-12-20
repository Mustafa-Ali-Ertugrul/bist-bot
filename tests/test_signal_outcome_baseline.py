"""Frozen, synthetic tests for outcome baseline measurement and watchdog policy."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import scripts.validate_signal_outcome_baseline as baseline_script

from bist_bot.app_metrics import render_metrics, reset_metrics
from bist_bot.services.signal_outcome_tracker import SignalOutcomeTracker
from bist_bot.services.signal_outcome_watchdog import (
    OutcomeWatchdogViolation,
    analyze_outcome_rows,
    watch_outcome_rows,
)
from bist_bot.strategy.params import StrategyParams
from bist_bot.strategy.signal_models import Signal, SignalType

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "signal_outcomes_baseline.csv"
FIXTURE_EXPECTED = {
    "row_count": 3,
    "outcome_counts": {"EOD_CLOSE": 1, "STOP_HIT": 1, "TARGET_HIT": 1},
    "gross_total": 7.0,
    "net_total": 2.0,
    "cost_total": 5.0,
    "net_positive_count": 2,
    "net_negative_count": 1,
    "eod_gross_total": 2.0,
    "eod_net_total": 1.0,
    "eod_cost_total": 1.0,
    "eod_cost_share_pct_of_abs_gross": 50.0,
    "duplicate_signal_id": [],
    "off_session_entries": 0,
    "invalid_outcome_count": 0,
    "invalid_geometry_count": 0,
    "ticker_concentration": {
        "AAA.IS": {"count": 2, "share_pct": 66.67},
        "BBB.IS": {"count": 1, "share_pct": 33.33},
    },
    "late_entry_count": 0,
    "late_entry_cutoff_tr": "15:00",
    "missing_timestamp_count": 0,
    "non_finite_numeric_count": 0,
}


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "signal_id": "1",
        "ticker": "THYAO.IS",
        "entry_ts": "2026-08-20T10:00:00+00:00",
        "exit_ts": "2026-08-20T11:00:00+00:00",
        "entry_price": "100",
        "stop": "95",
        "target": "110",
        "exit_price": "110",
        "outcome": "TARGET_HIT",
        "gross_pnl": "10",
        "net_pnl": "8",
    }
    row.update(overrides)
    return row


def test_baseline_counts_cost_split_and_concentration() -> None:
    rows = [
        _row(signal_id="1", ticker="AAA.IS", gross_pnl="10", net_pnl="8"),
        _row(signal_id="2", ticker="AAA.IS", outcome="STOP_HIT", gross_pnl="-5", net_pnl="-7"),
        _row(signal_id="3", ticker="BBB.IS", outcome="EOD_CLOSE", gross_pnl="2", net_pnl="1"),
    ]

    report = analyze_outcome_rows(rows)

    assert report["row_count"] == 3
    assert report["outcome_counts"] == {"EOD_CLOSE": 1, "STOP_HIT": 1, "TARGET_HIT": 1}
    assert report["gross_total"] == 7.0
    assert report["net_total"] == 2.0
    assert report["cost_total"] == 5.0
    assert report["net_positive_count"] == 2
    assert report["net_negative_count"] == 1
    assert report["ticker_concentration"]["AAA.IS"]["count"] == 2


def test_baseline_detects_duplicate_off_session_and_invalid_geometry() -> None:
    rows = [
        _row(signal_id="dup"),
        _row(
            signal_id="dup",
            entry_ts="2026-08-22T10:00:00+00:00",
            stop="105",
            outcome="NOT_A_REAL_OUTCOME",
        ),
    ]

    report = analyze_outcome_rows(rows)

    assert report["duplicate_signal_id"] == ["dup"]
    assert report["off_session_entries"] == 1
    assert report["invalid_outcome_count"] == 1
    assert report["invalid_geometry_count"] == 1


def test_warn_only_never_raises_and_emits_fixed_metrics() -> None:
    reset_metrics()
    rows = [_row(signal_id="dup", outcome="INVALID"), _row(signal_id="dup", net_pnl="-1")]

    violations = watch_outcome_rows(rows, mode="WARN_ONLY")

    assert {violation["kind"] for violation in violations} >= {
        "duplicate_signal_id",
        "invalid_outcome",
        "negative_net_after_target",
    }
    rendered = render_metrics()
    assert "bist_outcome_watch_duplicate_signal_id_total" in rendered
    assert "bist_outcome_watch_invalid_outcome_total" in rendered


def test_non_finite_numeric_values_are_reported_without_contaminating_totals() -> None:
    reset_metrics()
    rows = [_row(gross_pnl="nan", net_pnl="inf"), _row(signal_id="2", gross_pnl="0", net_pnl="0")]

    report = analyze_outcome_rows(rows)
    violations = watch_outcome_rows(rows, mode="WARN_ONLY")

    assert report["gross_total"] == 0.0
    assert report["net_total"] == 0.0
    assert report["cost_total"] == 0.0
    assert report["non_finite_numeric_count"] == 1
    assert [violation["field"] for violation in violations if violation["kind"] == "non_finite_numeric"] == [
        "gross_pnl",
        "net_pnl",
    ]
    assert all(violation["kind"] != "negative_net_after_target" for violation in violations)
    assert "bist_outcome_watch_non_finite_numeric_total 2.0" in render_metrics()


def test_zero_is_valid_numeric_value() -> None:
    report = analyze_outcome_rows([_row(gross_pnl="0", net_pnl="0")])

    assert report["non_finite_numeric_count"] == 0
    assert report["gross_total"] == 0.0
    assert report["net_total"] == 0.0


def test_watchdog_normalizes_naive_timestamps_as_utc() -> None:
    rows = [_row(entry_ts="2026-08-20T10:00:00", exit_ts="2026-08-20T11:00:00")]

    violations = watch_outcome_rows(rows, mode="WARN_ONLY")
    report = analyze_outcome_rows(rows)

    assert violations == []
    assert report["missing_timestamp_count"] == 0
    assert report["off_session_entries"] == 0


def test_non_finite_numeric_fail_fast_is_offline_only() -> None:
    rows = [_row(gross_pnl="-inf")]

    assert watch_outcome_rows(rows, mode="FAIL_FAST", offline=False)
    with pytest.raises(OutcomeWatchdogViolation) as raised:
        watch_outcome_rows(rows, mode="FAIL_FAST", offline=True)
    assert raised.value.violations[0]["kind"] == "non_finite_numeric"


def test_fail_fast_raises_only_for_offline_call() -> None:
    rows = [_row(outcome="INVALID")]

    with pytest.raises(OutcomeWatchdogViolation):
        watch_outcome_rows(rows, mode="FAIL_FAST", offline=True)
    assert watch_outcome_rows(rows, mode="FAIL_FAST", offline=False)


def test_tracked_fixture_matches_expected_baseline() -> None:
    report = baseline_script.analyze_outcome_csv(FIXTURE_PATH)

    assert report == FIXTURE_EXPECTED
    assert baseline_script._mismatches(report, FIXTURE_EXPECTED) == {}


def test_check_reports_structured_mismatch_for_changed_fixture_field(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(baseline_script, "BASELINE_GUARD", FIXTURE_EXPECTED)
    changed_path = tmp_path / "changed.csv"
    changed_path.write_text(FIXTURE_PATH.read_text(encoding="utf-8").replace(",10,8\n", ",10,9\n"), encoding="utf-8")

    assert baseline_script.main([str(changed_path), "--check"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["guard"]["passed"] is False
    assert payload["guard"]["mismatches"]["net_total"] == {"expected": 2.0, "actual": 3.0}


def test_live_fail_fast_tracker_persists_and_updates_closed_rows(tmp_path) -> None:
    settings = MagicMock()
    settings.OUTCOME_TRACKING_ENABLED = True
    settings.OUTCOME_MAX_HOLD_DAYS = 5
    settings.OUTCOME_WATCHDOG_MODE = "FAIL_FAST"
    db = MagicMock()
    entry_time = datetime(2026, 8, 20, 10, 0, tzinfo=UTC)
    signal = Signal(
        ticker="THYAO.IS",
        signal_type=SignalType.BUY,
        score=30.0,
        price=100.0,
        stop_loss=95.0,
        target_price=110.0,
        timestamp=entry_time,
    )
    signal.buy_threshold = 25.0
    signal.record_id = 42
    params = StrategyParams(buy_threshold=25.0, max_actionable_score=33.0)
    tracker = SignalOutcomeTracker(
        settings=settings,
        results_dir=tmp_path,
        db=db,
        params=params,
    )
    entry_frame = pd.DataFrame(
        {"close": [100.0], "high": [100.0], "low": [100.0]},
        index=pd.DatetimeIndex([entry_time - timedelta(minutes=15)]),
    )
    stop_frame = pd.DataFrame(
        {"close": [94.0], "high": [94.0], "low": [94.0]},
        index=pd.DatetimeIndex([entry_time + timedelta(hours=1)]),
    )

    def raise_live_watchdog_violation(rows, *, mode):
        assert rows[0]["outcome"] == "STOP_HIT"
        assert mode == "FAIL_FAST"
        raise OutcomeWatchdogViolation([{"kind": "invalid_geometry", "row_index": 0}])

    with patch(
        "bist_bot.services.signal_outcome_tracker.watch_outcome_rows",
        side_effect=raise_live_watchdog_violation,
    ) as watchdog:
        tracker.process_scan([signal], {"THYAO.IS": {"trigger": entry_frame}}, now=entry_time)
        closed = tracker.process_scan(
            [],
            {"THYAO.IS": {"trigger": stop_frame}},
            now=entry_time + timedelta(hours=1),
        )

    assert closed[0]["outcome"] == "STOP_HIT"
    assert tracker.csv_path.exists()
    assert "STOP_HIT" in tracker.csv_path.read_text(encoding="utf-8")
    watchdog.assert_called_once_with(closed, mode="FAIL_FAST")
    db.update_outcomes.assert_called_once_with([(42, "STOP_HIT", 94.0, "live_tracker")])
