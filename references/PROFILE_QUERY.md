# easy-datacheck profile, query, diff, check and pii reference

See [COMMANDS.md](COMMANDS.md) for the common interface, formats and encoding, resource limits, and troubleshooting. Examples run from the skill directory.

## profile

```powershell
python -B scripts/easy-datacheck.py profile sales.csv --max-scan-rows 100000 --top-k 5 --json
python -B scripts/easy-datacheck.py profile app.db --table requests --limit 20 --json
python -B scripts/easy-datacheck.py profile orders.xlsx --sheet Orders --strict-privacy --json
python -B scripts/easy-datacheck.py profile app.log.gz --json
```

`--max-scan-rows` defaults to 100000 (1–10000000); `--top-k` defaults to 5 (1–100). `--table` profiles that SQLite table/view in addition to listing schema. `--sheet` selects an XLSX worksheet (default: first worksheet). `--strict-privacy` replaces frequent values and numeric ranges with placeholders while keeping counts. `--delimiter` overrides the CSV/TSV separator (one character, `tab` or `\t`). SQLite schema results are capped by `--limit`. Tabular paths can be CSV/TSV/JSONL/JSON/XLSX or `.parquet` (the latter requires optional `duckdb`).

Tabular results include `column_names`, `columns`, `scanned_rows`, `row_count`, `row_count_is_exact` and `truncated` (XLSX results also include the selected `sheet`, available `sheets` and `error_cells`, the count of `#DIV/0!`-style cells read as null). When another valid row exists beyond the scan cap, `row_count` is null and `truncated` is true; at most one valid row of lookahead is used. Malformed counts are for the consumed prefix. Rows beyond the cap do not contribute statistics. An exact count means valid rows; malformed rows are reported separately.

Column results include:

