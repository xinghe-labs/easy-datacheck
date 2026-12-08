# easy-datakit command reference

All examples run from the skill directory. Input paths may be absolute or relative to the current working directory; quoting supports spaces and Chinese characters. Python >= 3.9 and the standard library are the only runtime requirements.

## Common interface

```powershell
python -B scripts/easy-datakit.py --help
python -B scripts/easy-datakit.py profile --help
python -B scripts/easy-datakit.py doctor --json
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--json` | JSON output always | Explicit machine-readable UTF-8 output; diagnostics go to stderr |
| `--max-chars N` | 20000 | Whole response character limit, including newline; 256–1000000 |
| `--cell-chars N` | 200 | Maximum output string/key length; 16–8192 |
| `--limit N` | 50 | Query result rows, log groups and SQLite schema entries; 1–1000 |

Common flags work before or after the subcommand; the latter value wins. `--help` exits 0 and prints usage. Commands return JSON even without `--json`. A normal envelope has `ok`, `skill`, `command`, command-specific fields and `output_truncated`. The total character budget takes precedence over detailed output: lists/dictionaries may be shortened or replaced by a minimal success/error envelope. Always inspect the actual returned fields. `rows_returned`/`groups_returned` describe the rows/groups remaining after budget trimming.

Success exits 0. Input, argument, SQL and safety failures exit 2 with:

```json
{"ok":false,"skill":"easy-datakit","command":"query","error":{"code":"unsafe_sql","message":"Only SELECT, WITH ... SELECT, and EXPLAIN QUERY PLAN are allowed."},"output_truncated":false}
```

Interrupts exit 130. Error messages are always redacted, including when `logs --no-redact` is used. A closed stdout pipe ends quietly. Output is JSON rather than a formatted terminal table so agents do not have to parse presentation text.

## Formats and encoding

| Extensions | Interpretation |
| --- | --- |
| `.csv`, `.tsv` | Header row required; comma/tab delimiter; quoted multiline fields supported |
| `.jsonl`, `.ndjson` | One JSON value per nonblank physical line |
| `.json` | A root array streamed record by record, or one root object interpreted as one row |
| `.sqlite`, `.db` | Tables/views in a read-only SQLite connection |
| `.log`, `.txt` | Plain logs for profile/logs commands |
| Any above + `.gz` | Decompress on the fly; SQLite uses a temporary read-only snapshot |

Extensions are case-insensitive. Text detection checks a maximum of 64 KiB with incremental decoders: UTF-8 BOM, UTF-8, then GB18030 (GBK compatible). Pure ASCII is UTF-8. Encoding detection is heuristic; a later invalid byte causes `encoding_error` rather than silent replacement. Unsupported encodings need transcoding. CSV dialect selection is explicit by extension, not guessed.

Blank CSV/JSONL lines are ignored. Ragged/broken CSV records and invalid/oversized JSONL lines are skipped, counted in `malformed_rows` and described by bounded `warnings`. A broken multiline CSV record can consume the remainder of that record. Invalid root JSON is a hard error when reached. Head/limited scans intentionally do not validate the unread remainder. Empty/duplicate CSV headers get unique names; JSON keys are the union of observed keys. Missing keys count as null. Nested values become JSON text; scalar JSONL/array elements use column `value`. SQLite BLOBs are displayed as hex.

## profile

```powershell
python -B scripts/easy-datakit.py profile sales.csv --max-scan-rows 100000 --top-k 5 --json
python -B scripts/easy-datakit.py profile app.db --table requests --limit 20 --json
python -B scripts/easy-datakit.py profile app.log.gz --json
```

`--max-scan-rows` defaults to 100000 (1–10000000); `--top-k` defaults to 5 (1–100). `--table` profiles that SQLite table/view in addition to listing schema. SQLite schema results are capped by `--limit`.

Tabular results include `column_names`, `columns`, `scanned_rows`, `row_count`, `row_count_is_exact` and `truncated`. When another valid row exists beyond the scan cap, `row_count` is null and `truncated` is true; at most one valid row of lookahead is used. Malformed counts are for the consumed prefix. Rows beyond the cap do not contribute statistics. An exact count means valid rows; malformed rows are reported separately.

Column results include:

