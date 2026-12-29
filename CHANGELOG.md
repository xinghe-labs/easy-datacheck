# Changelog

## v0.2.5 (2026-12-29)

### Added

- `.github/workflows/release.yml` automates publishing: pushing a `v*` tag verifies that the tag matches `pyproject.toml`, builds the wheel and source distribution, runs `tests/release_smoke.py` on the built files, writes `SHA256SUMS.txt`, and creates the GitHub Release with all three assets attached.

## v0.2.4 (2026-12-22)

### Fixed

- `profile <log> --strict-privacy` no longer silently ignores the flag: each group's `signature`, `sample` and `root_cause` and the `first_error` text become `[STRICT_PRIVACY]` while counts, severities, `sample_truncated` and timestamps remain, and the result adds `strict_privacy: true`.
- Corrupt `.xlsx.gz` deflate streams and XLSX ZIP entry names that are not valid UTF-8 now return structured `invalid_xlsx` errors instead of `internal_error` or `encoding_error`; the ZIP reader catches `zlib.error` and `ValueError` during archive construction and entry reads.
- A DuckDB multi-source secondary SQLite input with no tables/views now reports "has no tables/views" instead of "has multiple tables/views".

### Added

- Regression tests for the last two uncovered lines of `scripts/lib`: the outer XLSX XML/`ValueError` handler (reached by a worksheet entry whose local header name carries the UTF-8 flag with invalid bytes) and the DuckDB multi-source unknown primary `--table` error. `scripts/lib` line coverage reaches 100%.
- Tests for corrupt XLSX entry names and gzip streams, log-profile strict privacy, and the documented `allowed` string matching.

### Changed

- `references/CHECK.md` documents that `allowed` compares strings after trimming and case-insensitively and matches numeric equivalents (`1` and `1.0`); `references/PROFILE.md`, `references/ERRORS.md`, `SKILL.md` and both READMEs describe the log-profile strict-privacy placeholders and the updated XLSX/`table_required` wording.

## v0.2.3 (2026-12-22)

### Added

- Regression tests for previously untested branches: rule-spec validation and propose warnings, SQL tokenizer and convenience-query limits, input-reader and XLSX error paths, log normalization and clustering edges, PII masking fallbacks, drift numeric parsing, and CLI argument and broken-pipe handling.

### Fixed

- Output written to a closed pipe (`easy-datacheck doctor --json | head -c 0`) now exits 0 quietly instead of raising `OSError` (`EINVAL` on Windows) or printing an interpreter-shutdown "Exception ignored" message; unrelated write errors such as a full disk still propagate.
- `check --rule` specs starting with `[` are parsed as JSON and rejected with "A JSON --rule must be an object." instead of being misread as a shorthand check name.

### Changed

- `tests/conftest.py` lets pytest collect and run the unittest suite alongside `python -B -m unittest discover -s tests`; a version test keeps `pyproject.toml`, `scripts/lib/cli.py` and the top `CHANGELOG.md` heading in sync.
- The CI `optional-duckdb` job now runs on macOS as well as Ubuntu and Windows.

## v0.2.2 (2026-12-22)

### Fixed

