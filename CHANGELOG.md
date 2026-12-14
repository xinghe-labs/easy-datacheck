# Changelog

## v0.2.0 (Unreleased)

### Added
- `--delimiter CHAR` for `profile`, `check`, `query` and `sample`, plus `--delimiter-left`/`--delimiter-right` for `diff`. Accepts one character or `tab`/`\t`; CSV/TSV readers and DuckDB `read_csv_auto` use the override; other values raise `invalid_arguments`.
- `query --also PATH` (repeatable) mounts additional local datasets as `data_2`, `data_3`, ... for read-only SQL JOINs. Requires `--sql`; SQLite loads all sources into one `:memory:` database under a shared `--max-load-rows`/64 MiB budget, DuckDB registers `CREATE VIEW data_N` per source (unsupported formats such as `.xlsx` raise `unsupported_operation` and suggest `--engine sqlite`), and results add `tables_loaded` (row counts for SQLite, paths for DuckDB). Single-file responses are unchanged.
- `query --select` supports `!col`/`!pattern` exclusions and `*`/`?` wildcards via `fnmatch.fnmatchcase`; positives (exact match before glob) expand in column order, then exclusions subtract without duplicates; unmatched patterns raise `unknown_column`, and an empty result raises `invalid_query`.
- `logs -` reads bounded stdin (64 MiB) when `--format log` is implied or supplied; Nginx/Apache access-log status codes map 5xx/4xx/1xx–3xx to ERROR/WARN/INFO; results include `first_error`.
- `logs --trace ID` captures one correlation ID across all severities and adds `trace_id` plus a bounded `trace_timeline`.
- Java exception groups expose a redacted `root_cause` derived from `Caused by:` chains.
- `check <path>` rule-validation command. `--rules PATH` reads a JSON list or `{"rules": [...]}` (max 1 MiB); repeatable `--rule SPEC` accepts JSON rule objects or shorthands (`not_null:col`, `unique:col`, `max_null_rate:col:0.05`, `type:col:int|float|number|bool|datetime|string`, `min:col:0`, `max:col:100`, `regex:col:pattern`, `allowed:col:a,b,c`, `required_columns:col1,col2`, `min_rows:1`, `max_rows:1000`). Rule syntax is validated before any row is read (`invalid_rule`); `--max-scan-rows` (default 100000), `--max-examples` (0–5, default 3), `--strict-privacy`, `--table` and `--sheet` apply. Exit codes: `0` pass, `1` rule failures (stdout `ok:true`/`passed:false`, empty stderr), `2` invalid rules or input errors.
- `check --propose` infers a starter JSON rule list from the dataset profile (`mode: "propose"`, `rule_count`, `rules`).
- `check` bounds failing examples per rule with `{"row", "value"}` entries, keeps secret-named columns `[REDACTED]`, and suppresses values with `examples_suppressed:true` under `--max-examples 0` or `--strict-privacy`. `unique` keeps SHA-256 digests under a 32 MiB budget (`resource_limit` when exceeded). Aggregate checks `required_columns`/`min_rows`/`max_rows`/`max_null_rate` report `missing_columns`, `scanned_rows`, `null_count`/`null_rate`, `scan_truncated` and a clean `note` when the scan cap makes `max_rows` undecidable.
- `.xlsx` input via a stdlib-only ZIP/XML reader with a 64 MiB decompressed XML entry cap. `--sheet` selects a worksheet for `profile`/`query`/`sample`/`check`; `diff` uses `--sheet-left`/`--sheet-right`.
- `profile` additions: `bottom_values`, `bottom_values_exact`, `top_shapes`, `suggested_role`, numeric `zero_count`/`negative_count`, and `--strict-privacy` (hides frequent values and numeric ranges, keeps counts).
- `--version` prints `easy-datacheck <version>`.
- `diff --trim`, `--ignore-case` and `--float-tol` normalize whitespace, case and small numeric differences for keyed comparisons.
- `pii <path>` scans tabular cells or plain log lines for Luhn-valid card numbers, IBAN (MOD-97), CN ID (MOD 11-2), email, phone, SSN and IPv4; examples are masked in place, PII-named columns are flagged even without matches, `--max-examples 0-5`/`--strict-privacy` suppress values, and `--fail-on-pii` exits `1` when `has_pii` is true.
- `diff --ignore-columns` accepts comma-separated exact names or `fnmatch` glob patterns (for example `updated_at,*_ts`) and excludes matches from keyed row-change comparisons and `distribution_drift`, reporting `ignored_columns`.
- `diff --drift` computes PSI (`epsilon = 1e-6`) on common columns: numeric columns use up to 10 quantile bin edges from a deterministic 4,096-value left reservoir, categorical columns compare probability distributions over the category union, and results add `drift_severity`, `drift_detected` and `distribution_drift` (sorted by `-psi`, with bounded `new_categories`/`removed_categories`; secret-named columns use hashed buckets and redact category names). `diff --fail-on-drift any|moderate|major` implies `--drift` and exits `1` at or above the threshold.
- `profile` numeric results add `outliers` (`iqr_1_5_count`, `extreme_3_0_count`, `sample_size`) when the IQR is positive, and mixed columns whose non-null values are at least 90% numeric gain the `mostly_numeric` anomaly.
- `check` results include `data_integrity` (`malformed_rows`, `complete`, `passed`, `strict`, `truncated`), and `check --strict-malformed` exits `1` when the reader skipped malformed rows instead of silently passing a broken file.