- `type`: int, float, bool, datetime, null, string, or mixed. Integers plus floats widen to float; nulls are excluded from type inference. String values are trimmed only for inference; original samples remain available. Empty text, null, none, n/a and nan (case-insensitive) are null. True/false are booleans. ISO dates/datetimes are datetime. Numeric identifiers such as `001` infer as numbers; use samples to inspect their original spelling.
- `type_counts`, `null_count`, `null_rate`; high-null anomaly at >= 50%, mixed-types anomaly when incompatible non-null kinds coexist. Top-level anomalies flag malformed rows.
- `distinct_count` counts non-null typed values, capped at 2048. `distinct_capped:true` means a lower bound, not an exact cardinality.
- `top_values` shows value/count/max_count_error. Up to 256 frequency candidates are kept using Space-Saving replacement. `top_values_approximate:true` means counts can overestimate; true counts lie between `count-max_count_error` and `count` for each retained candidate. Display values are capped at 200 characters internally.
- `numeric` contains count, min, max, mean, median and p95 for numeric values only. Min/max/mean use all scanned numeric values (floating-point arithmetic). Median and nearest-rank p95 use a deterministic reservoir of 4096 values; `quantiles_approximate` and `quantile_sample_size` disclose this. Boolean values do not contribute numeric statistics.

SQLite returns `tables` (table/view name, kind, exact row_count, declared column types, null constraints, primary key order and indexes), `table_count` and `tables_truncated`. `--table` adds `table_profile` with the tabular fields above. Schema counts use read-only SELECTs with a query deadline; live databases may change between separate reads. Views can be costly.

Log profiles return physical `line_count` (null for a limited scan), `scanned_lines`, `time_range`, event severity counts and top error clusters.

## query

```powershell
python -B scripts/easy-datakit.py query sales.csv --sql "WITH x AS (SELECT * FROM data WHERE amount > 10) SELECT count(*) AS n FROM x" --json
python -B scripts/easy-datakit.py query sales.csv --where "region=East" --where "amount>=10" --select region,amount --order-by amount:desc --limit 20 --json
python -B scripts/easy-datakit.py query sales.csv --group-by region --agg count,sum:amount,avg:amount,min:amount,max:amount --order-by sum_amount:desc,region:asc --json
python -B scripts/easy-datakit.py query app.sqlite --table requests --where "status=500" --json
python -B scripts/easy-datakit.py query app.sqlite --sql "EXPLAIN QUERY PLAN SELECT * FROM requests" --json
```

Use either `--sql` or convenience flags. `--table` can accompany either form. CSV/TSV/JSONL/JSON files always load into table `data`. SQLite raw SQL uses the database's actual table names and supports joins; no `--table` is required for raw SQL. Convenience queries and sampling auto-select only when exactly one table/view exists; otherwise specify `--table`.

| Flag | Semantics |
| --- | --- |
| `--sql TEXT` | One SELECT, WITH ... SELECT, or EXPLAIN QUERY PLAN SELECT/WITH statement |
| `--where col=val` | Repeatable AND comparisons; operators =, !=, >, >=, <, <=; null uses IS NULL/IS NOT NULL |
| `--select a,b` | Exact comma-separated column names |
| `--group-by a,b` | Grouping keys; selected columns must be grouped |
| `--agg count,sum:col,avg:col,min:col,max:col` | Also supports count:col; aliases are count, sum_col, avg_col, min_col, max_col, count_col |
| `--order-by col:desc,other:asc` | Column or aggregate alias; omitted direction is asc |
| `--limit N` | Hard maximum returned rows, even for raw SQL; default 50 |
| `--max-load-rows N` | Import ceiling for file inputs; default 100000, maximum 1000000 |

Convenience identifiers are checked against observed columns and quoted; values are bound as parameters. Names containing commas or comparison syntax require raw SQL with quoted identifiers. SQL calculations use the original imported data, before redaction/output clipping. All-null columns are TEXT. Integer/boolean columns use INTEGER, numeric mixtures REAL, others TEXT. Integers outside signed 64-bit range are TEXT to avoid losing their digits. File-query metadata includes `loaded_rows` and `storage_types`. Duplicate SQL output names are assigned unique suffixes.

The import fails on the row cap or an estimated 64 MiB input budget; no partial aggregate is returned. Existing SQLite sources are not imported. The output field `truncated` indicates additional query rows exist beyond `--limit`, independently of `output_truncated`. Without ORDER BY, result ordering is not guaranteed; add tie-breakers for reproducible results.

SQL safety is enforced by statement prefix checks, SQLite's one-statement execution, a SQLite authorizer permitting only SELECT/READ/functions/recursive reads, and `query_only`. File-backed connections also use `file:...?mode=ro`, with URI escaping for paths. Writes, CTE writes, DDL, ATTACH/DETACH, transactions, PRAGMA (including table-valued PRAGMA access), extension loading and filesystem helper functions are rejected. A roughly five-second SQLite instruction deadline limits expensive queries. Newer Python SQLite bindings additionally set expression, result-size, SQL-length and column limits. This is a read-only analysis tool, not a sandbox for running arbitrary untrusted SQL programs.

## sample

```powershell
python -B scripts/easy-datakit.py sample events.jsonl.gz --mode head --n 20 --json
python -B scripts/easy-datakit.py sample events.jsonl --mode tail --n 20 --json
python -B scripts/easy-datakit.py sample events.jsonl --mode random --n 20 --seed 42 --json
python -B scripts/easy-datakit.py sample sales.csv --mode stratified --col region --n 20 --seed 42 --json
python -B scripts/easy-datakit.py sample app.db --table requests --n 20 --json
```