- DuckDB results containing dates, timestamps, times, intervals, decimals, UUIDs or other non-JSON scalars now serialize to ISO/text strings instead of crashing the JSON writer; lossless scalar normalization and BLOB hex encoding no longer set `output_truncated`, while clipping a decimal, interval, byte string or other object to `--cell-chars` does. Duplicate DuckDB output column names get the same `_2`, `_3`, ... suffixes as SQLite results.
- DuckDB SQL validation now tokenizes SQL (nested comments, quoted identifiers in double quotes or backticks, `E'...'` and dollar-quoted strings). It rejects replacement scans in `FROM`/`JOIN` and comma-joined table positions, file-like quoted names (`FROM "secret.csv"`, ``FROM `secret.csv` ``), quoted or schema-qualified function names, `json_execute_serialized_sql`/`json_serialize_sql` and all `read_*`/`parquet_*`/`sqlite_*`/`duckdb_*`/`pragma_*`/`*_scan` helpers, and `EXPLAIN ANALYZE` (which executes its statement). Ordinary functions such as `replace()`, columns named `set`, `load` or `call`, and `trim(... FROM ...)` remain legal. DuckDB extension auto-install and auto-load are disabled, and after views are created DuckDB is locked with `allowed_paths` plus `enable_external_access=false` to the exact input files (and SQLite sidecars), so other local files stay unreadable; older DuckDB builds without those settings get the static checks only. `--engine duckdb` on SQLite reports `optional_dependency_missing` when the local `sqlite` extension is absent.
- `query --also` on the DuckDB engine extracts snapshots before opening the connection and closes DuckDB first, fixing Windows `WinError 267` failures and leaked `easy-datacheck-*` temporary directories when a secondary SQLite source was compressed. Secondary SQLite inputs with several tables now raise a `table_required` message naming the `data_N` mount.
- DuckDB mode names duplicate CSV/TSV headers like the SQLite loader (`a`, `a_2`, ...), so `--select`, filters and aggregates resolve the same columns in both engines. A multi-table SQLite primary accepts raw `--sql` over the attached `srcdb` schema without `--table`; the `data` view is created only for `--table` or a single table.
- `.parquet.gz` works for `profile`, `sample`, `diff`, `check` and `query` by extracting a bounded temporary snapshot; Parquet read failures become structured `input_error` results instead of tracebacks.
- SQLite table scans no longer inherit the 5-second query deadline: `profile --table`, `check`, `pii`, `diff` and `sample` on large SQLite files run to completion, while `query` and SQLite schema counts keep the deadline. The SQLite cursor is closed before its `.sqlite.gz` snapshot is removed, fixing Windows early-abort `WinError 267` failures and leaked temporary directories.
- `check --propose` uses exact typed numeric bounds (integers above 2^53 keep every digit) and untruncated frequent values for `allowed`; `allowed` is omitted with a warning when a value exceeds `--cell-chars`, and columns whose names exceed `--cell-chars` are skipped with a warning so proposed rules round-trip through `check`. Rules-file size is checked before reading, and the unknown-column message always keeps its `Available columns:` list within the 200-character cell budget.
- `logs` keeps a bare `Error: ...` stack line inside an open ERROR/FATAL event instead of splitting it, while an `Error:` line after a WARN/INFO stack or a Go `fatal error:` line starts a new event. Oversized lines are counted and never create synthetic `UNKNOWN` events; an oversized header leaves the previous event intact and its continuation lines are skipped, while an oversized continuation marks the interrupted event `sample_truncated`. Slash dates with a `T` separator (`2026/12/09T12:00:00`) parse correctly.
- Query convenience filters, ordering and numeric aggregates on columns holding integers outside signed 64-bit range compare them numerically (as REAL) instead of lexicographically; storage stays exact TEXT.
- `Authorization: Bearer ...` redacts to one `Authorization: [REDACTED]` instead of `[REDACTED] [REDACTED]`. Bracketed or quoted forms such as `Authorization: [Bearer ...]`, `(Bearer ...)`, `map[Authorization:[Bearer ...]]` and `authorization: map[Bearer ...]` redact as one value, enclosing quotes/brackets are preserved, unquoted values containing parentheses or brackets (`password=abc(def)`) are consumed fully, and standalone `Bearer` tokens with brackets or parentheses are fully redacted.
- Unexpected exception types and serialization failures now produce structured `internal_error`/`output_error` JSON (exit 2) rather than a traceback; operator interrupts stay JSON with exit 130.

### Changed

- `--table` is rejected (`invalid_arguments`) for non-SQLite inputs and `--sheet` for non-XLSX inputs; `query` still accepts `--table data` for file inputs. `--limit` is rejected by `check`, `pii`, `sample` and `doctor`; `logs --format` accepts only `log`.
- Reference docs split by task (`PROFILE.md`, `QUERY.md`, `DIFF.md`, `CHECK.md`, `PII.md`, `ERRORS.md`, `LIMITS.md`, `ARCHITECTURE.md`, `EVALUATION_RESULTS.md`) so each stays within the skill token budget; `SKILL.md` description fits the 120-token discovery budget, and its body states the Operator/Translator/Record Keeper execution contract plus copy-pasteable Bash and PowerShell `SKILL_DIR` discovery probes (also linked from `references/COMMANDS.md`). `EVALUATION_RESULTS.md` notes that the Codex 8/8 runs were manual observations without stored recordings; `BENCHMARKS.md` clarifies which tree each table measured.
- DuckDB integration checks moved to `tests/test_duckdb_integration.py` (discovered by unittest, skipped when `duckdb` is absent) with `tests/duckdb_integration.py` kept as a runner; CI runs them with pinned `duckdb==2.0.1` and a prepared `sqlite` extension on Ubuntu and Windows. The CI matrix restores `macos-latest` (arm64) and `ubuntu-latest`. Regression tests now cover the remaining public error codes (`ambiguous_columns`, `column_required`, `empty_input`, `invalid_filter`, `invalid_identifier`, `invalid_order`) and the `--fail-on-drift moderate` threshold.

