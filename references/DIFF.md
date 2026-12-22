# diff reference

See [COMMANDS.md](COMMANDS.md) for the common interface, formats, limits and [ERRORS.md](ERRORS.md) for error codes. Examples run from the skill directory.

```powershell
python -B scripts/easy-datacheck.py diff old.csv new.csv --json
python -B scripts/easy-datacheck.py diff old.db new.db --table-left orders --table-right orders --key id --limit 20 --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --key id --ignore-columns "updated_at,*_ts" --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --drift --fail-on-drift moderate --json
```

Compares two local datasets (CSV/TSV/JSONL/JSON/SQLite/DB/XLSX/Parquet; `.gz` supported by normal source rules, including `.sqlite.gz` and `.parquet.gz`). SQLite inputs require `--table-left`/`--table-right` when a DB has multiple tables/views; these options are rejected for non-SQLite sides. XLSX inputs accept `--sheet-left`/`--sheet-right`, rejected for non-XLSX sides. Parquet inputs require the optional `duckdb` package. `--delimiter-left`/`--delimiter-right` set per-side CSV/TSV separators.

Output: `left`, `right`, `left_rows`, `right_rows`, `row_count_delta`, `row_counts_exact`, `truncated`, `columns_added`, `columns_removed`, `type_changes` (`[{column,left_type,right_type}]`), `null_rate_changes` (`[{column,left_null_rate,right_null_rate,delta}]`). With `--key <col>` the output adds `key_column`, `key_store` (`memory` until the 64 MiB budget is exceeded, then `disk` with rows spilled to a temporary SQLite file that is deleted afterwards), counts and redacted previews for keys added, keys removed and rows changed. `--limit` bounds the previews, not the counts. Each `rows_changed` entry lists at most 20 column names in `changed_columns`; `changed_columns_truncated:true` means more columns differ than shown.

Keys use the source value and type, without type inference: CSV text `001` and `1` are distinct, and JSON text `"1"` does not match JSON number `1`. `--trim`, `--ignore-case` and `--float-tol` affect non-key values only. Missing keys (null, blank text, or non-finite numbers) and keys duplicated on either side are excluded from the keyed counts. Inspect `missing_key_rows_left`/`missing_key_rows_right`, `duplicate_key_rows_left`/`duplicate_key_rows_right` and `key_comparison_complete`; `--require-complete` rejects incomplete keyed comparisons. Align the key types before comparing files stored in different formats.

Flags: `--max-scan-rows` (default 100000), `--limit`, `--max-chars`, `--cell-chars`, `--json`. `--trim` ignores leading/trailing whitespace, `--ignore-case` compares strings case-insensitively, and `--float-tol X` treats numeric values within the absolute tolerance as unchanged when `--key` is used. Scans are bounded; when truncated, counts/rates are scan-scope and `row_counts_exact` is false. Read-only; no source mutation.

For larger keyed comparisons, raise `--max-scan-rows` to cover both inputs, use `--require-complete` to reject coverage gaps, and allow free space in the system temporary directory for the SQLite store. See [wide and million-row CSV measurements](BENCHMARKS.md#wide-and-million-row-csv-stress-tests) for example workloads, not capacity limits.

`--strict-privacy` keeps comparison counts, schema and drift statistics, leaves the key/row preview lists empty and omits category labels. The keyed temporary SQLite store writes per-comparison keyed digests and no raw key, cell or category previews. It is incompatible with `--float-tol`, which needs exact numbers for later comparisons. Paths and column names remain visible; compressed SQLite and Parquet inputs use the reader's temporary snapshot.

`--ignore-columns` takes comma-separated exact column names and/or `fnmatch` glob patterns (for example `updated_at,*_ts`). Matches are removed from keyed `rows_changed` comparisons and from drift calculations, and the result adds `ignored_columns`.

`--drift` (implied by `--fail-on-drift`) computes the Population Stability Index across common, non-ignored columns using `epsilon = 1e-6`:

- Numeric columns use up to 10 baseline quantile edges and retain up to 4,096 values per side in seeded reservoir samples. Fewer than two distinct edges fall back to categorical comparison; sampling above the cap is approximate.
- Categorical frequencies are counted exactly for up to 256 distinct values across the two sides. Above that, both sides count every observation into the same 256 deterministic hash buckets. Reordering identical rows does not change categorical PSI. Collisions may hide category-level changes, so bucketed results are approximate and omit `new_categories`/`removed_categories`. Secret-named columns never report category values.

`distribution_drift` lists positive PSI entries in descending order, each with `column`, `kind`, `psi`, `severity`, `left_sample_size`/`right_sample_size`, `sample_adequate`, `min_sample_rows`, and `approximate`. The top-level `drift_approximate` also reports approximation when no positive PSI is returned. Fewer than 100 observations on either side cannot escalate a column's severity. `drift_sample_insufficient` reports insufficient coverage even if the computed PSI is zero or no column is comparable. Overall severity escalates only on adequate samples (`>= 0.1` is `moderate`, `>= 0.25` is `major`), and `drift_detected` is true only for those two severities. `--fail-on-drift any|moderate|major` exits `1` at or above the threshold (`any` and `moderate` are equivalent); add `--require-complete` to also reject insufficient or approximate drift.