- `type`: int, float, bool, datetime, null, string, or mixed. Integers plus floats widen to float; nulls are excluded from type inference. String values are trimmed only for inference; original samples remain available. Empty text, null, none, n/a and nan (case-insensitive) are null. True/false are booleans. ISO dates/datetimes are datetime. Numeric identifiers such as `001` infer as numbers; use samples to inspect their original spelling.
- `type_counts`, `null_count`, `null_rate`; high-null anomaly at >= 50%, mixed-types anomaly when incompatible non-null kinds coexist. Top-level anomalies flag malformed rows.
- `distinct_count` counts non-null typed values, capped at 2048. `distinct_capped:true` means a lower bound, not an exact cardinality. `is_unique` is true only when every non-null value is distinct (null when capped or all-null); `duplicate_count` is the non-null surplus over distinct values (null when capped).
- `top_values` shows value/count/max_count_error. Up to 256 frequency candidates are kept using Space-Saving replacement. `top_values_approximate:true` means counts can overestimate; true counts lie between `count-max_count_error` and `count` for each retained candidate. Display values are capped at 200 characters internally.
- `bottom_values` lists the least frequent retained values (ascending count, up to `--top-k`). `bottom_values_exact` is false when the frequency summary is approximate; use it only as an estimate in that case.
- `top_shapes` shows up to min(`--top-k`, 5) structural masks for string/datetime values: uppercase letters become `A`, lowercase `a`, digits `9`, other ASCII is preserved, and the mask is capped at 40 characters. Shapes summarize format without exposing full values.
- `suggested_role` is a deterministic hint: `empty`, `boolean`, `temporal`, `identifier`, `metric`, `dimension`, `text` or `mixed`. It is a heuristic, not a constraint.
- `numeric` contains count, min, max, mean, `stddev`, median, `p25`, `p75`, `p95` and `p99` for numeric values only, plus `zero_count` and `negative_count`. Min/max/mean/stddev use all scanned numeric values (floating-point arithmetic). Quantiles use a deterministic reservoir of 4096 values; `quantiles_approximate` and `quantile_sample_size` disclose this. Boolean values do not contribute numeric statistics. With at least 4 numeric samples and `p75 > p25`, `numeric.outliers` adds `iqr_1_5_count` (values outside `p25 - 1.5*IQR` / `p75 + 1.5*IQR`), `extreme_3_0_count` (outside `3*IQR`) and `sample_size`; it is omitted when the IQR is zero.
- `string_length` (`min`/`max`) describes observed string lengths; for secret-named columns it is `{"redacted": true}`.
- `anomalies` flags include `constant_value` (single distinct non-null value), `leading_zero_numeric` (numeric-looking text with a leading zero), `leading_trailing_whitespace` (raw value differs from its trimmed form) and `mostly_numeric` (a mixed-type column whose non-null values are at least 90% int/float).
- `--strict-privacy` replaces `top_values`/`bottom_values` with `[STRICT_PRIVACY]` and replaces `numeric` with `{"count": n, "strict_privacy": true}` (including `outliers`); type, null, distinct, shape and role summaries remain. Secret-named columns are redacted independently of this flag (`[REDACTED]` values, redacted shapes and string lengths).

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
python -B scripts/easy-datacheck.py query orders.csv --delimiter ";" --select "id,!secret,addr_*" --json
python -B scripts/easy-datacheck.py query orders.csv --also customers.jsonl --sql "SELECT o.id, c.name FROM data o JOIN data_2 c ON c.id=o.customer_id ORDER BY o.id" --json
```

`--engine auto|sqlite|duckdb` defaults to `auto`. `auto`/default file queries use in-memory SQLite and never import duckdb. `.parquet` selects duckdb in auto mode (or use `--engine duckdb`). If duckdb is unavailable, query fails with `optional_dependency_missing` and install guidance; no packages are auto-installed. When `--engine` is set (or duckdb is used), output includes `engine_used`. The DuckDB engine interrupts a query after about 5 seconds, accepts only UTF-8 CSV/TSV sources (other encodings return `encoding_error`) and attaches `.sqlite.gz` through a temporary local snapshot. Non-`.gz` files are read in place without copying.

Use either `--sql` or convenience flags. `--table` can accompany either form. CSV/TSV/JSONL/JSON files always load into table `data`. SQLite raw SQL uses the database's actual table names and supports joins; no `--table` is required for raw SQL. Convenience queries and sampling auto-select only when exactly one table/view exists; otherwise specify `--table`.

`--delimiter CHAR` overrides the CSV/TSV separator for `query` (one character, or `tab`/`\t`); it is also forwarded to DuckDB `read_csv_auto`.

### Cross-file JOINs with `--also`

`--also PATH` is repeatable and requires `--sql`. Sources are mounted in order as `data` (the positional path), then `data_2`, `data_3`, ... so one statement can JOIN files of different formats:

```powershell
python -B scripts/easy-datacheck.py query orders.csv --also customers.jsonl --also regions.xlsx --sql "SELECT o.id, c.name, r.region FROM data o JOIN data_2 c ON c.id=o.customer_id LEFT JOIN data_3 r ON r.id=c.region_id" --json
```

SQLite mode (`auto`/`sqlite`) loads every source into one `:memory:` database and enforces a single shared `--max-load-rows` total row cap and 64 MiB estimated load budget before setting `query_only` and running the read-only authorizer. DuckDB mode (`--engine duckdb`, or `auto` when any source is `.parquet`) registers `CREATE VIEW data_N AS ...` per source and rejects unsupported formats such as `.xlsx` with `unsupported_operation` suggesting `--engine sqlite`. Results add `tables_loaded`: per-table row counts in SQLite mode, or source paths in DuckDB mode. Without `--also` the response is unchanged.

| Flag | Semantics |
| --- | --- |
| `--sql TEXT` | One SELECT, WITH ... SELECT, or EXPLAIN QUERY PLAN SELECT/WITH statement |
| `--where col=val` | Repeatable AND comparisons; operators =, !=, >, >=, <, <=; null uses IS NULL/IS NOT NULL |
| `--where col~text` | Case-insensitive substring match; `--where col!~text` excludes it. `%` and `_` are matched literally via `ESCAPE '\'` |
| `--select a,b` | Comma-separated names, `*`/`?` globs and `!` exclusions; exact names win over globs, column order is preserved |
| `--group-by a,b` | Grouping keys; selected columns must be grouped |
| `--agg count,sum:col,avg:col,min:col,max:col` | Also supports count:col and `count_distinct:col`; aliases are count, sum_col, avg_col, min_col, max_col, count_col, count_distinct_col |
| `--order-by col:desc,other:asc` | Column or aggregate alias; omitted direction is asc |
| `--limit N` | Hard maximum returned rows, even for raw SQL; default 50 |
| `--max-load-rows N` | Import ceiling for file inputs (shared total with `--also`); default 100000, maximum 1000000 |
| `--also PATH` | Repeatable additional dataset mounted as `data_2`, `data_3`, ...; requires `--sql` |

