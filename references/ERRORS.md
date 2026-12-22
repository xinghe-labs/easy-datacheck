# Errors, exit codes and troubleshooting

Every failure prints one UTF-8 JSON envelope on stdout (diagnostics on stderr) with `ok:false`, `skill`, `command` and `error.code`/`error.message`; messages are always redacted, including with `logs --no-redact`. See [COMMANDS.md](COMMANDS.md) for the common interface.

```json
{"ok":false,"skill":"easy-datacheck","command":"query","error":{"code":"unsafe_sql","message":"Only SELECT, WITH ... SELECT, and EXPLAIN QUERY PLAN are allowed."},"output_truncated":false}
```

## Exit codes

| Exit | Meaning |
| --- | --- |
| `0` | Success (and `check` passed, or `pii`/`diff` gates not triggered) |
| `1` | Completed validation with findings or incomplete coverage: `ok:true` on stdout, empty stderr. `check` rule failure, `pii --fail-on-pii`, `diff --fail-on-drift`, or `--require-complete` coverage failure |
| `2` | Tool, input, argument, SQL or safety error (`ok:false`) |
| `130` | Interrupted by the operator (`error.code: interrupted`) |

## Error codes

| Code | Typical cause and next step |
| --- | --- |
| `invalid_arguments` | Bad flag value or inapplicable option (`--table` on non-SQLite, `--sheet` on non-XLSX, `--limit` on `check`/`pii`/`sample`/`doctor`, `--format` on `logs` other than `log`, multi-character `--delimiter`). Inspect `<command> --help`. |
| `conflicting_options` | Incompatible flags: `--sql` with convenience flags, `--propose` with `--rules`/`--rule`, `--also` without `--sql`, `--strict-privacy` with `--float-tol`. |
| `file_not_found` | Input or rules file is missing/unreadable. Check path and working directory. |
| `unsupported_format` | Extension is not recognized. Supported: CSV, TSV, JSONL/NDJSON, JSON, SQLite/DB, LOG/TXT, Parquet, XLSX and `.gz` variants. |
| `unsupported_operation` | The chosen command/engine cannot read this format (for example XLSX in DuckDB mode, `logs` on non-log input, `--also` with non-log shards). Use `--engine sqlite` or a supported input. |
| `encoding_error` | Input is not UTF-8, UTF-16 (with BOM) or GB18030/GBK, or DuckDB received a non-UTF-8 CSV/TSV/JSON/JSONL. Transcode the file or use `--engine sqlite`. |
| `invalid_json` | Malformed JSON document/record. Repair the file or use valid JSONL records. |
| `invalid_xlsx` | Corrupt workbook ZIP, gzip stream, entry name or XML, or an entry over the 64 MiB cap. Re-export the workbook. |
| `invalid_rule` | Bad `--rule` shorthand/object or rules file (syntax, regex, threshold, unknown column). Syntax is checked before any row is read; unknown columns list the available columns. |
| `unknown_column` | `--select`/`--where`/`--agg`/`--order-by`/`--col` names a missing column or unmatched glob. |
| `invalid_query` | `--select` excluded every column, or `--select`/`--group-by`/`--agg` combination is inconsistent. |
| `invalid_filter` | `--where` syntax is wrong or a NULL comparison uses an operator other than `=`/`!=`. |
| `invalid_aggregate` | Unknown `--agg` function; use `count`, `sum:col`, `avg:col`, `min:col`, `max:col`, `count:col`, `count_distinct:col`. |
| `invalid_order` | `--order-by` direction is not `asc`/`desc`. |
| `invalid_identifier` | Empty column/table name or a name containing NUL. |
| `column_required` | `sample --mode stratified` without `--col`. |
| `empty_input` | Query input has no columns. |
| `ambiguous_columns` | SQLite import saw column names that collide ignoring ASCII case (JSON/CSV). |
| `unknown_table` | `--table` names a missing SQLite table/view; file inputs only accept `data`. |
| `table_required` | SQLite database has zero or multiple tables/views and no `--table`; `query --also` secondary SQLite source does not have exactly one table/view. Run `profile` to list them. |
| `unknown_sheet` | XLSX worksheet name does not exist; inspect `sheets` in a `profile` result. |
| `invalid_time` | `--since`/`--until` is not ISO, or `--since` is after `--until`. |
| `invalid_regex` | `--grep` is not a valid Python regular expression. |
| `invalid_level` | Unknown severity in `--level`; use TRACE, DEBUG, INFO, WARN, ERROR, FATAL, UNKNOWN. |
| `unsafe_sql` | Statement is not a single read-only SELECT/WITH/EXPLAIN, uses `EXPLAIN ANALYZE`, or attempts blocked file/extension access (SQLite authorizer or DuckDB SQL guard and input-file lock). |
| `sql_error` | The engine rejected the SQL or could not read the input (syntax, unknown table, bad Parquet). Fix the query or file. |
| `query_timeout` | SQLite or DuckDB query exceeded the ~5-second limit. Narrow the query or use an indexed SQLite table. |
| `optional_dependency_missing` | Parquet/`--engine duckdb` needs the optional `duckdb` package, or the local DuckDB `sqlite` extension is missing. Install in an authorized environment or use `--engine sqlite`. |
| `resource_limit` | A hard boundary was hit (rows, bytes, columns, rules file, SQL length, snapshot size). Reduce input, lower `--max-scan-rows`, or use SQLite. |
| `input_error` | Generic read failure: I/O error, corrupted Parquet/reader failure, or a low-level OS/SQLite/CSV error. |
| `internal_error` | Unexpected exception; reported as structured JSON with exit 2 rather than a traceback. |
| `output_error` | The result could not be serialized; reported as structured JSON with exit 2. |
| `interrupted` | Operator interrupt (exit 130). |

