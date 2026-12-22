# query reference

See [COMMANDS.md](COMMANDS.md) for the common interface, formats, limits and [ERRORS.md](ERRORS.md) for error codes. Examples run from the skill directory.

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

`--engine auto|sqlite|duckdb` defaults to `auto`. `auto`/default file queries use in-memory SQLite and never import duckdb. `.parquet` selects duckdb in auto mode (or use `--engine duckdb`). If duckdb is unavailable, query fails with `optional_dependency_missing` and install guidance; no packages are auto-installed. `engine_used` is included when DuckDB runs (including auto mode on Parquet), when `--engine sqlite` is passed explicitly, and in the `--also` SQLite path; the default single-source auto SQLite path omits it. The DuckDB engine interrupts a query after about 5 seconds, accepts only UTF-8 CSV/TSV sources (other encodings return `encoding_error`), and reads `.sqlite.gz` and `.parquet.gz` through bounded temporary snapshots. Non-`.gz` files are read in place without copying. DuckDB extension auto-install and auto-load are disabled, so `--engine duckdb` on SQLite requires the local `sqlite` extension; otherwise the result is `optional_dependency_missing` with `--engine sqlite` guidance. `.parquet.gz` requires the optional `duckdb` package just like `.parquet`.

`--table` applies only to SQLite inputs. CSV/TSV/JSONL/JSON/Parquet files always load into the table named `data`; passing `--table data` is accepted, and any other value is `invalid_arguments`. SQLite raw SQL uses the database's actual table names and supports joins; no `--table` is required. With `--engine duckdb`, a SQLite database is attached as `srcdb`; `data` is a view of `--table` or the sole table, and raw SQL can query `srcdb.<table>` without `--table`. Convenience queries and sampling auto-select only with exactly one table/view; otherwise specify `--table`. `--sheet` applies only to XLSX inputs; other inputs are rejected with `invalid_arguments`.

`--delimiter CHAR` overrides the CSV/TSV separator for `query` (one character, or `tab`/`\t`); it is also forwarded to DuckDB `read_csv_auto`.

### Convenience flags

Use either `--sql` or convenience flags. With `--sql`, combining convenience flags raises `conflicting_options`.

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

`--select` resolves each item against observed columns: an exact name matches first, otherwise `fnmatch` globs (`*`, `?`) expand in column order without duplicates. Items prefixed with an exclamation mark (for example `!secret`) are exclusions; when every item is an exclusion the selection starts from all columns. An item matching nothing raises `unknown_column`; excluding every column raises `invalid_query`. Names containing commas or comparison syntax require raw SQL with quoted identifiers.

Convenience identifiers are checked against observed columns and quoted; values are bound as parameters. `~`/`!~` lowercase the raw value and the column (via `CAST(... AS TEXT)`), bind `%value%` and escape `\`, `%` and `_`. SQL calculations use the original imported data, before redaction/output clipping. All-null columns are TEXT. Integer/boolean columns use INTEGER, numeric mixtures REAL, others TEXT. Integers outside signed 64-bit range stay exact as TEXT; convenience filters, ordering and numeric aggregates on such a column compare it as REAL, which orders every magnitude correctly but is exact only up to 2^53. Use raw SQL for exact big-integer equality. File-query metadata includes `loaded_rows` and `storage_types`. Duplicate output names get `_2`, `_3`, ... suffixes in both engines, and duplicate CSV/TSV headers are named like the SQLite loader (`a`, `a_2`, ...).

The import fails on the row cap or an estimated 64 MiB input budget; no partial aggregate is returned. Existing SQLite sources are not imported. The output field `truncated` indicates additional query rows exist beyond `--limit`, independently of `output_truncated`. Without ORDER BY, result ordering is not guaranteed; add tie-breakers for reproducible results.

### Cross-file JOINs with `--also`

`--also PATH` is repeatable and requires `--sql`. Sources are mounted in order as `data` (the positional path), then `data_2`, `data_3`, ... so one statement can JOIN files of different formats:

```powershell
python -B scripts/easy-datacheck.py query orders.csv --also customers.jsonl --also regions.xlsx --sql "SELECT o.id, c.name, r.region FROM data o JOIN data_2 c ON c.id=o.customer_id LEFT JOIN data_3 r ON r.id=c.region_id" --json
```

SQLite mode (`auto`/`sqlite`) loads every source into one `:memory:` database and enforces a single shared `--max-load-rows` total row cap and 64 MiB estimated load budget before setting `query_only` and running the read-only authorizer. DuckDB mode (`--engine duckdb`, or `auto` when any source is `.parquet`) registers `CREATE VIEW data_N AS ...` per source and rejects unsupported formats such as `.xlsx` with `unsupported_operation` suggesting `--engine sqlite`. Results add `tables_loaded`: per-table row counts in SQLite mode, or source paths in DuckDB mode. Without `--also` the response is unchanged.

`--table` and `--sheet` apply to the primary input only; `--delimiter` applies to every CSV/TSV source, primary and `--also` alike. A secondary SQLite source must contain exactly one table/view (`table_required` otherwise, naming the `data_N` mount); export the needed table to CSV/JSONL when it has several. Secondary XLSX sources use their first worksheet.

### SQL safety

SQL safety is enforced by statement prefix checks, SQLite's one-statement execution, a SQLite authorizer permitting only SELECT/READ/functions/recursive reads, and `query_only`. File-backed connections also use `file:...?mode=ro`, with URI escaping for paths. Writes, CTE writes, DDL, ATTACH/DETACH, transactions, PRAGMA (including table-valued PRAGMA access), extension loading and filesystem helper functions are rejected. A roughly five-second SQLite instruction deadline limits expensive queries. Newer Python SQLite bindings additionally set expression, result-size, SQL-length and column limits.

The DuckDB engine tokenizes SQL first (nested comments; quoted identifiers in double quotes or backticks). Only one SELECT, WITH ... SELECT or EXPLAIN statement is allowed, and `EXPLAIN ANALYZE` is rejected because it executes the statement. Replacement scans are rejected when a string literal or file-like quoted name appears in a table position (after `FROM`/`JOIN`/comma). Direct file/extension/nested-SQL functions are rejected by name even when quoted or schema-qualified: `read_*`, `parquet_*`, `sqlite_*`, `duckdb_*`, `pragma_*`, external `*_scan` helpers, `json_execute_serialized_sql`, `glob`, `getenv`, `url`, `sniff_csv`, `query`, `query_table`. Ordinary functions such as `replace()` and columns named `set`, `load` or `call` remain legal. Views then lock DuckDB to the exact input files (`allowed_paths`, `enable_external_access=false`), so other local files stay unreadable even if a query slips past; older builds get the static checks only. This is a read-only analysis tool, not a sandbox for running arbitrary untrusted SQL programs.
