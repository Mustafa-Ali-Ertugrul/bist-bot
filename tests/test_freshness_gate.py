"""B4 — candle freshness gate tests (stale data ile sinyal üretilmez)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pandas as pd

import bist_bot.scanner as scanner_module
from bist_bot.app_metrics import render_metrics, reset_metrics
from bist_bot.market_calendar import TR
from bist_bot.scanner import ScanService
from bist_bot.services.trigger_bar_policy import evaluate_trigger_bar, parse_interval


def _frames(ticker_last_bar_minutes_ago: dict[str, float]) -> dict[str, dict[str, pd.DataFrame]]:
    now = pd.Timestamp.now(tz="UTC")
    data: dict[str, dict[str, pd.DataFrame]] = {}
    for ticker, age_min in ticker_last_bar_minutes_ago.items():
        idx = [now - pd.Timedelta(minutes=age_min), now - pd.Timedelta(minutes=age_min + 15)]
        trigger = pd.DataFrame(
            {"open": [1.0, 1.0], "close": [1.0, 1.0]}, index=pd.DatetimeIndex(idx)
        )
        trend = pd.DataFrame({"close": [1.0, 2.0]}, index=pd.DatetimeIndex([now, now]))
        data[ticker] = {"trigger": trigger, "trend": trend}
    return data


def _service(notifier=None, warn=0.2, halt=0.4, max_age=30):
    service = ScanService.__new__(ScanService)
    service.settings = cast(
        Any,
        SimpleNamespace(
            STALE_BAR_MAX_AGE_MINUTES=max_age,
            STALE_SYMBOL_WARN_RATIO=warn,
            STALE_SYMBOL_HALT_RATIO=halt,
        ),
    )
    service.notifier = notifier or MagicMock()
    service._last_stale_warn_date = None
    service._last_stale_halt_alert_at = None
    return service


def test_fresh_bars_pass_through(monkeypatch):
    monkeypatch.setattr(scanner_module, "is_bist_open", lambda: True)
    svc = _service()
    data = _frames({"A.IS": 5, "B.IS": 10})
    out = svc._apply_freshness_gate(data)
    assert set(out) == {"A.IS", "B.IS"}


def test_stale_ticker_dropped_during_market_hours(monkeypatch):
    monkeypatch.setattr(scanner_module, "is_bist_open", lambda: True)
    svc = _service()
    frames = {f"T{i}.IS": 5 for i in range(9)}
    frames["OLD.IS"] = 300  # 5 saat eski → atilir (oran 0.1, warn alti)
    data = _frames(frames)
    out = svc._apply_freshness_gate(data)
    assert "OLD.IS" not in out
    assert len(out) == 9
    svc.notifier.send_message.assert_not_called()


def test_stale_ratio_halt_aborts_scan_with_alert(monkeypatch):
    monkeypatch.setattr(scanner_module, "is_bist_open", lambda: True)
    notifier = MagicMock()
    svc = _service(notifier=notifier)
    data = _frames({f"T{i}.IS": 5 for i in range(6)} | {f"S{i}.IS": 600 for i in range(4)})
    out = svc._apply_freshness_gate(data)
    assert out == {}  # halt: sinyal uretilmez
    notifier.send_message.assert_called_once()
    assert "durduruldu" in notifier.send_message.call_args.args[0]


def test_stale_ratio_warn_band_filters_and_dedups(monkeypatch):
    monkeypatch.setattr(scanner_module, "is_bist_open", lambda: True)
    notifier = MagicMock()
    svc = _service(notifier=notifier)
    # 2/10 = 0.2 → warn band (halt 0.4 alti).
    data = _frames({f"T{i}.IS": 5 for i in range(8)} | {f"S{i}.IS": 600 for i in range(2)})
    out = svc._apply_freshness_gate(data)
    assert len(out) == 8
    assert notifier.send_message.call_count == 1

    # Ayni gun ikinci kosu → spam yok.
    data2 = _frames({f"T{i}.IS": 5 for i in range(8)} | {f"S{i}.IS": 600 for i in range(2)})
    out2 = svc._apply_freshness_gate(data2)
    assert len(out2) == 8
    assert notifier.send_message.call_count == 1


def test_no_filtering_outside_market_hours(monkeypatch):
    monkeypatch.setattr(scanner_module, "is_bist_open", lambda: False)
    svc = _service()
    data = _frames({"OLD1.IS": 6000, "OLD2.IS": 9999})
    out = svc._apply_freshness_gate(data)
    assert set(out) == {"OLD1.IS", "OLD2.IS"}


def test_last_bar_age_handles_date_column():
    svc = _service()
    now = pd.Timestamp.now(tz="UTC")
    df = pd.DataFrame(
        {"close": [1.0]},
        index=pd.DatetimeIndex([0]),  # anlamsiz index
    )
    df["date"] = [now - pd.Timedelta(minutes=45)]
    age = svc._last_bar_age_minutes(df)
    assert age is not None and 40 < age < 50


def test_intraday_age_measured_from_bar_close():
    """Bar open 40 dk once olsa da 15m bar'in kapanisi 25 dk once → taze sayilmali."""
    svc = _service()
    now = pd.Timestamp.now(tz="UTC")
    df = pd.DataFrame(
        {"close": [1.0]},
        index=pd.DatetimeIndex([now - pd.Timedelta(minutes=40)]),
    )
    age = svc._last_bar_age_minutes(df, interval="15m")
    assert age is not None and 20 < age < 30


