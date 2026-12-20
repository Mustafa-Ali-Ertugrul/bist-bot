"""Shared, side-effect-free trigger-bar validation policy."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pandas as pd

_INTERVAL_RE = re.compile(r"^(?P<amount>[0-9]+(?:\.[0-9]+)?)(?P<unit>m|min|h|d)$")
_INTERVAL_TOKEN_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?(?P<unit>[A-Za-z]+)$")
_UNIT_MINUTES = {"m": 1.0, "min": 1.0, "h": 60.0, "d": 1440.0}
_TR = timezone(timedelta(hours=3))
DEFAULT_MAX_AGE_MINUTES = 30.0


@dataclass(frozen=True)
class TriggerBarEvaluation:
    """Result of evaluating the newest trigger bar."""

    reason: str | None
    bar_open: datetime | None = None
    bar_close: datetime | None = None
    scan_ts: datetime | None = None
    signal_ts: datetime | None = None
    interval_minutes: float | None = None
    bar_age_minutes: float | None = None
    signal_lag_minutes: float | None = None
    max_age_minutes: float | None = None
    timestamp_source: str | None = None
    timestamp_tz_kind: str | None = None
    bar_state: str | None = None

    @property
    def accepted(self) -> bool:
        return self.reason is None


def parse_interval(interval: Any) -> float | None:
    """Parse the explicitly supported interval syntax into minutes."""
    if isinstance(interval, bool) or not isinstance(interval, str):
        return None
    match = _INTERVAL_RE.fullmatch(interval)
    if match is None:
        return None
    try:
        amount = float(match.group("amount"))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(amount) or amount <= 0:
        return None
    minutes = amount * _UNIT_MINUTES[match.group("unit")]
    return minutes if math.isfinite(minutes) and minutes > 0 else None


def interval_rejection_reason(interval: Any) -> str | None:
    """Classify an interval parse failure without changing valid syntax."""
    if isinstance(interval, bool) or not isinstance(interval, str):
        return "INVALID_INTERVAL"
    if parse_interval(interval) is not None:
        return None
    token_match = _INTERVAL_TOKEN_RE.fullmatch(interval)
    if token_match is None:
        return "INVALID_INTERVAL"
    return "INVALID_INTERVAL" if token_match.group("unit") == "M" else "UNKNOWN_INTERVAL"


def normalize_max_age_minutes(value: Any, *, default: float = DEFAULT_MAX_AGE_MINUTES) -> float:
    """Return a positive finite stale-age threshold for every config value."""
    try:
        fallback = float(default)
        age = float(value)
    except (TypeError, ValueError, OverflowError):
        age = float("nan")
        fallback = DEFAULT_MAX_AGE_MINUTES
    if not math.isfinite(fallback) or fallback <= 0:
        fallback = DEFAULT_MAX_AGE_MINUTES
    if not math.isfinite(age) or age <= 0:
        return max(1.0, fallback)
    return max(1.0, age)


def _as_utc(value: Any) -> tuple[datetime | None, str | None]:
    try:
        timestamp = pd.Timestamp(value)
    except (TypeError, ValueError, OverflowError):
        return None, "invalid"
    if pd.isna(timestamp):
        return None, "nat"
    try:
        if timestamp.tzinfo is None:
            return timestamp.to_pydatetime().replace(tzinfo=UTC), "naive"
        return timestamp.tz_convert("UTC").to_pydatetime(), "aware"
    except (TypeError, ValueError, OverflowError):
        return None, "invalid"


def _latest_timestamp(frame: Any) -> tuple[datetime | None, str | None, str | None]:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None, None, None
    source = "index"
    value: Any
    try:
        value = frame.index[-1]
    except (IndexError, TypeError, KeyError):
        return None, None, None
    if isinstance(frame.index, pd.RangeIndex):
        return None, "index", "range"
    if not isinstance(value, pd.Timestamp | datetime):
        value = None
        for column in ("timestamp", "datetime", "date"):
            if column in frame.columns:
                source = column
                try:
                    value = frame[column].iloc[-1]
                except (IndexError, TypeError, KeyError):
                    return None, source, None
                break
        if value is None:
            return None, source, None
    timestamp, tz_kind = _as_utc(value)
    return timestamp, source, tz_kind


def _frame_ohlc_is_valid(frame: Any) -> bool:
    if not isinstance(frame, pd.DataFrame):
        return False
    columns = {str(column).lower(): column for column in frame.columns}
    if not {"close", "high", "low"}.issubset(columns):
        return False
    try:
        close = float(frame[columns["close"]].iloc[-1])
        high = float(frame[columns["high"]].iloc[-1])
        low = float(frame[columns["low"]].iloc[-1])
    except (IndexError, KeyError, TypeError, ValueError, OverflowError):
        return False
    return (
        math.isfinite(close)
        and math.isfinite(high)
        and math.isfinite(low)
        and close > 0
        and high > 0
        and low > 0
        and high >= low
    )


def evaluate_trigger_bar(
    payload: Any,
    *,
    scan_ts: Any,
    signal_ts: Any = None,
    interval: Any,
    allow_forming: bool,
    require_ohlc: bool,
    max_age_minutes: Any = None,
    pre_entry_tolerance_minutes: Any = 0.0,
    require_alignment: bool = False,
) -> TriggerBarEvaluation:
    """Evaluate a trigger payload using the shared scanner/tracker contract."""
    frame = payload.get("trigger") if isinstance(payload, dict) else payload
    scan, scan_tz = _as_utc(scan_ts)
    signal, _ = _as_utc(signal_ts) if signal_ts is not None else (None, None)
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return TriggerBarEvaluation(
            "NO_TRIGGER_BAR", scan_ts=scan, signal_ts=signal, timestamp_tz_kind=scan_tz
        )
    columns = {str(column).lower() for column in frame.columns}
    if require_ohlc and not {"close", "high", "low"}.issubset(columns):
        return TriggerBarEvaluation("MALFORMED", scan_ts=scan, signal_ts=signal)
    if scan is None:
        return TriggerBarEvaluation("TIMESTAMP_MISSING", signal_ts=signal)
    bar_open, source, tz_kind = _latest_timestamp(frame)
    if bar_open is None:
        reason = "NAT_TIMESTAMP" if tz_kind == "nat" else "TIMESTAMP_MISSING"
        return TriggerBarEvaluation(
            reason,
            scan_ts=scan,
            signal_ts=signal,
            timestamp_source=source,
            timestamp_tz_kind=tz_kind,
        )
    if require_ohlc and not _frame_ohlc_is_valid(frame):
        return TriggerBarEvaluation(
            "MALFORMED",
            bar_open=bar_open,
            scan_ts=scan,
            signal_ts=signal,
            timestamp_source=source,
            timestamp_tz_kind=tz_kind,
        )
    interval_minutes = parse_interval(interval)
    if interval_minutes is None:
        return TriggerBarEvaluation(
            interval_rejection_reason(interval) or "INVALID_INTERVAL",
            bar_open=bar_open,
            scan_ts=scan,
            signal_ts=signal,
            timestamp_source=source,
            timestamp_tz_kind=tz_kind,
        )
    bar_close = bar_open + timedelta(minutes=interval_minutes)
    is_intraday = interval_minutes < 1440.0
    bar_state = "COMPLETED"
    if is_intraday and bar_open > scan:
        bar_state = "FUTURE"
        return TriggerBarEvaluation(
            "FUTURE_BAR",
            bar_open=bar_open,
            bar_close=bar_close,
            scan_ts=scan,
            signal_ts=signal,
            interval_minutes=interval_minutes,
            timestamp_source=source,
            timestamp_tz_kind=tz_kind,
            bar_state=bar_state,
        )
    if is_intraday and bar_open <= scan < bar_close:
        bar_state = "FORMING"
        if not allow_forming:
            return TriggerBarEvaluation(
                "FORMING_BAR",
                bar_open=bar_open,
                bar_close=bar_close,
                scan_ts=scan,
                signal_ts=signal,
                interval_minutes=interval_minutes,
                timestamp_source=source,
                timestamp_tz_kind=tz_kind,
                bar_state=bar_state,
            )
    bar_age = (scan - bar_close).total_seconds() / 60.0
    signal_lag = (
        (signal - bar_close).total_seconds() / 60.0 if signal is not None else None
    )
    max_age = (
        normalize_max_age_minutes(max_age_minutes) if max_age_minutes is not None else None
    )
    try:
        tolerance = float(pre_entry_tolerance_minutes)
    except (TypeError, ValueError, OverflowError):
        tolerance = 0.0
    if not math.isfinite(tolerance) or tolerance < 0:
        tolerance = 0.0
    if max_age is not None:
        tolerance = min(tolerance, max_age)
    if is_intraday and signal_lag is not None and signal_lag > tolerance:
        return TriggerBarEvaluation(
            "PRE_ENTRY",
            bar_open=bar_open,
            bar_close=bar_close,
            scan_ts=scan,
            signal_ts=signal,
            interval_minutes=interval_minutes,
            bar_age_minutes=bar_age,
            signal_lag_minutes=signal_lag,
            max_age_minutes=max_age,
            timestamp_source=source,
            timestamp_tz_kind=tz_kind,
            bar_state=bar_state,
        )
    if is_intraday and max_age is not None and bar_age > max_age:
        return TriggerBarEvaluation(
            "STALE",
            bar_open=bar_open,
            bar_close=bar_close,
            scan_ts=scan,
            signal_ts=signal,
            interval_minutes=interval_minutes,
            bar_age_minutes=bar_age,
            signal_lag_minutes=signal_lag,
            max_age_minutes=max_age,
            timestamp_source=source,
            timestamp_tz_kind=tz_kind,
            bar_state=bar_state,
        )
    if require_alignment and is_intraday:
        interval_seconds = interval_minutes * 60.0
        if not math.isclose(bar_open.timestamp() % interval_seconds, 0.0, abs_tol=1e-6):
            return TriggerBarEvaluation(
                "MISALIGNED",
                bar_open=bar_open,
                bar_close=bar_close,
                scan_ts=scan,
                signal_ts=signal,
                interval_minutes=interval_minutes,
                bar_age_minutes=bar_age,
                signal_lag_minutes=signal_lag,
                max_age_minutes=max_age,
                timestamp_source=source,
                timestamp_tz_kind=tz_kind,
                bar_state=bar_state,
            )
    if not is_intraday:
        local_bar_day = bar_open.astimezone(_TR).date()
        local_scan_day = scan.astimezone(_TR).date()
        bar_age = 0.0 if local_bar_day >= local_scan_day else (scan - bar_open).total_seconds() / 60.0
    return TriggerBarEvaluation(
        None,
        bar_open=bar_open,
        bar_close=bar_close,
        scan_ts=scan,
        signal_ts=signal,
        interval_minutes=interval_minutes,
        bar_age_minutes=bar_age,
        signal_lag_minutes=signal_lag,
        max_age_minutes=max_age,
        timestamp_source=source,
        timestamp_tz_kind=tz_kind,
        bar_state=bar_state,
    )


def rejection_log_payload(
    evaluation: TriggerBarEvaluation | None,
    *,
    ticker: str | None = None,
    signal_ts: Any = None,
) -> dict[str, Any]:
    """Return a stable, None-safe structured rejection payload."""
    evaluation = evaluation or TriggerBarEvaluation("NO_TRIGGER_BAR")
    signal = evaluation.signal_ts
    if signal is None and signal_ts is not None:
        signal, _ = _as_utc(signal_ts)
    return {
        "ticker": ticker,
        "reason": evaluation.reason,
        "bar_open": evaluation.bar_open.isoformat() if evaluation.bar_open else None,
        "bar_close": evaluation.bar_close.isoformat() if evaluation.bar_close else None,
        "scan_ts": evaluation.scan_ts.isoformat() if evaluation.scan_ts else None,
        "signal_ts": signal.isoformat() if signal else None,
        "interval_minutes": evaluation.interval_minutes,
        "bar_age_minutes": evaluation.bar_age_minutes,
        "signal_lag_minutes": evaluation.signal_lag_minutes,
        "max_age_minutes": evaluation.max_age_minutes,
        "timestamp_source": evaluation.timestamp_source,
        "timestamp_tz_kind": evaluation.timestamp_tz_kind,
    }


def validate_dataframe(
    frame: Any,
    *,
    scan_ts: Any,
    signal_ts: Any = None,
    interval: Any,
    allow_forming: bool,
    require_ohlc: bool,
    max_age_minutes: Any = None,
    pre_entry_tolerance_minutes: Any = 0.0,
    require_alignment: bool = False,
) -> TriggerBarEvaluation:
    """Compatibility-oriented name for the common evaluator."""
    return evaluate_trigger_bar(
        frame,
        scan_ts=scan_ts,
        signal_ts=signal_ts,
        interval=interval,
        allow_forming=allow_forming,
        require_ohlc=require_ohlc,
        max_age_minutes=max_age_minutes,
        pre_entry_tolerance_minutes=pre_entry_tolerance_minutes,
        require_alignment=require_alignment,
    )
