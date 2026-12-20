"""Tests for the read-only historical signal outcome matrix analysis."""

from __future__ import annotations

from pathlib import Path

from scripts.analyze_signal_outcome_matrix import analyze_csv, analyze_rows


def _row(**overrides: object) -> dict[str, str]:
    row = {
        "signal_id": "1",
        "ticker": "AAA.IS",
        "entry_ts": "2026-08-20T11:59:00+00:00",
        "exit_ts": "2026-08-20T12:30:00+00:00",
        "entry_price": "100",
        "stop": "95",
        "target": "110",
        "exit_price": "101",
        "outcome": "EOD_CLOSE",
        "gross_pnl": "2",
        "net_pnl": "1",
    }
    row.update({key: str(value) for key, value in overrides.items()})
    return row


def test_cutoff_uses_utc_to_tr_and_strictly_less_than() -> None:
    rows = [
        _row(signal_id="before", entry_ts="2026-08-20T11:59:59+00:00"),
        _row(signal_id="at", entry_ts="2026-08-20T12:00:00+00:00"),
        _row(signal_id="later", entry_ts="2026-08-20T12:30:00+00:00"),
    ]

    report = analyze_rows(rows)

    assert report["entry_cutoff_matrix"]["15:00"]["signal_ids"] == ["before"]
    assert report["entry_cutoff_matrix"]["15:00"]["excluded_signals"] == [
        {"signal_id": "at", "reason": "entry_local_time_not_before_cutoff"},
        {"signal_id": "later", "reason": "entry_local_time_not_before_cutoff"},
    ]
    assert report["entry_cutoff_matrix"]["15:30"]["signal_ids"] == ["before", "at"]


def test_stop_cooldown_skips_next_distinct_entry_sessions_by_ticker() -> None:
    rows = [
        _row(signal_id="stop", entry_ts="2026-08-20T08:00:00+00:00", outcome="STOP_HIT", gross_pnl="-5", net_pnl="-7"),
        _row(signal_id="day1-a", entry_ts="2026-08-21T08:00:00+00:00"),
        _row(signal_id="day1-b", entry_ts="2026-08-21T09:00:00+00:00"),
        _row(signal_id="day2", entry_ts="2026-08-22T08:00:00+00:00"),
        _row(signal_id="other", ticker="BBB.IS", entry_ts="2026-08-21T08:00:00+00:00"),
    ]

    report = analyze_rows(rows)
    cooldown = report["historical_filter_approximation"]["stop_cooldown_sessions"]

    assert cooldown["0"]["signal_ids"] == ["stop", "day1-a", "other", "day1-b", "day2"]
    assert cooldown["1"]["signal_ids"] == ["stop", "other", "day2"]
    assert cooldown["1"]["excluded_signals"] == [
        {"signal_id": "day1-a", "reason": "stop_cooldown_1_session"},
        {"signal_id": "day1-b", "reason": "stop_cooldown_1_session"},
    ]
    assert cooldown["2"]["signal_ids"] == ["stop", "other"]


def test_same_day_target_and_eod_reentry_suppression_is_historical_only() -> None:
    rows = [
        _row(signal_id="target", entry_ts="2026-08-20T08:00:00+00:00", outcome="TARGET_HIT"),
        _row(signal_id="eod", entry_ts="2026-08-20T09:00:00+00:00", outcome="EOD_CLOSE"),
        _row(signal_id="stop", ticker="BBB.IS", entry_ts="2026-08-20T10:00:00+00:00", outcome="STOP_HIT"),
        _row(signal_id="next-day", entry_ts="2026-08-21T08:00:00+00:00"),
    ]

    cell = analyze_rows(rows)["historical_filter_approximation"][
        "same_day_target_eod_reentry_suppression"
    ]

    assert cell["signal_ids"] == ["target", "stop", "next-day"]
    assert cell["excluded_signals"] == [
        {"signal_id": "eod", "reason": "same_day_after_target_or_eod"}
    ]


def test_fixture_csv_smoke() -> None:
    path = Path(__file__).parent / "fixtures" / "signal_outcomes_baseline.csv"

    report = analyze_csv(path)

    assert report["baseline"]["row_count"] == 3
    assert report["replay_status"].startswith("true OOS replay unavailable")
