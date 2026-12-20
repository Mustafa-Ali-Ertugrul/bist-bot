"""Read-only, deterministic analysis of historical signal outcome CSV rows.

This command compares the observed CSV rows under entry-time and historical
filter approximations.  It does not replay bars, mutate tracker state, or
authorize any live configuration change.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_CSV_PATH = Path("results/signal_outcomes.csv")
DEFAULT_DB_PATH = Path("bist_signals.db")
TR = timezone(timedelta(hours=3))
CUTOFFS = ("15:00", "15:30", "16:00", "16:30")
COOLDOWNS = (0, 1, 2, 5)


def _number(row: Mapping[str, Any], field: str) -> float:
    try:
        value = float(row.get(field, ""))
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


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


def _signal_id(row: Mapping[str, Any]) -> str:
    return str(row.get("signal_id", ""))


def _round(value: float) -> float:
    return round(value, 2)


def _cell(rows: Sequence[Mapping[str, Any]], excluded_signals: list[dict[str, str]]) -> dict[str, Any]:
    outcomes = Counter(str(row.get("outcome", "")) for row in rows)
    gross_total = sum(_number(row, "gross_pnl") for row in rows)
    net_total = sum(_number(row, "net_pnl") for row in rows)
    row_count = len(rows)
    return {
        "row_count": row_count,
        "signal_ids": [_signal_id(row) for row in rows],
        "outcome_counts": dict(sorted(outcomes.items())),
        "outcome_rates_pct": {
            outcome: _round(count / row_count * 100) for outcome, count in sorted(outcomes.items())
        }
        if row_count
        else {},
        "gross_total": _round(gross_total),
        "net_total": _round(net_total),
        "cost_total": _round(gross_total - net_total),
        "net_positive_count": sum(_number(row, "net_pnl") > 0 for row in rows),
        "net_negative_count": sum(_number(row, "net_pnl") < 0 for row in rows),
        "expectancy": _round(net_total / row_count) if row_count else 0.0,
        "gross_expectancy": _round(gross_total / row_count) if row_count else 0.0,
        "excluded_signals": excluded_signals,
    }


def _ordered_rows(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    indexed = list(enumerate(rows))
    return [
        row
        for _, row in sorted(
            indexed,
            key=lambda item: (_timestamp(item[1].get("entry_ts")) or datetime.max.replace(tzinfo=TR), item[0]),
        )
    ]


def _cutoff_time(value: str) -> time:
    return time.fromisoformat(value)


def _cutoff_cell(rows: Sequence[Mapping[str, Any]], cutoff: str) -> dict[str, Any]:
    selected: list[Mapping[str, Any]] = []
    excluded: list[dict[str, str]] = []
    cutoff_value = _cutoff_time(cutoff)
    for row in _ordered_rows(rows):
        entry = _timestamp(row.get("entry_ts"))
        if entry is None:
            excluded.append({"signal_id": _signal_id(row), "reason": "invalid_entry_timestamp"})
        elif entry.time() < cutoff_value:
            selected.append(row)
        else:
            excluded.append(
                {"signal_id": _signal_id(row), "reason": "entry_local_time_not_before_cutoff"}
            )
    return _cell(selected, excluded)


def _stop_cooldown_cell(rows: Sequence[Mapping[str, Any]], sessions: int) -> dict[str, Any]:
    selected: list[Mapping[str, Any]] = []
    excluded: list[dict[str, str]] = []
    pending_stops: dict[str, list[tuple[Any, set[Any]]]] = {}
    for row in _ordered_rows(rows):
        ticker = str(row.get("ticker", ""))
        entry = _timestamp(row.get("entry_ts"))
        session = entry.date() if entry is not None else None
        blocked = False
        if sessions and session is not None:
            active_stops: list[tuple[Any, set[Any]]] = []
            for stop_session, seen_sessions in pending_stops.get(ticker, []):
                if session > stop_session:
                    seen_sessions.add(session)
                    if len(seen_sessions) <= sessions:
                        blocked = True
                        active_stops.append((stop_session, seen_sessions))
                else:
                    active_stops.append((stop_session, seen_sessions))
            pending_stops[ticker] = active_stops
        if blocked:
            excluded.append(
                {"signal_id": _signal_id(row), "reason": f"stop_cooldown_{sessions}_session"}
            )
            continue
        selected.append(row)
        if sessions and row.get("outcome") == "STOP_HIT" and session is not None:
            pending_stops.setdefault(ticker, []).append((session, set()))
    return _cell(selected, excluded)


def _same_day_reentry_cell(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    selected: list[Mapping[str, Any]] = []
    excluded: list[dict[str, str]] = []
    closed_sessions: set[tuple[str, Any]] = set()
    for row in _ordered_rows(rows):
        entry = _timestamp(row.get("entry_ts"))
        key = (str(row.get("ticker", "")), entry.date() if entry is not None else None)
        if key in closed_sessions:
            excluded.append(
                {"signal_id": _signal_id(row), "reason": "same_day_after_target_or_eod"}
            )
            continue
        selected.append(row)
        if row.get("outcome") in {"TARGET_HIT", "EOD_CLOSE"} and entry is not None:
            closed_sessions.add(key)
    return _cell(selected, excluded)


def _inspect_local_db(path: str | Path) -> dict[str, Any]:
    db_path = Path(path)
    result: dict[str, Any] = {"path": str(db_path), "checked": False, "exists": db_path.exists()}
    if not db_path.is_file():
        result["reason"] = "database_not_found"
        return result
    try:
        with sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                )
            }
            result["checked"] = True
            result["tables"] = sorted(tables)
            for table, key in (("signals", "signal_rows"), ("daily_bars", "daily_bar_rows")):
                if table in tables:
                    result[key] = int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    except (OSError, sqlite3.Error) as exc:
        result["reason"] = f"read_error:{type(exc).__name__}"
    return result


def analyze_rows(rows: Sequence[Mapping[str, Any]], *, db_path: str | Path = DEFAULT_DB_PATH) -> dict[str, Any]:
    """Return the matrix without changing any application or database state."""
    ordered = _ordered_rows(rows)
    return {
        "replay_status": (
            "true OOS replay unavailable: CSV outcomes do not contain causal signal/bar provenance "
            "or complete local bar coverage"
        ),
        "historical_filter_approximation": {
            "semantics": (
                "chronological CSV rows; after an included STOP_HIT, skip the next N distinct "
                "entry sessions for that ticker"
            ),
            "stop_cooldown_sessions": {
                str(sessions): _stop_cooldown_cell(ordered, sessions) for sessions in COOLDOWNS
            },
            "same_day_target_eod_reentry_suppression": _same_day_reentry_cell(ordered),
        },
        "baseline": _cell(ordered, []),
        "entry_cutoff_matrix": {cutoff: _cutoff_cell(ordered, cutoff) for cutoff in CUTOFFS},
        "data_coverage": {
            "csv_row_count": len(rows),
            "database": _inspect_local_db(db_path),
            "local_bars_checked": False,
            "network_downloaded": False,
        },
    }


def analyze_csv(path: str | Path = DEFAULT_CSV_PATH, *, db_path: str | Path = DEFAULT_DB_PATH) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    return analyze_rows(rows, db_path=db_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", nargs="?", default=str(DEFAULT_CSV_PATH))
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="optional local SQLite DB to inspect read-only")
    args = parser.parse_args(argv)
    print(json.dumps(analyze_csv(args.csv_path, db_path=args.db), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
