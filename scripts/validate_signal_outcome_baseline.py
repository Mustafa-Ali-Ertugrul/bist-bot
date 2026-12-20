"""CLI guard for the deterministic signal outcome baseline."""

from __future__ import annotations

import argparse
import json
import sys

from bist_bot.services.signal_outcome_watchdog import DEFAULT_CSV_PATH, analyze_outcome_csv

BASELINE_GUARD = {
    "row_count": 48,
    "outcome_counts": {"EOD_CLOSE": 25, "STOP_HIT": 14, "TARGET_HIT": 9},
    "gross_total": -344.59,
    "net_total": -1221.46,
    "cost_total": 876.87,
    "net_positive_count": 16,
    "net_negative_count": 32,
    "eod_gross_total": -21.45,
    "eod_net_total": -478.91,
    "eod_cost_total": 457.46,
    "eod_cost_share_pct_of_abs_gross": 2132.68,
    "duplicate_signal_id": [],
    "off_session_entries": 1,
    "invalid_outcome_count": 0,
    "invalid_geometry_count": 0,
    "ticker_concentration": {
        "ALARK.IS": {"count": 5, "share_pct": 10.42},
        "ALTNY.IS": {"count": 2, "share_pct": 4.17},
        "ASTOR.IS": {"count": 1, "share_pct": 2.08},
        "BIMAS.IS": {"count": 2, "share_pct": 4.17},
        "BRSAN.IS": {"count": 1, "share_pct": 2.08},
        "DOHOL.IS": {"count": 1, "share_pct": 2.08},
        "ENERY.IS": {"count": 3, "share_pct": 6.25},
        "EUPWR.IS": {"count": 2, "share_pct": 4.17},
        "FENER.IS": {"count": 1, "share_pct": 2.08},
        "GENIL.IS": {"count": 2, "share_pct": 4.17},
        "GESAN.IS": {"count": 2, "share_pct": 4.17},
        "GLRMK.IS": {"count": 3, "share_pct": 6.25},
        "GSRAY.IS": {"count": 4, "share_pct": 8.33},
        "GUBRF.IS": {"count": 1, "share_pct": 2.08},
        "KCHOL.IS": {"count": 3, "share_pct": 6.25},
        "KRDMD.IS": {"count": 5, "share_pct": 10.42},
        "PASEU.IS": {"count": 1, "share_pct": 2.08},
        "PATEK.IS": {"count": 1, "share_pct": 2.08},
        "RALYH.IS": {"count": 1, "share_pct": 2.08},
        "SOKM.IS": {"count": 1, "share_pct": 2.08},
        "TKFEN.IS": {"count": 1, "share_pct": 2.08},
        "TRALT.IS": {"count": 1, "share_pct": 2.08},
        "TUKAS.IS": {"count": 1, "share_pct": 2.08},
        "TUPRS.IS": {"count": 1, "share_pct": 2.08},
        "VAKBN.IS": {"count": 1, "share_pct": 2.08},
        "YKBNK.IS": {"count": 1, "share_pct": 2.08},
    },
    "late_entry_count": 18,
    "late_entry_cutoff_tr": "15:00",
    "missing_timestamp_count": 0,
    "non_finite_numeric_count": 0,
}


def _mismatches(
    actual: dict[str, object], expected: dict[str, object] | None = None
) -> dict[str, object]:
    expected_values = BASELINE_GUARD if expected is None else expected
    return {
        key: {"expected": expected, "actual": actual.get(key)}
        for key, expected in expected_values.items()
        if actual.get(key) != expected
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", nargs="?", default=str(DEFAULT_CSV_PATH))
    parser.add_argument("--check", action="store_true", help="compare output with the frozen baseline guard")
    args = parser.parse_args(argv)
    report = analyze_outcome_csv(args.csv_path)
    payload: dict[str, object] = {"path": args.csv_path, "baseline": report}
    if args.check:
        mismatches = _mismatches(report)
        payload["guard"] = {"passed": not mismatches, "mismatches": mismatches}
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if not mismatches else 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
