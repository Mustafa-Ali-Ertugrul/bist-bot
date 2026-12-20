"""Deterministic signal-outcome baseline analysis and offline watchdog checks.

The analyzer is intentionally separate from the live tracker state.  It reads
closed outcome rows and produces a stable JSON-compatible report.  The watcher
is a fail-open observation boundary for live rows; FAIL_FAST only raises when
the caller explicitly marks the check as offline/CI.
"""

from __future__ import annotations

import csv
import logging
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from bist_bot.app_metrics import inc_counter
from bist_bot.market_calendar import is_bist_open

TR = timezone(timedelta(hours=3))
DEFAULT_CSV_PATH = Path("results/signal_outcomes.csv")
DEFAULT_LATE_ENTRY_CUTOFF = time(15, 0)
VALID_OUTCOMES = frozenset({"STOP_HIT", "TARGET_HIT", "EOD_CLOSE", "MAX_HOLD"})
NUMERIC_FIELDS = (
    "score",
    "entry_price",
    "stop",
    "target",
    "exit_price",
    "holding_min",
    "mfe_pct",
    "mae_pct",
    "gross_pnl",
    "net_pnl",
)

WATCHDOG_METRICS = {
    "duplicate_signal_id": "bist_outcome_watch_duplicate_signal_id_total",
    "invalid_outcome": "bist_outcome_watch_invalid_outcome_total",
    "invalid_geometry": "bist_outcome_watch_invalid_geometry_total",
    "negative_net_after_target": "bist_outcome_watch_negative_net_after_target_total",
    "off_session_entry": "bist_outcome_watch_off_session_entry_total",
    "missing_timestamps": "bist_outcome_watch_missing_timestamps_total",
    "non_finite_numeric": "bist_outcome_watch_non_finite_numeric_total",
}

_LOGGER = logging.getLogger(__name__)


class OutcomeWatchdogViolation(ValueError):
    """Raised only for an offline/CI FAIL_FAST watchdog invocation."""

    def __init__(self, violations: Sequence[Mapping[str, Any]]) -> None:
        self.violations = list(violations)
        super().__init__(f"signal outcome watchdog violations: {len(self.violations)}")


def read_outcome_rows(path: str | Path = DEFAULT_CSV_PATH) -> list[dict[str, str]]:
    """Read closed outcome rows without mutating tracker or live result state."""
    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _number(row: Mapping[str, Any], key: str) -> float:
    try:
        value = float(row.get(key, ""))
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _non_finite_numeric_fields(row: Mapping[str, Any]) -> tuple[str, ...]:
    fields: list[str] = []
    for field in NUMERIC_FIELDS:
        try:
            value = float(row.get(field, ""))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            fields.append(field)
    return tuple(fields)


def _timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(TR)


def _cutoff(value: str | time | None) -> time:
    if value is None:
        return DEFAULT_LATE_ENTRY_CUTOFF
    if isinstance(value, time):
        return value
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid late-entry cutoff: {value!r}") from exc


def _round(value: float) -> float:
    return round(value, 2)


def analyze_outcome_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    late_entry_cutoff: str | time | None = None,
) -> dict[str, Any]:
    """Return deterministic baseline diagnostics for a frozen row sequence."""
    cutoff = _cutoff(late_entry_cutoff)
    outcome_counts = Counter(str(row.get("outcome", "")) for row in rows)
    gross_total = sum(_number(row, "gross_pnl") for row in rows)
    net_total = sum(_number(row, "net_pnl") for row in rows)
    cost_total = gross_total - net_total
    eod_rows = [row for row in rows if row.get("outcome") == "EOD_CLOSE"]
    eod_gross = sum(_number(row, "gross_pnl") for row in eod_rows)
    eod_net = sum(_number(row, "net_pnl") for row in eod_rows)
    eod_cost = eod_gross - eod_net
    ticker_counts = Counter(str(row.get("ticker", "")) for row in rows)
    row_count = len(rows)
    non_finite_numeric_count = sum(
        bool(_non_finite_numeric_fields(row)) for row in rows
    )

    duplicate_ids = sorted(
        signal_id
        for signal_id, count in Counter(
            str(row.get("signal_id", "")) for row in rows if row.get("signal_id") not in (None, "")
        ).items()
        if count > 1
    )
    off_session = 0
    invalid_outcome = 0
    invalid_geometry = 0
    late_entry = 0
    missing_timestamps = 0
    for row in rows:
        entry = _timestamp(row.get("entry_ts"))
        exit_time = _timestamp(row.get("exit_ts"))
        if entry is None or exit_time is None:
            missing_timestamps += 1
        if entry is not None:
            if not is_bist_open(entry):
                off_session += 1
            if entry.time() >= cutoff:
                late_entry += 1
        if row.get("outcome") not in VALID_OUTCOMES:
            invalid_outcome += 1
        entry_price = _number(row, "entry_price")
        stop = _number(row, "stop")
        target = _number(row, "target")
        exit_price = _number(row, "exit_price")
        if not (
            entry_price > 0
            and stop > 0
            and target > 0
            and exit_price > 0
            and stop < entry_price < target
        ):
            invalid_geometry += 1

    eod_share = (eod_cost / abs(eod_gross) * 100) if eod_gross else 0.0
    return {
        "row_count": row_count,
        "outcome_counts": dict(sorted(outcome_counts.items())),
        "gross_total": _round(gross_total),
        "net_total": _round(net_total),
        "cost_total": _round(cost_total),
        "net_positive_count": sum(_number(row, "net_pnl") > 0 for row in rows),
        "net_negative_count": sum(_number(row, "net_pnl") < 0 for row in rows),
        "eod_gross_total": _round(eod_gross),
        "eod_net_total": _round(eod_net),
        "eod_cost_total": _round(eod_cost),
        "eod_cost_share_pct_of_abs_gross": _round(eod_share),
        "duplicate_signal_id": duplicate_ids,
        "off_session_entries": off_session,
        "invalid_outcome_count": invalid_outcome,
        "invalid_geometry_count": invalid_geometry,
        "ticker_concentration": {
            ticker: {"count": count, "share_pct": _round(count / row_count * 100)}
            for ticker, count in sorted(ticker_counts.items())
        },
        "late_entry_count": late_entry,
        "late_entry_cutoff_tr": cutoff.strftime("%H:%M"),
        "missing_timestamp_count": missing_timestamps,
        "non_finite_numeric_count": non_finite_numeric_count,
    }


