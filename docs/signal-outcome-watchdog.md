# Signal outcome baseline and watchdog

`scripts/validate_signal_outcome_baseline.py` reads `results/signal_outcomes.csv`
by default and emits deterministic JSON. `--check` compares the core 48-row
baseline guard and exits nonzero with an explicit mismatch map when the result
changes. The helper does not read or mutate open tracker state.

`OUTCOME_WATCHDOG_MODE` defaults to `WARN_ONLY`. Closed tracker rows are checked
after CSV append, and violations produce fixed metrics and warnings. Live tracker
processing remains fail-open. `FAIL_FAST` raises only when
`watch_outcome_rows(..., offline=True)` is called by an offline or CI caller;
the live integration always calls it without that flag.

The baseline reports gross/net/cost totals, outcome counts, EOD cost share,
duplicate IDs, session/timestamp/geometry checks, ticker concentration,
late-entry count, and non-finite numeric row count. `nan`, `inf`, and `-inf`
in any CSV numeric field produce a `non_finite_numeric` violation and are
excluded from totals. WARN_ONLY records the violation and increments the fixed
metric `bist_outcome_watch_non_finite_numeric_total`; offline FAIL_FAST raises.
Valid zero values remain valid numeric values and are not classified as
non-finite. The tracked three-row file at
`tests/fixtures/signal_outcomes_baseline.csv` is analyzer-only: it exercises
the report calculations, and its watchdog guard is injected explicitly by
unit tests. It is not the production 48-row guard and must not be described as
passing the production guard. Production `--check` requires the ignored live
`results/signal_outcomes.csv`; that file is not a test fixture and must not be
added to git. Cost parity is diagnostic only; no tracker cost formula is
changed in this phase.

## Historical outcome matrix

`python scripts/analyze_signal_outcome_matrix.py [CSV_PATH]` is a read-only,
deterministic report over the closed outcome CSV. It emits a baseline plus
entry-cutoff cells for `15:00`, `15:30`, `16:00`, and `16:30` TR. Entry
timestamps are converted from UTC to TR and a row is included only when its
local entry time is strictly earlier than the cutoff.

The `historical_filter_approximation` section applies documented comparisons to
chronological CSV rows. Stop cooldown cells skip the next N distinct entry
sessions for the same ticker after an included `STOP_HIT`; the same-day
TARGET/EOD cell suppresses later same-ticker entries on that local session.
These are historical filtering approximations over already-observed outcomes,
not causal replay: they do not reconstruct scanner decisions, fills, bars, or
the state that existed at entry time. The output explicitly reports that true
OOS replay is unavailable when source/provenance/bar coverage is incomplete.
The optional `--db` argument only inspects an existing local SQLite database in
read-only mode; the command never downloads data or writes live settings,
tracker state, scanner state, paper trading state, or formulas.

This report is diagnostic evidence only and does not authorize live flags,
cutoffs, cooldowns, or any other production behavior change.