### Changed
- `diff --drift` no longer escalates severity on tiny samples: a column whose smaller side has fewer than 100 non-null values keeps its PSI but reports `severity: "insufficient_sample"` with `sample_adequate: false` and `min_sample_rows`, the overall `drift_severity` becomes `insufficient_sample` when nothing adequate escalated, `drift_detected` is true only for moderate/major, and results add `drift_sample_insufficient`. Three-row fixtures that previously produced PSI 8.477 / `major` now stay below `--fail-on-drift`.
- `profile` counts distinct/frequent values without hashing every cell: short scalars use exact tuple keys and only long cells are digested, and the Space-Saving eviction picks the least frequent value from a heap instead of scanning all 256 slots per new value. A 100k x 4 CSV now profiles in ~2.7s instead of ~8.5s; `distinct_count`, `top_values` and `max_count_error` keep their semantics (`-0.0`/`0.0` and repeated `NaN` count as one value).
- Docs updated for all Milestone 1–3 features (`SKILL.md`, READMEs, `references/*.md`): `logs -`/status levels/`first_error`/`root_cause`/`--trace`, `check --propose`, `--version`, `diff --trim`/`--ignore-case`/`--float-tol`, `--delimiter`, `query --also`, and `--select` exclusions/wildcards.
- `tests/test_limits.py` includes `check` in the subcommand `--help` sweep and allows `fnmatch` in the stdlib import check.
- `SKILL.md` `Translator` guidance now specifies a four-part response pattern: overview & scope -> key findings & anomalies -> supporting counts/evidence -> recommended next step.
- Tests added: `tests/test_check.py` (rules files, shorthands, JSON rules, exit codes, redacted/suppressed examples, XLSX sheets, `unique` memory budget), delimiter overrides in `tests/test_formats.py`, and `--also` JOINs/budgets plus `--select` patterns in `tests/test_query.py`; `tests/test_pii.py` (validators, masking, exit codes), `tests/test_profile.py` (IQR/extreme outliers, `mostly_numeric`), and `tests/test_diff.py` (`--ignore-columns` globs, numeric/categorical PSI, `--fail-on-drift` exit codes).

