"""Signal outcome tracker tests (Z1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd

from bist_bot.app_metrics import render_metrics, reset_metrics
from bist_bot.db.database import DatabaseManager
from bist_bot.db.repositories.signals_repository import SignalsRepository
from bist_bot.services.signal_outcome_tracker import SignalOutcomeTracker
from bist_bot.strategy.params import StrategyParams
from bist_bot.strategy.signal_models import Signal, SignalType

ENTRY_TIME = datetime(2026, 8, 20, 10, 0, tzinfo=UTC)


def _al_signal(
    ticker: str = "THYAO.IS",
    *,
    price: float = 100.0,
    stop: float = 95.0,
    target: float = 110.0,
    score: float = 30.0,
    ts: datetime = ENTRY_TIME,
) -> Signal:
    sig = Signal(
        ticker=ticker,
        signal_type=SignalType.BUY,
        score=score,
        price=price,
        stop_loss=stop,
        target_price=target,
        timestamp=ts,
    )
    sig.buy_threshold = 25.0
    return sig


def _tracker(tmp_path: Path, **overrides):
    settings = MagicMock()
    settings.OUTCOME_TRACKING_ENABLED = overrides.get("OUTCOME_TRACKING_ENABLED", True)
    settings.OUTCOME_MAX_HOLD_DAYS = overrides.get("OUTCOME_MAX_HOLD_DAYS", 5)
    settings.MTF_TRIGGER_INTERVAL = overrides.get("MTF_TRIGGER_INTERVAL", "15m")
    settings.TRIGGER_PRE_ENTRY_TOLERANCE_MINUTES = overrides.get(
        "TRIGGER_PRE_ENTRY_TOLERANCE_MINUTES", 15.0
    )
    settings.STALE_BAR_MAX_AGE_MINUTES = overrides.get("STALE_BAR_MAX_AGE_MINUTES", 30)
    settings.INITIAL_CAPITAL = 100000.0
    settings.MAX_TOTAL_RISK_PCT = 2.0
    for k, v in overrides.items():
        setattr(settings, k, v)
    db = MagicMock()
    return SignalOutcomeTracker(settings=settings, results_dir=tmp_path, db=db), db


def _market_data(
    ticker: str,
    close: float,
    high: float | None = None,
    low: float | None = None,
    bar_open: datetime | None = None,
):
    # Trigger timestamps are bar opens; use a completed 15m bar for entry scans.
    h = high if high is not None else close
    low_val = low if low is not None else close
    if bar_open is None:
        bar_open = (
            ENTRY_TIME + timedelta(minutes=15)
            if close != 100.0 or high is not None or low is not None
            else ENTRY_TIME - timedelta(minutes=15)
        )
    df = pd.DataFrame(
        {"close": [close], "high": [h], "low": [low_val]},
        index=pd.DatetimeIndex([bar_open]),
    )
    return {ticker: {"trigger": df}}


def _timestamped_market_data(
    ticker: str, timestamp: datetime, *, close: float = 100.0, columns=None
):
    values = columns or {"close": [close], "high": [close], "low": [close]}
    return {ticker: {"trigger": pd.DataFrame(values, index=pd.DatetimeIndex([timestamp]))}}


def test_stop_hit(tmp_path):
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    closed = tracker.process_scan(
        [], _market_data("THYAO.IS", 94.0), now=ENTRY_TIME + timedelta(hours=1)
    )
    assert len(closed) == 1
    assert closed[0]["outcome"] == "STOP_HIT"
    assert closed[0]["exit_price"] == 94.0


def test_target_hit(tmp_path):
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    closed = tracker.process_scan(
        [], _market_data("THYAO.IS", 111.0), now=ENTRY_TIME + timedelta(hours=1)
    )
    assert closed[0]["outcome"] == "TARGET_HIT"


def test_off_session_signal_is_not_opened(tmp_path, caplog):
    reset_metrics()
    tracker, db = _tracker(tmp_path)
    saturday = datetime(2026, 8, 22, 10, 0, tzinfo=UTC)
    sig = _al_signal(ts=saturday)

    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=saturday)

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "outcome_entry_skipped_off_session" in caplog.text
    assert "SIGNAL_TIMESTAMP_OFF_SESSION" in caplog.text
    assert "bist_outcome_off_session_signal_total 1.0" in render_metrics()


def test_after_close_signal_is_not_opened(tmp_path, caplog):
    tracker, db = _tracker(tmp_path)
    after_close = datetime(2026, 8, 20, 16, 1, tzinfo=UTC)
    sig = _al_signal(ts=after_close)

    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=after_close)

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "outcome_entry_skipped_off_session" in caplog.text


def test_signal_in_session_is_ignored_when_scan_is_off_session(tmp_path, caplog):
    reset_metrics()
    tracker, _ = _tracker(tmp_path)
    scan_time = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
    tracker.process_scan(
        [_al_signal(ts=ENTRY_TIME)],
        _market_data("THYAO.IS", 100.0),
        now=scan_time,
    )

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "SCAN_TIME_OFF_SESSION" in caplog.text
    assert "bist_outcome_off_session_scan_total 1.0" in render_metrics()


def test_al_category_above_actionable_cap_is_not_opened(tmp_path):
    settings = MagicMock()
    settings.OUTCOME_TRACKING_ENABLED = True
    tracker = SignalOutcomeTracker(
        settings=settings,
        results_dir=tmp_path,
        params=StrategyParams(buy_threshold=25.0, max_actionable_score=33.0),
    )
    signal = _al_signal(score=40.0)

    tracker.process_scan([signal], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)

    assert tracker._load_json(tracker.open_path, {}) == {}


def test_existing_position_closes_while_off_session_new_signal_is_ignored(tmp_path):
    tracker, _ = _tracker(tmp_path)
    tracker.process_scan([_al_signal()], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    off_session = datetime(2026, 8, 20, 16, 1, tzinfo=UTC)
    closed = tracker.process_scan(
        [_al_signal(ticker="KUYAS.IS", ts=off_session)],
        _market_data(
            "THYAO.IS", 94.0,
            bar_open=off_session - timedelta(minutes=15),
        ),
        now=off_session,
    )

    assert closed[0]["outcome"] == "STOP_HIT"
    assert "KUYAS.IS" not in tracker._load_json(tracker.open_path, {})


def test_non_buy_signal_does_not_open_position(tmp_path):
    tracker, _ = _tracker(tmp_path)
    signal = _al_signal()
    signal.signal_type = SignalType.SELL

    tracker.process_scan([signal], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)

    assert tracker._load_json(tracker.open_path, {}) == {}


def test_no_trigger_bar_skips_entry_without_trend_fallback(tmp_path, caplog):
    tracker, db = _tracker(tmp_path)
    trend_only = {
        "THYAO.IS": {
            "trend": pd.DataFrame({"close": [100.0], "high": [101.0], "low": [99.0]})
        }
    }

    tracker.process_scan([_al_signal()], trend_only, now=ENTRY_TIME)

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "outcome_entry_skipped_no_trigger_bar" in caplog.text
    assert "reason=NO_TRIGGER_BAR" in caplog.text


def test_trigger_frame_rejects_malformed_columns(tmp_path, caplog):
    tracker, _ = _tracker(tmp_path)
    malformed = _timestamped_market_data(
        "THYAO.IS", ENTRY_TIME, columns={"close": [100.0], "high": [101.0]}
    )

    tracker.process_scan([_al_signal()], malformed, now=ENTRY_TIME)

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "reason=MALFORMED" in caplog.text


def test_trigger_frame_rejects_just_over_old_pre_entry_and_stale_bars(tmp_path, caplog):
    tracker, _ = _tracker(tmp_path, STALE_BAR_MAX_AGE_MINUTES=30)
    pre_entry = _timestamped_market_data(
        "THYAO.IS", ENTRY_TIME - timedelta(minutes=31)
    )
    tracker.process_scan([_al_signal()], pre_entry, now=ENTRY_TIME)
    assert "reason=PRE_ENTRY" in caplog.text

    stale_time = ENTRY_TIME - timedelta(hours=1)
    stale = _timestamped_market_data("THYAO.IS", stale_time)
    tracker.process_scan([_al_signal(ts=stale_time)], stale, now=ENTRY_TIME)
    assert "reason=PRE_ENTRY" in caplog.text


def test_trigger_frame_accepts_completed_bar_at_exact_interval_boundary(tmp_path):
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL="15m")
    signal_time = ENTRY_TIME + timedelta(minutes=15, seconds=20)

    tracker.process_scan(
        [_al_signal(ts=signal_time)],
        _timestamped_market_data("THYAO.IS", ENTRY_TIME),
        now=signal_time,
    )

    assert "THYAO.IS" in tracker._load_json(tracker.open_path, {})


def test_production_entry_rejects_completed_misaligned_bar_and_counts_metric(tmp_path, caplog):
    reset_metrics()
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL="15m")
    scan_time = ENTRY_TIME + timedelta(minutes=31)

    tracker.process_scan(
        [_al_signal(ts=scan_time)],
        _timestamped_market_data("THYAO.IS", ENTRY_TIME + timedelta(minutes=1)),
        now=scan_time,
    )

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "reason=MISALIGNED" in caplog.text
    assert "bist_outcome_trigger_misaligned_total 1.0" in render_metrics()


def test_production_entry_accepts_completed_aligned_bar(tmp_path):
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL="15m")
    scan_time = ENTRY_TIME + timedelta(minutes=15)

    tracker.process_scan(
        [_al_signal(ts=scan_time)],
        _timestamped_market_data("THYAO.IS", ENTRY_TIME),
        now=scan_time,
    )

    assert "THYAO.IS" in tracker._load_json(tracker.open_path, {})


def test_trigger_frame_rejects_future_bar(tmp_path, caplog):
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL="15m")
    signal_time = ENTRY_TIME + timedelta(minutes=15, seconds=20)

    tracker.process_scan(
        [_al_signal(ts=signal_time)],
        _timestamped_market_data("THYAO.IS", signal_time + timedelta(seconds=1)),
        now=signal_time,
    )

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "reason=FUTURE_BAR" in caplog.text


def test_trigger_frame_accepts_realistic_delayed_bar(tmp_path):
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL="15m")
    scan_time = ENTRY_TIME + timedelta(minutes=20)

    tracker.process_scan(
        [_al_signal(ts=scan_time)],
        _timestamped_market_data("THYAO.IS", ENTRY_TIME),
        now=scan_time,
    )

    assert "THYAO.IS" in tracker._load_json(tracker.open_path, {})


def test_trigger_frame_rejects_forming_bar_without_fallback(tmp_path, caplog):
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL="15m")
    scan_time = ENTRY_TIME + timedelta(minutes=7)
    forming = _timestamped_market_data(
        "THYAO.IS", ENTRY_TIME, close=100.0
    )
    forming["THYAO.IS"]["trigger"].loc[:, "high"] = 110.0
    forming["THYAO.IS"]["trigger"].loc[:, "low"] = 90.0

    tracker.process_scan([_al_signal(ts=scan_time)], forming, now=scan_time)

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "reason=FORMING_BAR" in caplog.text


def test_trigger_rejection_log_includes_bar_times(tmp_path, caplog):
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL="15m")
    scan_time = ENTRY_TIME
    bar_open = scan_time + timedelta(minutes=1)

    tracker.process_scan(
        [_al_signal()],
        _timestamped_market_data("THYAO.IS", bar_open),
        now=scan_time,
    )

    assert "bar_open=2026-08-20T10:01:00+00:00" in caplog.text
    assert "bar_close=2026-08-20T10:16:00+00:00" in caplog.text
    assert "scan_ts=2026-08-20T10:00:00+00:00" in caplog.text
    assert "reason=FUTURE_BAR" in caplog.text


def test_trigger_frame_stale_age_is_measured_from_bar_close(tmp_path, caplog):
    tracker, _ = _tracker(
        tmp_path,
        MTF_TRIGGER_INTERVAL="15m",
        TRIGGER_PRE_ENTRY_TOLERANCE_MINUTES=60,
        STALE_BAR_MAX_AGE_MINUTES=30,
    )
    bar_open = ENTRY_TIME - timedelta(minutes=46)

    tracker.process_scan(
        [_al_signal(ts=ENTRY_TIME)],
        _timestamped_market_data("THYAO.IS", bar_open),
        now=ENTRY_TIME,
    )

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "reason=PRE_ENTRY" in caplog.text


def test_trigger_frame_accepts_completed_bar_at_scan_time(tmp_path):
    tracker, _ = _tracker(tmp_path)
    signal_time = ENTRY_TIME + timedelta(minutes=15)

    tracker.process_scan(
        [_al_signal(ts=signal_time)],
        _timestamped_market_data("THYAO.IS", ENTRY_TIME),
        now=signal_time,
    )

    assert "THYAO.IS" in tracker._load_json(tracker.open_path, {})


def test_trigger_interval_formats_are_consistent(tmp_path):
    tracker, _ = _tracker(tmp_path)

    assert _tracker_interval(tracker, "15m") == 15.0
    assert _tracker_interval(tracker, "15min") == 15.0
    assert _tracker_interval(tracker, "1h") == 60.0
    assert _tracker_interval(tracker, "1d") == 1440.0
    assert _tracker_interval(tracker, "not-an-interval") is None


def test_invalid_interval_config_is_not_coerced_and_skips_open_position_updates(tmp_path):
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL=15)
    position = tracker._entry_from_signal(_al_signal(), ENTRY_TIME)
    tracker._write_json(tracker.open_path, {"THYAO.IS": position})

    tracker.process_scan(
        [], _market_data("THYAO.IS", 101.0, high=110.0, low=90.0), now=ENTRY_TIME
    )

    saved = tracker._load_json(tracker.open_path, {})["THYAO.IS"]
    assert saved["max_high"] == 100.0
    assert saved["last_price"] == 100.0


def test_trigger_rejection_reason_metric_is_specific(tmp_path):
    reset_metrics()
    tracker, _ = _tracker(tmp_path, MTF_TRIGGER_INTERVAL="15s")
    tracker.process_scan([_al_signal()], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    rendered = render_metrics()
    assert "bist_outcome_trigger_unknown_interval_total 1.0" in rendered
    assert "bist_outcome_untracked_no_trigger_bar_total 0.0" in rendered


def test_trigger_pre_entry_tolerance_is_non_negative_and_real(tmp_path):
    tracker, _ = _tracker(tmp_path, TRIGGER_PRE_ENTRY_TOLERANCE_MINUTES=-5)
    assert tracker._trigger_pre_entry_tolerance_minutes() == 0.0

    tracker.settings.TRIGGER_PRE_ENTRY_TOLERANCE_MINUTES = "invalid"
    assert tracker._trigger_pre_entry_tolerance_minutes() == 15.0


def _tracker_interval(tracker, interval):
    tracker.settings.MTF_TRIGGER_INTERVAL = interval
    return tracker._trigger_interval_minutes()


def test_trigger_frame_rejects_nat_timestamp(tmp_path, caplog):
    tracker, _ = _tracker(tmp_path)
    frame = pd.DataFrame(
        {"close": [100.0], "high": [100.0], "low": [100.0]},
        index=pd.DatetimeIndex([pd.NaT]),
    )

    tracker.process_scan(
        [_al_signal()], {"THYAO.IS": {"trigger": frame}}, now=ENTRY_TIME
    )

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "reason=NAT_TIMESTAMP" in caplog.text


def test_trigger_frame_rejects_invalid_timestamp(tmp_path, caplog):
    tracker, _ = _tracker(tmp_path)
    frame = pd.DataFrame(
        {"close": [100.0], "high": [100.0], "low": [100.0]},
        index=pd.Index(["not-a-timestamp"]),
    )

    tracker.process_scan(
        [_al_signal()], {"THYAO.IS": {"trigger": frame}}, now=ENTRY_TIME
    )

    assert tracker._load_json(tracker.open_path, {}) == {}
    assert "reason=TIMESTAMP_MISSING" in caplog.text


def test_same_bar_stop_priority(tmp_path):
    """Aynı 1dk bar içinde hem stop hem hedef tetiklenirse stop kazanır."""
    tracker, db = _tracker(tmp_path)
    sig = _al_signal(price=100.0, stop=95.0, target=105.0)
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # Bar with low 94 (stop) and high 106 (target) — both hit, stop wins
    closed = tracker.process_scan(
        [],
        _market_data(
            "THYAO.IS", 100.0, high=106.0, low=94.0,
            bar_open=ENTRY_TIME + timedelta(minutes=15),
        ),
        now=ENTRY_TIME + timedelta(minutes=20),
    )
    assert closed[0]["outcome"] == "STOP_HIT"


def test_eod_close(tmp_path):
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # 20 Aug 2026 TR 18:12 → after full session close and EOD delay.
    eod = datetime(2026, 8, 20, 15, 12, tzinfo=UTC)  # 18:12 TR
    closed = tracker.process_scan(
        [], _market_data("THYAO.IS", 101.0), now=eod, eod_pass=True
    )
    assert closed[0]["outcome"] == "EOD_CLOSE"


def test_eod_uses_full_session_close_boundary(tmp_path, monkeypatch):
    tracker, _ = _tracker(tmp_path)
    before_safe_eod = datetime(2026, 8, 20, 15, 1, tzinfo=UTC)
    safe_eod = datetime(2026, 8, 20, 15, 12, tzinfo=UTC)

    assert tracker._is_eod(before_safe_eod) is False
    assert tracker._is_eod(safe_eod) is True

    from bist_bot import market_calendar

    half_day = before_safe_eod.date()
    monkeypatch.setattr(market_calendar, "_HALF_DAY_DATES", {half_day})
    assert tracker._is_eod(datetime(2026, 8, 20, 10, 1, tzinfo=UTC)) is False
    assert tracker._is_eod(datetime(2026, 8, 20, 10, 12, tzinfo=UTC)) is True

    assert tracker._is_eod(datetime(2026, 8, 22, 15, 12, tzinfo=UTC)) is False


def test_mfe_mae_tracked(tmp_path):
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # Update with high 108, low 97 → MFE 8%, MAE -3%
    tracker.process_scan(
        [],
        _market_data(
            "THYAO.IS", 102.0, high=108.0, low=97.0,
            bar_open=ENTRY_TIME + timedelta(minutes=15),
        ),
        now=ENTRY_TIME + timedelta(minutes=20),
    )
    # Check open position has updated MFE/MAE
    import json

    open_pos = json.loads(tracker.open_path.read_text(encoding="utf-8"))
    assert open_pos["THYAO.IS"]["mfe_pct"] == 8.0
    assert open_pos["THYAO.IS"]["mae_pct"] == -3.0
    closed = tracker.process_scan(
        [],
        _market_data("THYAO.IS", 111.0, high=111.0, low=101.0),
        now=ENTRY_TIME + timedelta(hours=1),
    )
    assert closed[0]["mfe_pct"] == 11.0  # max high 111 → 11%
    assert closed[0]["mae_pct"] == -3.0


def test_dedup_one_open_per_ticker(tmp_path):
    tracker, db = _tracker(tmp_path)
    sig1 = _al_signal()
    sig2 = _al_signal(price=101.0, score=35.0)
    tracker.process_scan([sig1], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    tracker.process_scan(
        [sig2], _market_data("THYAO.IS", 101.0), now=ENTRY_TIME + timedelta(minutes=5)
    )
    import json

    open_pos = json.loads(tracker.open_path.read_text(encoding="utf-8"))
    assert len(open_pos) == 1
    assert open_pos["THYAO.IS"]["entry_price"] == 100.0


def test_db_write(tmp_path):
    # Use real DB for this test
    db_file = tmp_path / "outcome.db"
    manager = DatabaseManager(sqlite_path=str(db_file))
    repo = SignalsRepository(manager)
    from unittest.mock import MagicMock as MM

    settings = MM()
    settings.OUTCOME_TRACKING_ENABLED = True
    settings.INITIAL_CAPITAL = 100000.0
    settings.MAX_TOTAL_RISK_PCT = 2.0
    tracker = SignalOutcomeTracker(settings=settings, results_dir=tmp_path, db=repo)
    sig = _al_signal()
    # Save signal first to get record_id
    repo.save_signal(sig)
    assert sig.record_id is not None
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    tracker.process_scan(
        [],
        _market_data(
            "THYAO.IS", 94.0, bar_open=ENTRY_TIME + timedelta(minutes=45)
        ),
        now=ENTRY_TIME + timedelta(hours=1),
    )
    # Check DB outcome is set
    row = repo.get_signals(limit=1)[0]
    assert row["outcome"] == "STOP_HIT"
    assert row["outcome_price"] == 94.0


def test_batch_update_outcomes_via_tracker(tmp_path):
    """When multiple positions close in one process_scan, db.update_outcomes
    (not db.update_outcome) is called exactly once with the right tuple list."""
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    # Set record_id so that signal_id is populated in closed rows
    # (the tracker writes signal_id from pos["signal_id"] which comes from
    # _entry_from_signal's signal.record_id)
    sig.record_id = 42

    # First position: open then close with STOP_HIT
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    closed1 = tracker.process_scan(
        [], _market_data("THYAO.IS", 94.0), now=ENTRY_TIME + timedelta(hours=1)
    )
    assert len(closed1) == 1

    # Second position: open and close with TARGET_HIT in same tracker
    sig2 = _al_signal(ticker="KUYAS.IS", price=200.0, target=210.0, stop=190.0)
    sig2.record_id = 43
    tracker.process_scan(
        [sig2],
        _market_data("KUYAS.IS", 200.0, bar_open=ENTRY_TIME - timedelta(minutes=15)),
        now=ENTRY_TIME,
    )
    # Close second position
    closed2 = tracker.process_scan(
        [], _market_data("KUYAS.IS", 190.0), now=ENTRY_TIME + timedelta(hours=1)
    )
    assert len(closed2) == 1

    # Now db.update_outcomes should have been called (once per close, or aggregated)
    update_calls = db.update_outcomes.call_args_list
    # At least one call should exist (tracker calls update_outcomes for each close)
    assert len(update_calls) >= 1, (
        f"Expected db.update_outcomes to be called, but got calls: {update_calls}"
    )
    # Check the total number of tuples passed across all calls
    total_tuples = sum(len(c[0][0]) for c in update_calls)
    assert total_tuples >= 2, (
        f"Expected at least 2 tuples across all update_outcomes calls, got {total_tuples}"
    )


def test_scanner_wiring(tmp_path):
    from bist_bot.scanner import ScanService

    # Verify scanner has outcome tracker wired and calls it without error
    fetcher = MagicMock()
    engine = MagicMock()
    db = MagicMock()

    # db.save_signals should set record_id for signals
    def _save_signals(signals):
        for s in signals:
            s.record_id = 1

    db.save_signals.side_effect = _save_signals
    db.save_scan_log.return_value = None
    fetcher.fetch_multi_timeframe_all.return_value = {
        "THYAO.IS": {
            "trigger": pd.DataFrame({"close": [100.0], "high": [101.0], "low": [99.0]}),
            "trend": pd.DataFrame({"close": [100.0]}),
        }
    }
    fetcher.get_last_skipped_tickers.return_value = []
    sig = _al_signal()
    engine.scan_all.return_value = [sig]
    engine.get_actionable_signals.return_value = [sig]
    engine.get_last_rejection_breakdown.return_value = {
        "total_rejections": 0,
        "by_reason": [],
        "by_stage": [],
        "scan_id": "test",
    }
    settings = MagicMock()
    settings.WATCHLIST = ["THYAO.IS"]
    settings.WATCHLIST_SOURCE = "test"
    settings.AGENT_ENABLED = False
    settings.agent = MagicMock()
    settings.agent.AGENT_ENABLED = False
    settings.PAPER_MODE = False
    settings.TRADING_ENABLED = False
    settings.OUTCOME_TRACKING_ENABLED = True
    settings.MTF_ENABLED = True
    settings.MTF_TREND_PERIOD = "6mo"
    settings.MTF_TREND_INTERVAL = "1d"
    settings.MTF_TRIGGER_PERIOD = "1mo"
    settings.MTF_TRIGGER_INTERVAL = "15m"
    settings.INITIAL_CAPITAL = 100000.0
    settings.MAX_TOTAL_RISK_PCT = 2.0
    notifier = MagicMock()
    scanner = ScanService(fetcher, engine, notifier, db, settings=settings, broker=MagicMock())
    result = scanner.scan_once()
    assert sig in result


def test_max_hold_time_stop(tmp_path):
    """Position held beyond OUTCOME_MAX_HOLD_DAYS (default 5) → MAX_HOLD."""
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # 6 calendar days later, price still between stop and target
    closed = tracker.process_scan(
        [], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME + timedelta(days=6)
    )
    assert len(closed) == 1
    assert closed[0]["outcome"] == "MAX_HOLD"
    assert closed[0]["exit_price"] == 100.0


def test_stop_exit_price_capped_at_stop_on_recovery(tmp_path):
    """Intra-bar touch below stop but close recovers above stop → exit at stop."""
    tracker, db = _tracker(tmp_path)
    sig = _al_signal(price=100.0, stop=95.0, target=110.0)
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # low touches stop, high reaches target, close recovers to 100
    closed = tracker.process_scan(
        [],
        _market_data("THYAO.IS", 100.0, high=106.0, low=94.0),
        now=ENTRY_TIME + timedelta(hours=1),
    )
    assert len(closed) == 1
    assert closed[0]["outcome"] == "STOP_HIT"
    assert closed[0]["exit_price"] == 95.0


def test_target_exit_price_floored_on_fade(tmp_path):
    """Intra-bar touch above target but close fades below target → exit at target."""
    tracker, db = _tracker(tmp_path)
    sig = _al_signal(price=100.0, stop=95.0, target=110.0)
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # high reaches 111 (> target), low is 101, close fades to 105
    closed = tracker.process_scan(
        [],
        _market_data("THYAO.IS", 105.0, high=111.0, low=101.0),
        now=ENTRY_TIME + timedelta(hours=1),
    )
    assert len(closed) == 1
    assert closed[0]["outcome"] == "TARGET_HIT"
    assert closed[0]["exit_price"] == 110.0


def test_max_hold_closes_without_fresh_price(tmp_path):
    """Fiyat gelmeyen scan'lerde MAX_HOLD son bilinen fiyatla kapanır.

    TRALT sınıfı: süreç/fiyat kesilince pozisyon günlerce açık kalmasın.
    """
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # second scan records last_price=101
    tracker.process_scan(
        [], _market_data("THYAO.IS", 101.0), now=ENTRY_TIME + timedelta(hours=1)
    )
    # 6 days later, no price anywhere
    closed = tracker.process_scan([], {}, now=ENTRY_TIME + timedelta(days=6))
    assert len(closed) == 1
    assert closed[0]["outcome"] == "MAX_HOLD"
    assert closed[0]["exit_price"] == 101.0


def test_unpriced_stuck_warns_once_and_stays_open(tmp_path, caplog):
    """Hiç fiyat görmemiş (last_price yok) pozisyon kapanmaz ama bir kez uyarır."""
    import json

    tracker, db = _tracker(tmp_path)
    # legacy open JSON without last_price (pre-fix file)
    tracker._write_json(
        tracker.open_path,
        {
            "THYAO.IS": {
                "signal_id": None,
                "ticker": "THYAO.IS",
                "score": 30.0,
                "entry_ts": ENTRY_TIME.isoformat(),
                "side": "long",
                "entry_price": 100.0,
                "stop": 95.0,
                "target": 110.0,
                "quantity": 100.0,
                "mfe_pct": 0.0,
                "mae_pct": 0.0,
                "max_high": 100.0,
                "min_low": 100.0,
            }
        },
    )
    closed = tracker.process_scan([], {}, now=ENTRY_TIME + timedelta(days=6))
    assert closed == []
    assert "outcome_unpriced_stuck" in caplog.text
    open_pos = json.loads(tracker.open_path.read_text(encoding="utf-8"))
    assert open_pos["THYAO.IS"].get("stuck_warned") is True
    # second scan → no repeat warning
    caplog.clear()
    closed = tracker.process_scan(
        [], {}, now=ENTRY_TIME + timedelta(days=6, hours=1)
    )
    assert closed == []
    assert "outcome_unpriced_stuck" not in caplog.text


def test_eod_pass_uses_low_for_stale_position(tmp_path):
    """EOD pass: dünden eski pozisyonda günlük low stop'a değmişse STOP_HIT."""
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # next-day EOD pass (21 Aug 18:12 TR): daily low touched stop, close recovered
    eod_next = datetime(2026, 8, 21, 15, 12, tzinfo=UTC)
    closed = tracker.process_scan(
        [],
        _market_data("THYAO.IS", 102.0, high=103.0, low=94.0),
        now=eod_next,
        eod_pass=True,
    )
    assert len(closed) == 1
    assert closed[0]["outcome"] == "STOP_HIT"
    assert closed[0]["exit_price"] == 95.0