## Complete results for automation

Add `--require-complete` to `check`, `pii`, or `diff` to reject an incomplete result with exit `1`, `ok:true`, and no stderr. `coverage_complete` and `coverage_issues` distinguish a coverage failure from a finding. The flag checks for `scan_truncated`, `malformed_rows`, `cells_truncated`, `error_cells`, or `oversized_lines`. `diff --key` also checks `duplicate_keys` and `missing_keys`; when drift is requested, `diff` also checks `drift_insufficient_sample` and `drift_approximate`. For a rule check, a coverage failure sets `passed:false` without changing the individual rule verdicts.

`--require-complete` does not replace `--fail-on-pii` or `--fail-on-drift`; combine them to require both complete coverage and a passing verdict. An exit `0` from a PII scan means no enabled detector or column heuristic triggered, not that the dataset is anonymous. A bounded output preview (`output_truncated`, `findings_truncated`, `--limit`) is separate from scan coverage. Non-empty XLSX cells beyond the first non-empty row's header width are omitted and counted in `cells_truncated`; extend the header to cover those cells before re-running.

At the minimum output budget, the CLI retains `ok`, the exact `error.code` on errors, and the verdicts present for the selected operation: `passed`, `has_pii`, `drift_detected` and `coverage_complete`/`coverage_issues`. These are not shortened by `--cell-chars`. `drift_severity`, `key_comparison_complete` and envelope metadata may be omitted if they cannot fit. Use the process exit status to determine whether the chosen gate (including its severity threshold) failed.

## Quick checks

- Wrong or missing `error.code` for an expected flag: run `python -B scripts/easy-datacheck.py <command> --help` and compare with [COMMANDS.md](COMMANDS.md).
- `logs` rejects non-log input: `logs` reads `.log`/`.txt` (optionally `.gz`) or stdin `-`; `--format` accepts only `log`.
- `query --also` requires `--sql`; `--table` applies only to the primary SQLite input.
- For whole-file verdicts on capped scans, pair `--max-scan-rows N` with `--require-complete` and report `coverage_issues`.
