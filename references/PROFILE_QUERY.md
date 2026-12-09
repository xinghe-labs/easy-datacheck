# easy-datacheck profile and query reference

See [COMMANDS.md](COMMANDS.md) for the common interface, formats and encoding, resource limits, and troubleshooting. Examples run from the skill directory.

## profile

```powershell
python -B scripts/easy-datacheck.py profile sales.csv --max-scan-rows 100000 --top-k 5 --json
python -B scripts/easy-datacheck.py profile app.db --table requests --limit 20 --json
python -B scripts/easy-datacheck.py profile app.log.gz --json
```

`--max-scan-rows` defaults to 100000 (1–10000000); `--top-k` defaults to 5 (1–100). `--table` profiles that SQLite table/view in addition to listing schema. SQLite schema results are capped by `--limit`. Tabular paths can be CSV/TSV/JSONL/JSON or `.parquet` (the latter requires optional `duckdb`).

Tabular results include `column_names`, `columns`, `scanned_rows`, `row_count`, `row_count_is_exact` and `truncated`. When another valid row exists beyond the scan cap, `row_count` is null and `truncated` is true; at most one valid row of lookahead is used. Malformed counts are for the consumed prefix. Rows beyond the cap do not contribute statistics. An exact count means valid rows; malformed rows are reported separately.

Column results include:

- `type`: int, float, bool, datetime, null, string, or mixed. Integers plus floats widen to float; nulls are excluded from type inference. String values are trimmed only for inference; original samples remain available. Empty text, null, none, n/a and nan (case-insensitive) are null. True/false are booleans. ISO dates/datetimes are datetime. Numeric identifiers such as `001` infer as numbers; use samples to inspect their original spelling.
- `type_counts`, `null_count`, `null_rate`; high-null anomaly at >= 50%, mixed-types anomaly when incompatible non-null kinds coexist. Top-level anomalies flag malformed rows.
- `distinct_count` counts non-null typed values, capped at 2048. `distinct_capped:true` means a lower bound, not an exact cardinality. `is_unique` is true only when every non-null value is distinct (null when capped or all-null); `duplicate_count` is the non-null surplus over distinct values (null when capped).
- `top_values` shows value/count/max_count_error. Up to 256 frequency candidates are kept using Space-Saving replacement. `top_values_approximate:true` means counts can overestimate; true counts lie between `count-max_count_error` and `count` for each retained candidate. Display values are capped at 200 characters internally.
- `numeric` contains count, min, max, mean, `stddev`, median, `p25`, `p75`, `p95` and `p99` for numeric values only. Min/max/mean/stddev use all scanned numeric values (floating-point arithmetic). Quantiles use a deterministic reservoir of 4096 values; `quantiles_approximate` and `quantile_sample_size` disclose this. Boolean values do not contribute numeric statistics.
- `string_length` (`min`/`max`) describes observed string lengths; for secret-named columns it is `{"redacted": true}`.
- `anomalies` flags include `constant_value` (single distinct non-null value), `leading_zero_numeric` (numeric-looking text with a leading zero) and `leading_trailing_whitespace` (raw value differs from its trimmed form).

SQLite returns `tables` (table/view name, kind, exact row_count, declared column types, null constraints, primary key order and indexes), `table_count` and `tables_truncated`. `--table` adds `table_profile` with the tabular fields above. Schema counts use read-only SELECTs with a query deadline; live databases may change between separate reads. Views can be costly.

Log profiles return physical `line_count` (null for a limited scan), `scanned_lines`, `time_range`, event severity counts and top error clusters. See [SAMPLE_LOGS.md](SAMPLE_LOGS.md) for event grouping and redaction.

## query

```powershell
python -B scripts/easy-datacheck.py query sales.csv --sql "WITH x AS (SELECT * FROM data WHERE amount > 10) SELECT count(*) AS n FROM x" --json
python -B scripts/easy-datacheck.py query sales.csv --where "region=East" --where "amount>=10" --select region,amount --order-by amount:desc --limit 20 --json
python -B scripts/easy-datacheck.py query sales.csv --group-by region --agg count,sum:amount,avg:amount,min:amount,max:amount --order-by sum_amount:desc,region:asc --json
python -B scripts/easy-datacheck.py query sales.csv --group-by region --agg count_distinct:customer --order-by count_distinct_customer:desc --json
python -B scripts/easy-datacheck.py query sales.csv --where "region~east" --select region,amount --json
python -B scripts/easy-datacheck.py query sales.csv --where "region!~east" --select region,amount --json
python -B scripts/easy-datacheck.py query app.sqlite --table requests --where "status=500" --json
python -B scripts/easy-datacheck.py query app.sqlite --sql "EXPLAIN QUERY PLAN SELECT * FROM requests" --json
python -B scripts/easy-datacheck.py query data.parquet --engine duckdb --sql "SELECT count(*) AS n FROM data" --json
```