`--select` resolves each item against observed columns: an exact name matches first, otherwise `fnmatch` globs (`*`, `?`) expand in column order without duplicates. Items prefixed with `!` are exclusions; when every item is an exclusion the selection starts from all columns. An item matching nothing raises `unknown_column`; excluding every column raises `invalid_query`.

Convenience identifiers are checked against observed columns and quoted; values are bound as parameters. `~`/`!~` lowercase the raw value and the column (via `CAST(... AS TEXT)`), bind `%value%` and escape `\`, `%` and `_`. Names containing commas or comparison syntax require raw SQL with quoted identifiers. SQL calculations use the original imported data, before redaction/output clipping. All-null columns are TEXT. Integer/boolean columns use INTEGER, numeric mixtures REAL, others TEXT. Integers outside signed 64-bit range are TEXT to avoid losing their digits. File-query metadata includes `loaded_rows` and `storage_types`. Duplicate SQL output names are assigned unique suffixes.

The import fails on the row cap or an estimated 64 MiB input budget; no partial aggregate is returned. Existing SQLite sources are not imported. The output field `truncated` indicates additional query rows exist beyond `--limit`, independently of `output_truncated`. Without ORDER BY, result ordering is not guaranteed; add tie-breakers for reproducible results.

### SQL safety

SQL safety is enforced by statement prefix checks, SQLite's one-statement execution, a SQLite authorizer permitting only SELECT/READ/functions/recursive reads, and `query_only`. File-backed connections also use `file:...?mode=ro`, with URI escaping for paths. Writes, CTE writes, DDL, ATTACH/DETACH, transactions, PRAGMA (including table-valued PRAGMA access), extension loading and filesystem helper functions are rejected. A roughly five-second SQLite instruction deadline limits expensive queries. Newer Python SQLite bindings additionally set expression, result-size, SQL-length and column limits. This is a read-only analysis tool, not a sandbox for running arbitrary untrusted SQL programs.

## diff

```powershell
python -B scripts/easy-datacheck.py diff old.csv new.csv --json
python -B scripts/easy-datacheck.py diff old.db new.db --table-left orders --table-right orders --key id --limit 20 --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --key id --ignore-columns "updated_at,*_ts" --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --drift --fail-on-drift moderate --json
```

Compares two local datasets (CSV/TSV/JSONL/JSON/SQLite/DB/XLSX/Parquet; `.gz` supported by normal source rules). SQLite inputs require `--table-left`/`--table-right` when a DB has multiple tables/views. XLSX inputs accept `--sheet-left`/`--sheet-right`. Parquet inputs require the optional `duckdb` package. `--delimiter-left`/`--delimiter-right` set per-side CSV/TSV separators.

Output: `left`, `right`, `left_rows`, `right_rows`, `row_count_delta`, `row_counts_exact`, `truncated`, `columns_added`, `columns_removed`, `type_changes` (`[{column,left_type,right_type}]`), `null_rate_changes` (`[{column,left_null_rate,right_null_rate,delta}]`). With `--key <col>` the output adds `key_column`, `key_store` (`memory` until the 64 MiB budget is exceeded, then `disk` with rows spilled to a temporary SQLite file that is deleted afterwards), counts and redacted previews for keys added, keys removed and rows changed. `--limit` bounds the previews, not the counts. Each `rows_changed` entry lists at most 20 column names in `changed_columns`; `changed_columns_truncated:true` means more columns differ than shown.

Keys use the source value and type, without type inference: CSV text `001` and `1` are distinct, and JSON text `"1"` does not match JSON number `1`. `--trim`, `--ignore-case` and `--float-tol` affect non-key values only. Missing keys (null, blank text, or non-finite numbers) and keys duplicated on either side are excluded from the keyed counts. Inspect `missing_key_rows_left`/`missing_key_rows_right`, `duplicate_key_rows_left`/`duplicate_key_rows_right` and `key_comparison_complete`; `--require-complete` rejects incomplete keyed comparisons. Align the key types before comparing files stored in different formats.

Flags: `--max-scan-rows` (default 100000), `--limit`, `--max-chars`, `--cell-chars`, `--json`. `--trim` ignores leading/trailing whitespace, `--ignore-case` compares strings case-insensitively, and `--float-tol X` treats numeric values within the absolute tolerance as unchanged when `--key` is used. Scans are bounded; when truncated, counts/rates are scan-scope and `row_counts_exact` is false. Read-only; no source mutation.

For larger keyed comparisons, raise `--max-scan-rows` to cover both inputs, use `--require-complete` to reject coverage gaps, and allow free space in the system temporary directory for the SQLite store. See [wide and million-row CSV measurements](BENCHMARKS.md#wide-and-million-row-csv-stress-tests) for example workloads, not capacity limits.

`--strict-privacy` keeps comparison counts, schema and drift statistics, leaves the key/row preview lists empty and omits category labels. The keyed temporary SQLite store writes per-comparison keyed digests and no raw key, cell or category previews. It is incompatible with `--float-tol`, which needs exact numbers for later comparisons. Paths and column names remain visible; compressed SQLite inputs still use the reader's temporary snapshot.

`--ignore-columns` takes comma-separated exact column names and/or `fnmatch` glob patterns (for example `updated_at,*_ts`). Matches are removed from keyed `rows_changed` comparisons and from drift calculations, and the result adds `ignored_columns`.

`--drift` (implied by `--fail-on-drift`) computes the Population Stability Index across common, non-ignored columns using `epsilon = 1e-6`:

- Numeric columns use up to 10 baseline quantile edges and retain up to 4,096 values per side in seeded reservoir samples. Fewer than two distinct edges fall back to categorical comparison; sampling above the cap is approximate.
- Categorical frequencies are counted exactly for up to 256 distinct values across the two sides. Above that, both sides count every observation into the same 256 deterministic hash buckets. Reordering identical rows does not change categorical PSI. Collisions may hide category-level changes, so bucketed results are approximate and omit `new_categories`/`removed_categories`. Secret-named columns never report category values.

`distribution_drift` lists positive PSI entries in descending order, each with `column`, `kind`, `psi`, `severity`, `left_sample_size`/`right_sample_size`, `sample_adequate`, `min_sample_rows`, and `approximate`. The top-level `drift_approximate` also reports approximation when no positive PSI is returned. Fewer than 100 observations on either side cannot escalate a column's severity. `drift_sample_insufficient` reports insufficient coverage even if the computed PSI is zero or no column is comparable. Overall severity escalates only on adequate samples (`>= 0.1` is `moderate`, `>= 0.25` is `major`), and `drift_detected` is true only for those two severities. `--fail-on-drift any|moderate|major` exits `1` at or above the threshold (`any` and `moderate` are equivalent); add `--require-complete` to also reject insufficient or approximate drift.

## check

```powershell
python -B scripts/easy-datacheck.py check orders.csv --rule "not_null:id" --rule "unique:id" --rule "type:amount:number" --json
python -B scripts/easy-datacheck.py check orders.csv --rules rules.json --max-examples 2 --json
python -B scripts/easy-datacheck.py check book.xlsx --sheet Orders --rule "required_columns:id,amount" --strict-privacy --json
python -B scripts/easy-datacheck.py check app.sqlite --table users --rule "max_null_rate:email:0.05" --json
```

`check` streams valid rows with the same readers as `profile`, up to `--max-scan-rows` (default 100000, 1–10000000). `--table` selects a SQLite table/view and `--sheet` an XLSX worksheet; `--delimiter` overrides the CSV/TSV separator. `--propose` profiles the dataset and returns a starter rule list (`mode: "propose"`, `rule_count`, `rules`, `inference`, `warnings`) instead of checking; combining it with `--rules`/`--rule` raises `conflicting_options`. Proposals only claim what the sample supports: `unique` is limited to key-shaped column names (`id`, `order_id`, `uuid`, `key`, `code`, ...), so a timestamp or free-text column that happens to be unique in the sample is skipped with a warning, and when the scan was truncated by `--max-scan-rows` the `min`/`max`/`allowed` rules are omitted (unseen rows can fall outside the sample) while `warnings` says how many rows were scanned. `inference` reports `sampled_rows`, `sample_complete`, `bounds_from_sample` and `unique_requires_identifier_name`, so a caller can tell a full-data proposal from a sampled one. Rule syntax is validated before the first row is read: invalid JSON, missing fields, invalid regex, invalid thresholds and unknown checks fail with `invalid_rule`; a rules file above 1 MiB fails with `resource_limit`. Rule columns are validated once the input's columns are known — after the header for CSV/TSV/XLSX/SQLite/Parquet and after the scan for JSONL/JSON — and a rule naming an absent column fails with `invalid_rule`, whose message lists the available columns (truncated after 20) so a mistyped name can be corrected from the error. Specify `--rules` or at least one `--rule`; neither raises `invalid_arguments`.

`--rules PATH` accepts a JSON list of rule objects or `{"rules": [...]}`. `--rule SPEC` is repeatable and accepts a JSON object or shorthand:

| Shorthand | Meaning |
| --- | --- |
| `not_null:col` | no null/missing values |
| `unique:col` | no duplicate non-null typed values |
| `unique_raw:col` | no duplicate non-missing source values; same identity as `diff --key` |
| `max_null_rate:col:0.05` | null rate <= threshold (0–1); an empty scan has rate 0 |
| `type:col:int` / `float` / `number` / `bool` / `datetime` / `string` | non-null kinds must match; `int` is int only, `float` and `number` accept int+float |
| `min:col:0` / `max:col:100` | all non-null values are numeric and within the bound |
| `regex:col:pattern` | `re.search` on `str(value)`; the pattern may contain `:` (split at the first two colons) |
| `allowed:col:a,b,c` | non-null values match an allowed string or numeric equivalent |
| `required_columns:col1,col2` | every listed column appears in headers/observed keys |
| `min_rows:1` / `max_rows:1000` | scanned row count within bounds |

Rule objects use `{"check": ..., "column": ...}` (with `name` accepted as an alias for `check`). `allowed` takes `values` (list), `required_columns` takes `columns` (list), `regex` takes `pattern`, and `type`/`min`/`max`/`max_null_rate`/`min_rows`/`max_rows` take `value`.

Use `unique_raw` for identifiers: `001` and `1` remain distinct CSV text, and JSON `"1"` and `1` remain distinct types. The rule skips null, blank text and non-finite numeric keys, not literal text such as `"null"`. It uses the same per-rule 32 MiB memory budget as `unique`. The original `unique` and the rule suggestions from `--propose` keep their existing typed behavior.

Output: `passed`, `total_rules`, `passed_rules`, `failed_rules`, `scanned_rows`, `truncated`, `strict_privacy` and `results`. Each result has `index`, `check`, `column`, `parameters`, `passed`, `failed_rows`, `examples` and `examples_suppressed`. Aggregate checks add `missing_columns` (required_columns) or `scanned_rows`/`scan_truncated`/`note` (row bounds); `max_null_rate` adds `null_count`/`null_rate`.

When a capped JSON/JSONL scan has not observed a rule's column, `unverified_columns` reports it and the rule fails with a `note`, even if it otherwise skips null values. `failed_rows` still counts observed value violations, so it can be zero for an unverified rule. The lookahead row establishes truncation only; its columns do not satisfy `required_columns` or verify row rules.

Exit codes: `0` when every rule passes; `1` when at least one rule fails (stdout keeps `ok:true` and `passed:false`, stderr stays empty); `2` for invalid rules, invalid input or runtime errors. A rule naming a column absent from the input is `invalid_rule` (exit `2`, `ok:false`), not a failed rule; `required_columns` is the exception, because a listed column missing from the input is its own verdict and still exits `1`. Examples are bounded by `--max-examples` (0–5, default 3) and use `{"row": n, "value": ...}` with 1-based scanned rows. `--max-examples 0` or `--strict-privacy` returns `examples: []` with `examples_suppressed:true`; secret-named columns always render `[REDACTED]`. `unique` keeps SHA-256 digests under a 32 MiB budget and raises `resource_limit` when exceeded. `truncated:true` means a valid row exists beyond the scan cap; `required_columns`, `min_rows`, `max_rows`, null-rate and `unique` verdicts are scan-scope.
Rule-check results also carry `data_integrity` (`malformed_rows`, `error_cells`, `complete`, `passed`, `strict`, `truncated`). After the XLSX header, a row with error cells is retained even if all values read as null, so `not_null` can report it. `--strict-malformed` rejects skipped records or XLSX error cells with exit `1` without changing the rule verdicts. The `warnings` from the reader are preserved. Use `--require-complete` to also reject truncated scans or clipped input cells.

If a request limits the scan but asks what the result establishes about the whole file, pair the requested `--max-scan-rows N` with `--require-complete`. Do not read the remaining records separately. On `scan_truncated`, report the observed rule counts and that the whole-file verdict is inconclusive. Exit `1` in that case does not by itself indicate a duplicate or other rule finding.

## pii

```powershell
python -B scripts/easy-datacheck.py pii customers.csv --max-examples 2 --json
python -B scripts/easy-datacheck.py pii customers.csv --fail-on-pii --json
python -B scripts/easy-datacheck.py pii app.log.gz --strict-privacy --json
```

`pii` scans tabular cells or plain `.log`/`.txt` lines (and `-` stdin) up to `--max-scan-rows` (default 100000). Detectors cover Luhn-valid card numbers, IBAN (MOD-97), CN ID (MOD 11-2), email, phone, SSN and IPv4. Phone detection accepts separated formats, compact E.164 numbers, and — only in recognized phone columns, including `phone` and `手机号码` — bare Chinese country-code numbers stored without a leading `+`. Column heuristics report `pii_columns` even when no value matches; they recognize qualified English headers and common simplified/traditional Chinese headers such as `客户姓名`, `家庭住址`, `用户.手机号码` and `聯絡電話`. This is field-name detection, not name/address recognition in arbitrary text. Matched examples are masked; `--max-examples` (0–5, default 3) bounds them per type/column and `--strict-privacy` suppresses them.

Output: `has_pii`, `scanned_rows`, `truncated`, `strict_privacy`, `pii_type_counts`, `pii_columns`, `findings` (bounded at 1000) and `findings_truncated`; log scans also report skipped `oversized_lines`. `--fail-on-pii` exits `1` when `has_pii` is true, keeping `ok:true` on stdout and stderr empty. Combine it with `--require-complete` to reject input coverage gaps as well. A complete scan with no findings is not evidence that all PII is absent. `--table`, `--sheet`, `--format` and `--delimiter` select SQLite/XLSX/CSV input like `profile`.