def test_intraday_forming_bar_is_fresh():
    """Yahoo ~15-20 dk gecikmeli BIST verisi: son bar kapanisi 20 dk once → gecmeli."""
    svc = _service()
    now = pd.Timestamp.now(tz="UTC")
    df = pd.DataFrame(
        {"close": [1.0]},
        index=pd.DatetimeIndex([now - pd.Timedelta(minutes=35)]),
    )
    age = svc._last_bar_age_minutes(df, interval="15m")
    assert age is not None and 15 < age < 25


def test_daily_bar_today_is_fresh():
    svc = _service()
    now = pd.Timestamp.now(tz="UTC")
    # Freshness is judged per TR session (scanner converts bar days to TR);
    # build the bar at TR midnight so "today" is unambiguous — a UTC-midnight
    # bar belongs to the previous TR day between 21:00-24:00 UTC.
    today_midnight_tr = now.tz_convert(TR).replace(hour=0, minute=0, second=0, microsecond=0)
    df = pd.DataFrame({"close": [1.0]}, index=pd.DatetimeIndex([today_midnight_tr]))
    age = svc._last_bar_age_minutes(df, interval="1d")
    assert age == 0.0


def test_daily_bar_previous_session_is_stale():
    svc = _service()
    now = pd.Timestamp.now(tz="UTC")
    old = now - pd.Timedelta(days=2)
    df = pd.DataFrame({"close": [1.0]}, index=pd.DatetimeIndex([old]))
    age = svc._last_bar_age_minutes(df, interval="1d")
    assert age is not None and age > 24 * 60


def test_halt_alert_throttled_within_cooldown(monkeypatch):
    monkeypatch.setattr(scanner_module, "is_bist_open", lambda: True)
    notifier = MagicMock()
    svc = _service(notifier=notifier)
    data = _frames({f"S{i}.IS": 600 for i in range(5)})
    assert svc._apply_freshness_gate(data) == {}
    assert notifier.send_message.call_count == 1


def test_trigger_policy_strict_intervals_and_invalid_values():
    assert parse_interval("15m") == 15.0
    assert parse_interval("15min") == 15.0
    assert parse_interval("1h") == 60.0
    assert parse_interval("1d") == 1440.0
    for value in (True, False, None, "", "0m", "-15m", "15M", "15m1", "1h30m", "nanm", "infm"):
        assert parse_interval(value) is None


