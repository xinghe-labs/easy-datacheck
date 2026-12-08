# Changelog

## v0.1.0 (Unreleased)

### Added
- `profile`, `query`, `sample`, `logs`, `doctor`; offline stdlib-only CLI, read-only safety, bounded/redacted output, and unittest suite.
- `diff <left> <right>` command to compare two local datasets (CSV/TSV/JSONL/JSON/SQLite). Reports row counts/delta, `row_counts_exact`, columns added/removed, type changes, null-rate changes, and optional key-based `keys_added`/`keys_removed`/`rows_changed` with bounded redacted cell previews.
- `query --engine auto|sqlite|duckdb` (default `auto`). `auto` keeps stdlib SQLite execution for existing tabular/SQLite inputs with no duckdb import. `.parquet` can be queried via duckdb when selected/auto; duckdb is imported only inside a helper. Missing duckdb returns `optional_dependency_missing` with guidance (no auto-install).
- Diff/engine tests, including mocked duckdb available/missing paths.

### Changed
- Docs updated for `diff` and query engine/parquet behavior (`SKILL.md`, READMEs, command references).