`--engine auto|sqlite|duckdb` defaults to `auto`. `auto`/default file queries use in-memory SQLite and never import duckdb. `.parquet` selects duckdb in auto mode (or use `--engine duckdb`). If duckdb is unavailable, query fails with `optional_dependency_missing` and install guidance; no packages are auto-installed. When `--engine` is set (or duckdb is used), output includes `engine_used`. The DuckDB engine interrupts a query after about 5 seconds, accepts only UTF-8 CSV/TSV sources (other encodings return `encoding_error`) and attaches `.sqlite.gz` through a temporary local snapshot. Non-`.gz` files are read in place without copying.

Use either `--sql` or convenience flags. `--table` can accompany either form. CSV/TSV/JSONL/JSON files always load into table `data`. SQLite raw SQL uses the database's actual table names and supports joins; no `--table` is required for raw SQL. Convenience queries and sampling auto-select only when exactly one table/view exists; otherwise specify `--table`.

| Flag | Semantics |
| --- | --- |
| `--sql TEXT` | One SELECT, WITH ... SELECT, or EXPLAIN QUERY PLAN SELECT/WITH statement |
| `--where col=val` | Repeatable AND comparisons; operators =, !=, >, >=, <, <=; null uses IS NULL/IS NOT NULL |
| `--where col~text` | Case-insensitive substring match; `--where col!~text` excludes it. `%` and `_` are matched literally via `ESCAPE '\'` |
| `--select a,b` | Exact comma-separated column names |
| `--group-by a,b` | Grouping keys; selected columns must be grouped |
| `--agg count,sum:col,avg:col,min:col,max:col` | Also supports count:col and `count_distinct:col`; aliases are count, sum_col, avg_col, min_col, max_col, count_col, count_distinct_col |
| `--order-by col:desc,other:asc` | Column or aggregate alias; omitted direction is asc |
| `--limit N` | Hard maximum returned rows, even for raw SQL; default 50 |
| `--max-load-rows N` | Import ceiling for file inputs; default 100000, maximum 1000000 |

Convenience identifiers are checked against observed columns and quoted; values are bound as parameters. `~`/`!~` lowercase the raw value and the column (via `CAST(... AS TEXT)`), bind `%value%` and escape `\`, `%` and `_`. Names containing commas or comparison syntax require raw SQL with quoted identifiers. SQL calculations use the original imported data, before redaction/output clipping. All-null columns are TEXT. Integer/boolean columns use INTEGER, numeric mixtures REAL, others TEXT. Integers outside signed 64-bit range are TEXT to avoid losing their digits. File-query metadata includes `loaded_rows` and `storage_types`. Duplicate SQL output names are assigned unique suffixes.

The import fails on the row cap or an estimated 64 MiB input budget; no partial aggregate is returned. Existing SQLite sources are not imported. The output field `truncated` indicates additional query rows exist beyond `--limit`, independently of `output_truncated`. Without ORDER BY, result ordering is not guaranteed; add tie-breakers for reproducible results.

### SQL safety

SQL safety is enforced by statement prefix checks, SQLite's one-statement execution, a SQLite authorizer permitting only SELECT/READ/functions/recursive reads, and `query_only`. File-backed connections also use `file:...?mode=ro`, with URI escaping for paths. Writes, CTE writes, DDL, ATTACH/DETACH, transactions, PRAGMA (including table-valued PRAGMA access), extension loading and filesystem helper functions are rejected. A roughly five-second SQLite instruction deadline limits expensive queries. Newer Python SQLite bindings additionally set expression, result-size, SQL-length and column limits. This is a read-only analysis tool, not a sandbox for running arbitrary untrusted SQL programs.

## diff

```powershell
python -B scripts/easy-datacheck.py diff old.csv new.csv --json
python -B scripts/easy-datacheck.py diff old.db new.db --table-left orders --table-right orders --key id --limit 20 --json
```

Compares two local datasets (CSV/TSV/JSONL/JSON/SQLite/DB/Parquet; `.gz` supported by normal source rules). SQLite inputs require `--table-left`/`--table-right` when a DB has multiple tables/views. Parquet inputs require the optional `duckdb` package.

Output: `left`, `right`, `left_rows`, `right_rows`, `row_count_delta`, `row_counts_exact`, `truncated`, `columns_added`, `columns_removed`, `type_changes` (`[{column,left_type,right_type}]`), `null_rate_changes` (`[{column,left_null_rate,right_null_rate,delta}]`). With `--key <col>` also returns `key_column`, `keys_added`, `keys_removed`, `keys_added_count`, `keys_removed_count`, `rows_changed` (bounded by `--limit`, redacted previews), `rows_changed_count`, duplicate-key counters. Each `rows_changed` entry lists at most 20 column names in `changed_columns`; `changed_columns_truncated:true` means more columns differ than shown.

Flags: `--max-scan-rows` (default 100000), `--limit`, `--max-chars`, `--cell-chars`, `--json`. Scans are bounded; when truncated, counts/rates are scan-scope and `row_counts_exact` is false. Read-only; no source mutation.

