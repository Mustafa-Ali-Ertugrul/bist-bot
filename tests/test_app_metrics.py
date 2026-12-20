from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from bist_bot.app_metrics import inc_counter, render_metrics, reset_metrics, set_gauge


def test_render_metrics_contains_counter_and_gauge_values() -> None:
    reset_metrics()

    inc_counter("bist_scan_total")
    inc_counter("bist_signal_emitted_total", 3)
    set_gauge("bist_last_scan_duration_ms", 42.5)

    rendered = render_metrics()

    assert "bist_scan_total" in rendered
    assert "bist_signal_emitted_total" in rendered
    assert "bist_last_scan_duration_ms 42.5" in rendered


def test_counter_updates_are_thread_safe() -> None:
    reset_metrics()

    def _increment_many() -> None:
        for _ in range(250):
            inc_counter("bist_scan_total")

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_increment_many) for _ in range(8)]
        for future in futures:
            future.result()

    rendered = render_metrics()

    assert "bist_scan_total 2000.0" in rendered or "bist_scan_total 2000" in rendered


def test_outcome_guard_counters_are_available_and_reset_to_zero() -> None:
    reset_metrics()

    rendered = render_metrics()

    for name in (
        "bist_outcome_off_session_entry_total",
        "bist_outcome_untracked_no_trigger_bar_total",
        "bist_outcome_trigger_malformed_total",
        "bist_outcome_trigger_no_trigger_bar_total",
        "bist_outcome_trigger_pre_entry_total",
        "bist_outcome_trigger_stale_total",
        "bist_outcome_watch_duplicate_signal_id_total",
        "bist_outcome_watch_invalid_outcome_total",
        "bist_outcome_watch_invalid_geometry_total",
        "bist_outcome_watch_negative_net_after_target_total",
        "bist_outcome_watch_off_session_entry_total",
        "bist_outcome_watch_missing_timestamps_total",
        "bist_outcome_watch_non_finite_numeric_total",
    ):
        assert f"{name} 0.0" in rendered


def test_trigger_policy_and_update_skip_metrics_have_fixed_defaults() -> None:
    reset_metrics()
    rendered = render_metrics()
    for name in (
        "bist_outcome_trigger_timestamp_missing_total",
        "bist_outcome_trigger_nat_timestamp_total",
        "bist_outcome_trigger_invalid_interval_total",
        "bist_outcome_trigger_unknown_interval_total",
        "bist_outcome_trigger_future_bar_total",
        "bist_outcome_trigger_forming_bar_total",
        "bist_outcome_trigger_misaligned_total",
        "bist_outcome_update_skip_invalid_bar_total",
        "bist_outcome_update_skip_pre_entry_total",
    ):
        assert f"{name} 0.0" in rendered