### Fixed
- `check` rules that name a column absent from the input are rejected with `invalid_rule` (exit `2`, `ok:false`) instead of being reported as failed rows (exit `1`). The message lists the available columns (truncated after 20) so a mistyped name can be corrected from the error alone; `required_columns` keeps its own missing-column verdict and still exits `1`. Column existence is checked once the input's columns are known — after the header for CSV/TSV/XLSX/SQLite/Parquet, after the scan for JSONL/JSON — and covers both `--rules` files and repeatable `--rule` specs. Docs (`SKILL.md`, READMEs, `references/COMMANDS.md`, `references/PROFILE_QUERY.md`) and `tests/test_check.py` updated.
- `logs` grouped the same message into separate clusters depending on whether a traceback followed it, because the signature mixed the first and last event lines. The signature is now the normalized first line (a header-less stack keys on its terminal exception line), and a merged group upgrades its `sample` to the first stacked occurrence.
- The `--max-chars` fallback envelope dropped `skill` and, for errors, the `error.message`; halving also truncated the `error` object itself. The fallback now keeps `ok`/`skill`/`command` plus `error.code`/`error.message` (trimmed to the budget) and leaves `error` out of the shrink candidates. `tests/test_limits.py` covers both shapes.

## v0.1.0 (2026-12-09)

### Added
- `profile`, `query`, `sample`, `logs`, `doctor`; offline stdlib-only CLI, read-only safety, bounded/redacted output, and unittest suite.
- `diff <left> <right>` command to compare two local datasets (CSV/TSV/JSONL/JSON/SQLite). Reports row counts/delta, `row_counts_exact`, columns added/removed, type changes, null-rate changes, and optional key-based `keys_added`/`keys_removed`/`rows_changed` with bounded redacted cell previews. `rows_changed[].changed_columns` is capped at 20 names with `changed_columns_truncated`.
- `query --engine auto|sqlite|duckdb` (default `auto`). `auto` keeps stdlib SQLite execution for existing tabular/SQLite inputs with no duckdb import. `.parquet` can be queried via duckdb when selected/auto; duckdb is imported only inside a helper. Missing duckdb returns `optional_dependency_missing` with guidance (no auto-install). DuckDB queries are interrupted after about 5 seconds, require UTF-8 CSV/TSV, and attach compressed SQLite via a temporary snapshot.
- Convenience query upgrades: `--agg count_distinct:col` (alias `count_distinct_col`) and case-insensitive substring filters `--where col~text` / `--where col!~text`, with `%`, `_` and `\` matched literally.
- `logs --also PATH` (repeatable) scans rotated `.log`/`.txt`/`.gz` shards in order under one shared `--max-scan-rows` cap; `extra_paths` is included only when shards are appended.
- `profile` fields `is_unique`, `duplicate_count`, `stddev`, `p25`, `p75`, `p99` and `string_length`; anomalies `constant_value`, `leading_zero_numeric`, `leading_trailing_whitespace`.
- UTF-16 BOM (LE/BE) text decoding and Parquet input support for `profile`/`sample`/`diff`/`query` when optional `duckdb` is installed.
- Diff/engine tests, including mocked duckdb available/missing paths.

### Changed
- Renamed the project from `easy-datakit` to `easy-datacheck` (skill name, CLI script, docs, package metadata, and repository URL).
- Packaging no longer installs a generic top-level `scripts` package: the `easy-datacheck` console script maps to `easy_datacheck.cli:main` via `[tool.setuptools.package-dir]`, while `scripts/easy-datacheck.py` and the test suite stay unchanged.
- Docs updated for `diff` and query engine/parquet behavior (`SKILL.md`, READMEs, command references).
- Docs updated for UTF-16 BOM/Parquet inputs, new profile fields/anomalies, `count_distinct`/`~`/`!~` filters, DuckDB timeout/encoding behavior, `changed_columns_truncated`, JSON/Go-CLF log parsing, and `--also` shard scanning (`SKILL.md`, READMEs, command references).

### Fixed
- Python 3.9 compatibility: normalize ISO fractional seconds to 6 digits before `datetime.fromisoformat`, catch `sqlite3.Warning` alongside `sqlite3.Error`, and run Python 3.9 Linux CI on `ubuntu-24.04`.
