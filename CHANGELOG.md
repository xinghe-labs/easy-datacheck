# Changelog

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
