# profile reference

See [COMMANDS.md](COMMANDS.md) for the common interface, formats and encoding, and [ERRORS.md](ERRORS.md) for error codes. Examples run from the skill directory.

```powershell
python -B scripts/easy-datacheck.py profile sales.csv --max-scan-rows 100000 --top-k 5 --json
python -B scripts/easy-datacheck.py profile app.db --table requests --limit 20 --json
python -B scripts/easy-datacheck.py profile orders.xlsx --sheet Orders --strict-privacy --json
python -B scripts/easy-datacheck.py profile app.log.gz --json
```

`--max-scan-rows` defaults to 100000 (1–10000000); `--top-k` defaults to 5 (1–100). `--table` profiles that SQLite table/view in addition to listing schema and is rejected for non-SQLite inputs. `--sheet` selects an XLSX worksheet (default: first worksheet) and is rejected for non-XLSX inputs. `--strict-privacy` replaces frequent values and numeric ranges with placeholders while keeping counts. `--delimiter` overrides the CSV/TSV separator (one character, `tab` or `\t`). SQLite schema listings are capped by `--limit`. Tabular paths can be CSV/TSV/JSONL/JSON/XLSX, `.parquet` or compressed `.gz` variants; Parquet (including `.parquet.gz`) requires optional `duckdb`.

Tabular results include `column_names`, `columns`, `scanned_rows`, `row_count`, `row_count_is_exact` and `truncated` (XLSX results also include the selected `sheet`, available `sheets` and `error_cells`, the count of spreadsheet error cells read as null). When another valid row exists beyond the scan cap, `row_count` is null and `truncated` is true; at most one valid row of lookahead is used. Malformed counts are for the consumed prefix. Rows beyond the cap do not contribute statistics. An exact count means valid rows; malformed rows are reported separately.

Column results include:

- `type`: int, float, bool, datetime, null, string, or mixed. Integers plus floats widen to float; nulls are excluded from type inference. String values are trimmed only for inference; original samples remain available. Empty text, null, none, n/a and nan (case-insensitive) are null. True/false are booleans. ISO dates/datetimes (`YYYY-MM-DD`, optionally with a `T` or space time part and zone) are datetime; slash dates such as `2026/12/09` stay strings in profile inference (log timestamp parsing accepts them; see [SAMPLE_LOGS.md](SAMPLE_LOGS.md)). Numeric identifiers such as `001` infer as numbers; use samples to inspect their original spelling.
- `type_counts`, `null_count`, `null_rate`; high-null anomaly at >= 50%, mixed-types anomaly when incompatible non-null kinds coexist. Top-level anomalies flag malformed rows.
- `distinct_count` counts non-null typed values, capped at 2048. `distinct_capped:true` means a lower bound, not an exact cardinality. `is_unique` is true only when every non-null value is distinct (null when capped or all-null); `duplicate_count` is the non-null surplus over distinct values (null when capped).
- `top_values` shows value/count/max_count_error. Up to 256 frequency candidates are kept using Space-Saving replacement. `top_values_approximate:true` means counts can overestimate; true counts lie between `count-max_count_error` and `count` for each retained candidate. Display values are capped at 200 characters internally.
- `bottom_values` lists the least frequent retained values (ascending count, up to `--top-k`). `bottom_values_exact` is false when the frequency summary is approximate; use it only as an estimate in that case.
- `top_shapes` shows up to min(`--top-k`, 5) structural masks for string/datetime values: uppercase letters become `A`, lowercase `a`, digits `9`, other ASCII is preserved, and the mask is capped at 40 characters. Shapes summarize format without exposing full values.
- `suggested_role` is a deterministic hint: `empty`, `boolean`, `temporal`, `identifier`, `metric`, `dimension`, `text` or `mixed`. It is a heuristic, not a constraint.
- `numeric` contains count, min, max, mean, `stddev`, median, `p25`, `p75`, `p95` and `p99` for numeric values only, plus `zero_count` and `negative_count`. Min/max/mean/stddev use all scanned numeric values (floating-point arithmetic; integers above 2^53 are only approximately represented here). Quantiles use a deterministic reservoir of 4096 values; `quantiles_approximate` and `quantile_sample_size` disclose this. Boolean values do not contribute numeric statistics. With at least 4 numeric samples and `p75 > p25`, `numeric.outliers` adds `iqr_1_5_count` (values outside `p25 - 1.5*IQR` / `p75 + 1.5*IQR`), `extreme_3_0_count` (outside `3*IQR`) and `sample_size`; it is omitted when the IQR is zero. `check --propose` uses exact typed bounds instead of these display floats.
- `string_length` (`min`/`max`) describes observed string lengths; for secret-named columns it is `{"redacted": true}`.
- `anomalies` flags include `constant_value` (single distinct non-null value), `leading_zero_numeric` (numeric-looking text with a leading zero), `leading_trailing_whitespace` (raw value differs from its trimmed form) and `mostly_numeric` (a mixed-type column whose non-null values are at least 90% int/float).
- `--strict-privacy` replaces `top_values`/`bottom_values` with `[STRICT_PRIVACY]` and replaces `numeric` with `{"count": n, "strict_privacy": true}` (including `outliers`); type, null, distinct, shape and role summaries remain. Secret-named columns are redacted independently of this flag (`[REDACTED]` values, redacted shapes and string lengths).

SQLite returns `tables` (table/view name, kind, exact row_count, declared column types, null constraints, primary key order and indexes), `table_count` and `tables_truncated`. `--table` adds `table_profile` with the tabular fields above. Schema and count queries use read-only SELECTs with a 5-second query deadline; `--table` row scans are not subject to that timer. Live databases may change between separate reads. Views can be costly.

Log profiles return physical `line_count` (null for a limited scan), `scanned_lines`, `time_range`, event severity counts and top error clusters. See [SAMPLE_LOGS.md](SAMPLE_LOGS.md) for event grouping, oversized lines and redaction.