def test_trigger_policy_distinguishes_unknown_interval():
    scan = pd.Timestamp("2026-08-20 10:30:00", tz="UTC")
    frame = pd.DataFrame(
        {"close": [100.0], "high": [100.0], "low": [100.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-08-20 10:00:00", tz="UTC")]),
    )
    assert evaluate_trigger_bar(
        frame, scan_ts=scan, interval="15s", allow_forming=False, require_ohlc=True
    ).reason == "UNKNOWN_INTERVAL"
    assert evaluate_trigger_bar(
        frame, scan_ts=scan, interval="15M", allow_forming=False, require_ohlc=True
    ).reason == "INVALID_INTERVAL"
    assert evaluate_trigger_bar(
        frame, scan_ts=scan, interval=15, allow_forming=False, require_ohlc=True
    ).reason == "INVALID_INTERVAL"


def test_trigger_policy_rejects_completed_misaligned_bar_only_when_required():
    scan = pd.Timestamp("2026-08-20 10:30:00", tz="UTC")
    frame = pd.DataFrame(
        {"close": [100.0], "high": [100.0], "low": [100.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-08-20 10:01:00", tz="UTC")]),
    )
    assert evaluate_trigger_bar(
        frame,
        scan_ts=scan,
        interval="15m",
        allow_forming=False,
        require_ohlc=True,
        require_alignment=True,
    ).reason == "MISALIGNED"
    assert evaluate_trigger_bar(
        frame, scan_ts=scan, interval="15m", allow_forming=False, require_ohlc=True
    ).accepted


def test_invalid_stale_age_uses_safe_fallback(monkeypatch):
    monkeypatch.setattr(scanner_module, "is_bist_open", lambda: True)
    svc = _service(max_age=-10)
    data = _frames({"OLD.IS": 300})
    out = svc._apply_freshness_gate(data)
    assert out == {}


def test_trigger_policy_naive_and_aware_utc_indices_have_same_state():
    scan = pd.Timestamp("2026-08-20 10:07:00", tz="UTC")
    naive = pd.DataFrame(
        {"close": [100.0], "high": [100.0], "low": [100.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-08-20 10:00:00")]),
    )
    aware = naive.copy()
    aware.index = pd.DatetimeIndex([pd.Timestamp("2026-08-20 10:00:00", tz="UTC")])
    kwargs = dict(
        scan_ts=scan,
        interval="15m",
        allow_forming=False,
        require_ohlc=True,
        max_age_minutes=30,
    )
    assert evaluate_trigger_bar(naive, **kwargs).reason == "FORMING_BAR"
    assert evaluate_trigger_bar(aware, **kwargs).reason == "FORMING_BAR"


def test_trigger_policy_rejects_range_nat_and_nonfinite_ohlc():
    scan = pd.Timestamp("2026-08-20 10:30:00", tz="UTC")
    range_frame = pd.DataFrame({"close": [100.0], "high": [100.0], "low": [100.0]})
    nat_frame = range_frame.copy()
    nat_frame.index = pd.DatetimeIndex([pd.NaT])
    nonfinite = pd.DataFrame(
        {"close": [float("nan")], "high": [100.0], "low": [90.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-08-20 10:00:00", tz="UTC")]),
    )
    assert evaluate_trigger_bar(
        range_frame, scan_ts=scan, interval="15m", allow_forming=False, require_ohlc=True
    ).reason == "TIMESTAMP_MISSING"
    assert evaluate_trigger_bar(
        nat_frame, scan_ts=scan, interval="15m", allow_forming=False, require_ohlc=True
    ).reason == "NAT_TIMESTAMP"
    assert evaluate_trigger_bar(
        nonfinite, scan_ts=scan, interval="15m", allow_forming=False, require_ohlc=True
    ).reason == "MALFORMED"


def test_scanner_allows_forming_bar_but_tracker_policy_rejects_it():
    frame = pd.DataFrame(
        {"close": [100.0], "high": [101.0], "low": [99.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-08-20 10:00:00", tz="UTC")]),
    )
    kwargs = dict(scan_ts=pd.Timestamp("2026-08-20 10:07:00", tz="UTC"), interval="15m")
    assert evaluate_trigger_bar(frame, allow_forming=True, require_ohlc=False, **kwargs).accepted
    assert evaluate_trigger_bar(
        frame, allow_forming=False, require_ohlc=True, **kwargs
    ).reason == "FORMING_BAR"


def test_scanner_logs_and_counts_misaligned_bars_without_filtering_or_halting(monkeypatch, caplog):
    monkeypatch.setattr(scanner_module, "is_bist_open", lambda: True)
    reset_metrics()
    svc = _service(warn=0.2, halt=0.4)
    data = {
        "MISALIGNED.IS": {
            "trigger": pd.DataFrame(
                {"close": [100.0], "high": [100.0], "low": [100.0]},
                index=pd.DatetimeIndex(
                    [pd.Timestamp("2026-08-20 10:01:00", tz="UTC")]
                ),
            )
        }
    }

    out = svc._apply_freshness_gate(
        data, eval_ts=pd.Timestamp("2026-08-20 10:30:00", tz="UTC").to_pydatetime()
    )

    assert set(out) == {"MISALIGNED.IS"}
    assert svc.notifier.send_message.call_count == 0
    assert "scan_misaligned_tickers" in caplog.text
    assert "bist_outcome_trigger_misaligned_total 1.0" in render_metrics()