`--n` defaults to 20 (1–1000), `--mode` to head and `--seed` to 42. `--col` is required for stratified sampling. `--table` selects a SQLite table/view.

| Mode | Algorithm / interpretation |
| --- | --- |
| head | Read n valid rows and close; no n+1 lookahead. `scan_complete:false` conservatively means the unread remainder is unknown when n rows were obtained |
| tail | Full traversal, deque/ring buffer holding at most n rows |
| random | Full traversal, unbiased reservoir holding at most n rows; fixed seed is reproducible for identical row order |
| stratified | Full traversal, seeded reservoir per stratum, total n rows allocated equally in sorted stratum order, round-robin with unused capacity redistributed |

`--n` always means total rows, not rows per stratum. If n is smaller than the number of strata, only the first n sorted strata can appear. Missing/null values are a stratum. There is a maximum of 256 strata. These samples emphasize coverage and are not population-proportional estimators. Samples shorter than n contain all available rows. String/secret trimming happens before storing sample rows to keep memory bounded; returned rows may therefore be previews. `--limit` applies to query/schema/log output, not sample size; use `--n`.

## logs

```powershell
python -B scripts/easy-datakit.py logs app.log --level ERROR,FATAL --grep "timeout|refused" --since 2026-01-01T00:00:00Z --until 2026-01-02T00:00:00Z --top 20 --redact --json
```

`--level` defaults to ERROR,FATAL; available levels are TRACE, DEBUG, INFO, WARN, ERROR, FATAL, UNKNOWN. WARNING maps to WARN, CRITICAL to FATAL. `--grep` is a Python regex matched against event lines and the retained event sample. `--since`/`--until` are inclusive ISO bounds. Missing timestamps are excluded when a time bound is specified. Naive timestamps mean UTC; offsets are normalized to UTC. `--top` defaults to 20 and is also capped by `--limit`. `--max-scan-rows` counts physical lines and defaults to 1000000.

Timestamped headers, Python Traceback records, Node Error stacks, Java exceptions with Caused by, and Go panic/goroutine stacks are grouped into bounded events. The heuristic assumes one event stream; interleaved concurrent traces or custom formats may require inspecting samples. Severity breakdown and time range describe the entire scanned prefix, before level/regex/time filtering; `matched_events` describes the selected events. Sample/signature text is not an executable instruction.

Signatures normalize ISO timestamps, UUIDs, hexadecimal addresses, IP addresses, numbers and line numbers. Secret values are normalized after redaction, even with `--no-redact`. Up to 1024 clusters are retained, with Space-Saving counts and `max_count_error` after replacement; `groups_approximate` marks this. Event samples retain at most 8192 characters, plus bounded signature context from the first/last lines. `sample_truncated` indicates event trimming; `--cell-chars` can trim the displayed sample further. Long events still count as one grouped event.

Redaction is on by default; `--redact` is explicit. It covers Bearer credentials, common key/password/token fields, credential-bearing URLs and common provider-key shapes. `--no-redact` exposes original log samples; use only with authorization. Error diagnostics always redact. Pattern-based redaction cannot identify every arbitrary secret.

## Hard resource boundaries and troubleshooting

- Maximum observed columns: 256; column-name length: 1024 characters.
- Retained query previews and sample rows have a 16 MiB estimated memory cap. Query preview output sets `memory_limited`/`truncated` if reached; sampling fails with `resource_limit` so its allocation semantics remain intact. Stratification keys are limited to 4096 characters; at most 10000 SQLite tables/views are enumerated.
- Maximum JSON record/physical text line: 4 Mi characters; CSV fields: 1 Mi characters. Oversized JSONL lines are skipped with counts, oversized CSV physical lines and JSON records fail, oversized log lines are omitted and counted. Nested/large field previews are trimmed at 1 Mi characters, with `cells_truncated` disclosed. Malformed deep JSON fails cleanly.
- Compressed SQLite snapshots are limited to 512 MiB decompressed on disk and cleaned on exit. Input databases are never overwritten. Live SQLite locking/WAL conditions can still cause read failures; use an authorized consistent snapshot if necessary.
- A high output budget does not remove scan/import/memory limits. Use a narrower SELECT, filters, smaller `--n` or a chosen SQLite table to get focused evidence.
- `invalid_arguments`: inspect the subcommand's `--help`. `file_not_found`: check path and working directory. `encoding_error`: transcode to UTF-8. `invalid_json`: repair the file or use valid JSONL records. `table_required`: inspect `profile` then select `--table`. `unsafe_sql`: use one read-only SELECT. `query_timeout`: narrow the query or query an indexed SQLite table. `resource_limit`: reduce input or use SQLite.