## v0.2.1 (2026-12-17)

- Mark a buffered log event's sample as potentially incomplete when the physical-line cap is reached inside the event.
- Speed up keyed diffs by serializing each preview once and skipping unchanged matches before decoding their previews. Preserve literal keys, counts and privacy behavior.
- Shorten the Agent Skill entry point; add blind Agent scenarios, a transcript auditor, and reproducible time and memory benchmarks.
- Retain the smoke-tested wheel and source archive from the cross-platform CI run. Document direct downloads and offline installation in both READMEs.

## v0.2.0 (2026-12-17)

### Added

- `unique_raw:col` preserves identifier spelling and source types like `diff --key`; `unique` keeps its original normalized behavior.
- `diff --strict-privacy` removes key, row and category previews while preserving counts; keyed spill uses per-run digests without raw cell values.
- Source distributions include the standalone skill and references. CI builds both archives and smoke-tests an offline wheel install and the standalone entrypoint on the full OS matrix.
- `--require-complete` on `check`, `pii`, and `diff` rejects incomplete scans or comparisons with exit `1` and identifies the reason in `coverage_issues`.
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
- `pii` recognizes compact E.164 numbers (`+8613700138000`) in any column, and a phone-named column (`phone`, `mobile`, `telephone`, ...) also catches the bare country-code form (`8613700138000`) that spreadsheets store as an integer; the same digits in an `order_id` column stay unreported.
- `diff --ignore-columns` accepts comma-separated exact names or `fnmatch` glob patterns (for example `updated_at,*_ts`) and excludes matches from keyed row-change comparisons and `distribution_drift`, reporting `ignored_columns`.
- `diff --drift` computes PSI (`epsilon = 1e-6`) on common columns: numeric columns use up to 10 quantile bin edges from a deterministic 4,096-value left reservoir, categorical columns compare probability distributions over the category union, and results add `drift_severity`, `drift_detected` and `distribution_drift` (sorted by `-psi`, with bounded `new_categories`/`removed_categories`; secret-named columns set `categories_redacted: true` and omit category labels, and above 256 categories both sides use shared hash buckets). `diff --fail-on-drift any|moderate|major` implies `--drift` and exits `1` at or above the threshold.
- `profile` numeric results add `outliers` (`iqr_1_5_count`, `extreme_3_0_count`, `sample_size`) when the IQR is positive, and mixed columns whose non-null values are at least 90% numeric gain the `mostly_numeric` anomaly.
- `check` results include `data_integrity` (`malformed_rows`, `complete`, `passed`, `strict`, `truncated`), and `check --strict-malformed` exits `1` when the reader skipped malformed rows instead of silently passing a broken file.