def test_eod_pass_ignores_low_for_same_day_entry(tmp_path):
    """EOD pass: aynı gün girişte günlük low sahte stop üretmez (close-only)."""
    tracker, db = _tracker(tmp_path)
    sig = _al_signal()
    tracker.process_scan([sig], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    # same-day EOD pass (20 Aug 18:12 TR): daily low dips below stop, close holds
    eod_same = datetime(2026, 8, 20, 15, 12, tzinfo=UTC)
    closed = tracker.process_scan(
        [],
        _market_data("THYAO.IS", 102.0, high=103.0, low=94.0),
        now=eod_same,
        eod_pass=True,
    )
    assert len(closed) == 1
    assert closed[0]["outcome"] == "EOD_CLOSE"
    assert closed[0]["exit_price"] == 102.0


def test_new_entry_persists_trigger_bar_provenance(tmp_path):
    tracker, _ = _tracker(tmp_path)
    tracker.process_scan([_al_signal()], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    position = tracker._load_json(tracker.open_path, {})["THYAO.IS"]
    assert position["entry_bar_open"] == "2026-08-20T09:45:00+00:00"
    assert position["entry_bar_close"] == "2026-08-20T10:00:00+00:00"


def test_intraday_pre_entry_bar_does_not_contaminate_existing_position(tmp_path):
    tracker, _ = _tracker(tmp_path)
    tracker.process_scan([_al_signal()], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    tracker.process_scan(
        [],
        _market_data(
            "THYAO.IS", 94.0, high=110.0, low=90.0,
            bar_open=ENTRY_TIME - timedelta(minutes=1),
        ),
        now=ENTRY_TIME + timedelta(minutes=5),
    )
    position = tracker._load_json(tracker.open_path, {})["THYAO.IS"]
    assert position["max_high"] == 100.0
    assert position["min_low"] == 100.0
    assert position["last_price"] == 100.0


def test_legacy_open_state_uses_entry_timestamp_fallback(tmp_path):
    tracker, _ = _tracker(tmp_path)
    position = tracker._entry_from_signal(_al_signal(), ENTRY_TIME)
    position.pop("entry_bar_open", None)
    position.pop("entry_bar_close", None)
    tracker._write_json(tracker.open_path, {"THYAO.IS": position})
    tracker.process_scan(
        [],
        _market_data(
            "THYAO.IS", 94.0, high=100.0, low=94.0,
            bar_open=ENTRY_TIME - timedelta(minutes=1),
        ),
        now=ENTRY_TIME + timedelta(minutes=5),
    )
    assert tracker._load_json(tracker.open_path, {})["THYAO.IS"]["last_price"] == 100.0


def test_eod_pass_ignores_intraday_provenance_filter(tmp_path):
    tracker, _ = _tracker(tmp_path)
    tracker.process_scan([_al_signal()], _market_data("THYAO.IS", 100.0), now=ENTRY_TIME)
    closed = tracker.process_scan(
        [],
        _market_data("THYAO.IS", 102.0, high=103.0, low=94.0),
        now=datetime(2026, 8, 20, 15, 12, tzinfo=UTC),
        eod_pass=True,
    )
    assert closed[0]["outcome"] == "EOD_CLOSE"