def analyze_outcome_csv(
    path: str | Path = DEFAULT_CSV_PATH,
    *,
    late_entry_cutoff: str | time | None = None,
) -> dict[str, Any]:
    """Analyze a CSV path and return a machine-readable baseline report."""
    return analyze_outcome_rows(read_outcome_rows(path), late_entry_cutoff=late_entry_cutoff)


def _row_violation(rows: Sequence[Mapping[str, Any]], index: int, kind: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "metric": WATCHDOG_METRICS[kind],
        "row_index": index,
        "signal_id": rows[index].get("signal_id"),
    }


def watch_outcome_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    mode: str = "WARN_ONLY",
    offline: bool = False,
    logger: Any | None = None,
) -> list[dict[str, Any]]:
    """Observe outcome violations; raise only for explicit offline FAIL_FAST.

    Unknown modes are rejected.  A live FAIL_FAST request is deliberately
    downgraded to WARN_ONLY so tracker/scanner paths remain fail-open.
    """
    normalized_mode = str(mode).strip().upper()
    if normalized_mode not in {"WARN_ONLY", "FAIL_FAST"}:
        raise ValueError(f"unsupported outcome watchdog mode: {mode!r}")
    effective_fail_fast = normalized_mode == "FAIL_FAST" and offline
    duplicate_ids = {
        signal_id
        for signal_id, count in Counter(
            str(row.get("signal_id", "")) for row in rows if row.get("signal_id") not in (None, "")
        ).items()
        if count > 1
    }
    violations: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        signal_id = str(row.get("signal_id", ""))
        for field in _non_finite_numeric_fields(row):
            violation = _row_violation(rows, index, "non_finite_numeric")
            violation["field"] = field
            violations.append(violation)
        if signal_id in duplicate_ids:
            violations.append(_row_violation(rows, index, "duplicate_signal_id"))
        if row.get("outcome") not in VALID_OUTCOMES:
            violations.append(_row_violation(rows, index, "invalid_outcome"))
        entry = _timestamp(row.get("entry_ts"))
        exit_time = _timestamp(row.get("exit_ts"))
        if entry is None or exit_time is None:
            violations.append(_row_violation(rows, index, "missing_timestamps"))
        if entry is not None and not is_bist_open(entry):
            violations.append(_row_violation(rows, index, "off_session_entry"))
        entry_price = _number(row, "entry_price")
        stop = _number(row, "stop")
        target = _number(row, "target")
        exit_price = _number(row, "exit_price")
        if not (
            entry_price > 0
            and stop > 0
            and target > 0
            and exit_price > 0
            and stop < entry_price < target
        ):
            violations.append(_row_violation(rows, index, "invalid_geometry"))
        if row.get("outcome") == "TARGET_HIT" and _number(row, "net_pnl") < 0:
            violations.append(_row_violation(rows, index, "negative_net_after_target"))

    metrics = Counter(violation["metric"] for violation in violations)
    for metric, amount in sorted(metrics.items()):
        inc_counter(metric, amount)
    sink = logger or _LOGGER
    for violation in violations:
        sink.warning("outcome_watchdog_violation", extra=violation)
    if effective_fail_fast and violations:
        raise OutcomeWatchdogViolation(violations)
    return violations