### Changed
- `check` no longer rejects a rule whose column was never observed when `--max-scan-rows` stopped the scan early: a large JSONL/JSON input whose keys appear after the cap used to fail with `invalid_rule` (exit 2) even though the column may exist, and now reports `unverified_columns` plus a `warnings` entry and fails that rule as a data violation (exit 1). A complete scan still rejects a missing column with exit 2 and the available-column list.
- `diff --key` no longer fails with `resource_limit` at 64 MiB: keyed rows spill from memory to a temporary SQLite file that is removed when the diff finishes. `key_store` reports `memory` or `disk`; both backends use the same literal-key and duplicate-exclusion rules.
- `check --propose` no longer proposes rules the sample cannot support: `unique` is limited to key-shaped column names (`id`, `order_id`, `uuid`, `key`, `code`, ...) and skipped columns are listed in `warnings`, while a scan truncated by `--max-scan-rows` omits `min`/`max`/`allowed` (unseen rows fall outside the sample). Results add `inference` (`sampled_rows`, `sample_complete`, `bounds_from_sample`, `unique_requires_identifier_name`) and `warnings`.
- `diff --drift` no longer escalates severity on tiny samples: a column whose smaller side has fewer than 100 non-null values keeps its PSI but reports `severity: "insufficient_sample"` with `sample_adequate: false` and `min_sample_rows`, the overall `drift_severity` becomes `insufficient_sample` when nothing adequate escalated, `drift_detected` is true only for moderate/major, and results add `drift_sample_insufficient`. Three-row fixtures that previously produced PSI 8.477 / `major` now stay below `--fail-on-drift`.
- `profile` counts distinct/frequent values without hashing every cell: short scalars use exact tuple keys and only long cells are digested, and the Space-Saving eviction picks the least frequent value from a heap instead of scanning all 256 slots per new value. A 100k x 4 CSV now profiles in ~2.7s instead of ~8.5s; `distinct_count`, `top_values` and `max_count_error` keep their semantics (`-0.0`/`0.0` and repeated `NaN` count as one value).
- Docs updated for all Milestone 1–3 features (`SKILL.md`, READMEs, `references/*.md`): `logs -`/status levels/`first_error`/`root_cause`/`--trace`, `check --propose`, `--version`, `diff --trim`/`--ignore-case`/`--float-tol`, `--delimiter`, `query --also`, and `--select` exclusions/wildcards.
- `tests/test_limits.py` includes `check` in the subcommand `--help` sweep and allows `fnmatch` in the stdlib import check.
- `SKILL.md` `Translator` guidance now specifies a four-part response pattern: overview & scope -> key findings & anomalies -> supporting counts/evidence -> recommended next step.
- Tests added: `tests/test_check.py` (rules files, shorthands, JSON rules, exit codes, redacted/suppressed examples, XLSX sheets, `unique` memory budget), delimiter overrides in `tests/test_formats.py`, and `--also` JOINs/budgets plus `--select` patterns in `tests/test_query.py`; `tests/test_pii.py` (validators, masking, exit codes), `tests/test_profile.py` (IQR/extreme outliers, `mostly_numeric`), and `tests/test_diff.py` (`--ignore-columns` globs, numeric/categorical PSI, `--fail-on-drift` exit codes).

### Fixed
- Capped JSON/JSONL checks fail every rule for an unverified column, including rules that skip null values. Columns seen only in the lookahead row do not count as scanned evidence.
- Non-empty XLSX cells outside the header width count toward `cells_truncated`, so `--require-complete` rejects the omitted data.
- Minimal JSON preserves `passed`, `has_pii`, `drift_detected`, coverage status/reasons and exact error codes; output uses one LF on every platform.
- `diff --key` preserves text and value types, redacts credential key previews, excludes duplicate or missing keys instead of guessing a match, and counts additions/removals without retaining every key preview in memory.
- Categorical drift switches from exact counts to shared deterministic hash buckets above 256 categories. Identical data no longer drifts merely because its rows were reordered; approximate or insufficient results are flagged even when PSI is zero.
- XLSX rows containing only error cells still reach validation after the header. `check` preserves reader warnings and `--strict-malformed` rejects spreadsheet errors even if individual rules pass.
- `pii` recognizes common simplified and traditional Chinese headers; the bare country-code phone heuristic applies only to phone columns, and oversized log lines are reported as coverage gaps.
- `pii` column-name heuristics missed qualified names, so a masked or empty `user_email`, `customer_phone_primary`, `billing_address`, `address_line_1`, `passport_no` or `phone_2` column was not flagged. A small prefix/suffix vocabulary (`user`, `customer`, `contact`, `billing`, `primary`, `line`, `no`, ...) is stripped before the lookup, while names that merely contain a PII token (`email_verified`, `customer_id`, `company_name`) stay unflagged.
- XLSX cells holding a spreadsheet error (`#DIV/0!`, `#N/A`) were silently read as null, so an export with broken formulas looked like ordinary missing data. They are still null, but now counted in `error_cells` and reported in `warnings`.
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
