# easy-datacheck

English | [简体中文](README.zh-CN.md)

An offline Agent Skill for profiling local data, validating rows against rules, detecting PII, running read-only SQL, streaming samples, comparing datasets (including PSI drift), and grouping multiline error logs. Python >= 3.9; zero third-party runtime or test dependencies.

Agent instructions: [SKILL.md](SKILL.md). Full command reference: [COMMANDS.md](references/COMMANDS.md); error codes and exit codes: [ERRORS.md](references/ERRORS.md). Part of the [easy-skills ecosystem](https://github.com/xinghe-labs/easy-skills-hub).

## Install the Skill

**Recommended: install directly from GitHub with one command. No manual downloads from Releases are needed.**

```bash
npx skills add xinghe-labs/easy-datacheck
```

This installer uses `npx` from Node.js 22.20+ with npm. Running the installed Skill requires Python 3.9+, not Node.js.

### Release downloads (optional)

Use the [Release assets](https://github.com/xinghe-labs/easy-datacheck/releases/latest) only for manual or offline installation. To download the published files with the GitHub CLI:

```bash
gh release download --repo xinghe-labs/easy-datacheck --pattern "easy_datacheck-*.tar.gz" --pattern "easy_datacheck-*.whl" --pattern "SHA256SUMS.txt"
```

Omit the patterns for files you do not need. Add the release tag after `download` to pin a version.

| File | Purpose |
| --- | --- |
| `easy_datacheck-<version>.tar.gz` | Manual Skill installation: extract, rename the folder to `easy-datacheck`, and place it in your agent's skills directory. Keep `SKILL.md`, `scripts/`, and `references/` together. |
| `easy_datacheck-<version>-py3-none-any.whl` | Installs the Python CLI only. For offline installation, use the wheel command below. |
| `SHA256SUMS.txt` | Optional integrity checks for the wheel and packaged source. |
| `Source code (zip)` / `Source code (tar.gz)` | GitHub-generated tag snapshots; neither is needed for the installation methods above. |

## Run

The bundled CLI runs directly; no pip install or build step is needed. From this repository in PowerShell, Bash, or another shell:

```powershell
python -B scripts/easy-datacheck.py --help
python -B scripts/easy-datacheck.py doctor --json
python -B scripts/easy-datacheck.py profile sales.csv --json
python -B scripts/easy-datacheck.py profile orders.xlsx --sheet Orders --strict-privacy --json
python -B scripts/easy-datacheck.py check orders.csv --rule "not_null:id" --rule "type:amount:number" --json
python -B scripts/easy-datacheck.py check orders.xlsx --sheet Orders --rules rules.json --json
python -B scripts/easy-datacheck.py pii customers.csv --fail-on-pii --json
python -B scripts/easy-datacheck.py query sales.csv --group-by region --agg count,sum:amount --json
python -B scripts/easy-datacheck.py query orders.csv --delimiter ";" --select "id,!secret,addr_*" --json
python -B scripts/easy-datacheck.py query orders.csv --also customers.jsonl --sql "SELECT o.id, c.name FROM data o JOIN data_2 c ON c.id=o.customer_id" --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --key id --trim --ignore-case --float-tol 0.01 --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --ignore-columns "updated_at,*_ts" --drift --fail-on-drift moderate --json
python -B scripts/easy-datacheck.py sample sales.csv --mode random --n 20 --seed 42 --json
python -B scripts/easy-datacheck.py logs app.log.gz --level ERROR,FATAL --top 10 --json
python -B scripts/easy-datacheck.py logs - --format log --trace req-123 --top 10 --json
```

Use `python3` if your system does not expose `python`. Paths are resolved independently of the script location, so the skill can run from any working directory.

Optionally, install a global `easy-datacheck` command (the package still has zero runtime dependencies; direct script usage above is unchanged):

```bash
python -m pip install .
easy-datacheck doctor --json
# or install into an isolated environment:
pipx install .
```

Installing from a checkout can fetch build tooling. To install offline, run `python -m pip install --no-index --no-deps "easy_datacheck-<version>-py3-none-any.whl"` from the download directory, replacing `<version>` with the downloaded file's version. Prefer an isolated environment for the global command (`pipx install .`, or `python -m venv .venv` and `.venv/bin/python -m pip install .`); system Python installs may be blocked by OS policy.

## Commands

| Command | What it returns |
| --- | --- |
| `profile <path>` | Column types, missing values, distinct/uniqueness counts, numeric statistics (including stddev, p25/p75/p99, zero/negative counts, `outliers` IQR counts), string lengths, bottom/frequent values, value shapes, suggested roles, anomalies (including `mostly_numeric`); SQLite schema, PKs, indexes and optional table profile; log counts and time range. `--strict-privacy` hides values, numeric ranges and outliers while keeping counts (log profiles: group samples and signatures become `[STRICT_PRIVACY]`) |
| `check <path>` | Validate rows against `--rules` (JSON file, max 1 MiB, size checked before reading) or repeatable `--rule` specs (`not_null`, `unique`, `max_null_rate`, `type`, `min`, `max`, `regex`, `allowed`, `required_columns`, `min_rows`, `max_rows`); `--propose` infers a starter rule list (key-shaped column names only for `unique`; exact numeric bounds; `allowed` omitted with a warning when values exceed `--cell-chars`; bounds omitted when the scan is truncated); exits `0` on pass, `1` on rule failures, `2` on errors (a rule naming a column the input lacks is `invalid_rule` and lists the available columns) |
| `pii <path>` | Detect Luhn-valid cards, IBAN (MOD-97), CN ID (MOD 11-2), email, phone, SSN and IPv4 in tabular cells or log lines; masks examples and flags PII-named columns (including qualified names such as `user_email` or `address_line_1`); `--max-examples 0-5`, `--strict-privacy`, and `--fail-on-pii` (exit `1` when PII is found) |
| `query <path>` | Read-only SELECT/WITH/EXPLAIN results from SQLite or an in-memory `data` table; parameterized convenience filters (`=`, `!=`, `>`, `>=`, `<`, `<=`, `~`, `!~`) and aggregation (`count`, `sum/avg/min/max/count:col`, `count_distinct:col`); `--select` supports `!exclusions` and `*`/`?` globs; `--also` mounts `data_2`, `data_3`, ... for cross-file JOINs (requires `--sql`; secondary SQLite inputs must have one table); `--delimiter` overrides CSV/TSV separators; `--table` applies to SQLite inputs only (files use `data`); optional `--engine auto|sqlite|duckdb` |
| `diff <left> <right>` | Schema/row-count/type/null-rate drift between two datasets; optional `--key` row delta with redacted previews (at most 20 changed columns per row, `changed_columns_truncated` when capped); `--trim`, `--ignore-case`, `--float-tol` relax value comparisons; `--delimiter-left`/`--delimiter-right` set input separators; `--ignore-columns` (names or `fnmatch` globs) excludes columns from keyed comparisons and drift; `--drift` computes PSI/category drift (columns with fewer than 100 values on either side are flagged `insufficient_sample` instead of escalating), `--fail-on-drift` (any/moderate/major) exits `1` at or above the threshold; keyed rows spill to a temporary SQLite file past 64 MiB instead of failing (`key_store: memory|disk`) |
| `sample <path>` | Streaming head, ring-buffer tail, seeded reservoir random, or equal-allocation stratified samples |
| `logs <path>` | Severity breakdown and normalized Python/Node/Java/Go stack clusters, including Go slash/CLF timestamps and single-line JSON logs; `Error: ...` stack lines stay inside an open ERROR/FATAL event; oversized lines are counted instead of becoming events (an oversized header leaves the previous event intact, an oversized continuation marks the interrupted event `sample_truncated`); `logs -` reads bounded stdin, access-log status codes map to severity, `first_error`/Java `root_cause` summarize failures, `--trace` adds a cross-severity timeline, `--also` scans rotated shards; secrets redacted by default |
| `doctor` | Runtime health |

Inputs: CSV, TSV, JSONL/NDJSON, JSON arrays/objects, SQLite/DB, LOG/TXT, XLSX, and Parquet, including `.gz` variants (`.parquet.gz` is extracted to a bounded temporary snapshot; `.parquet` requires the optional `duckdb` package). `--delimiter` overrides CSV/TSV separators with one character, `tab` or `\t` (`diff` uses `--delimiter-left`/`--delimiter-right`). XLSX is read with a stdlib-only ZIP/XML reader and a 64 MiB decompressed XML entry cap; use `--sheet` (or `--sheet-left`/`--sheet-right` for `diff`) to choose a worksheet; spreadsheet error cells (`#DIV/0!`, `#N/A`) are read as null and counted in `error_cells`. Text encoding detection probes the first 64 KiB for UTF-8 BOM, UTF-16 BOM or GB18030 (including GBK). Later decoding failures are reported explicitly. Nested JSON values are rendered as JSON text; scalar array/JSONL elements use a `value` column.

## CI gates

Use `--require-complete` so `check`, `pii`, and `diff` cannot pass on a partial scan. It also rejects malformed input, clipped input cells, spreadsheet errors, ambiguous keys in keyed diffs, and insufficient or approximate drift when drift is requested. Read `coverage_complete` and `coverage_issues` to distinguish incomplete coverage from a failed rule or a finding.

```powershell
python -B scripts/easy-datacheck.py check orders.xlsx --rule "not_null:id" --rule "unique_raw:id" --require-complete --json
python -B scripts/easy-datacheck.py pii customers.csv --fail-on-pii --require-complete --json
python -B scripts/easy-datacheck.py diff previous.csv current.csv --key id --strict-privacy --require-complete --json
```

Keyed diffs preserve the original key type and text (`001` and `1` are distinct), and exclude missing or duplicate keys from the row-level comparison. High-cardinality categorical drift uses shared hash buckets and reports when the result is approximate. PII scanning recognizes common Chinese headers such as `客户姓名` and `家庭住址`, but a clear scan is not a guarantee of anonymity. See [complete results for automation](references/ERRORS.md#complete-results-for-automation) and the [error-code table](references/ERRORS.md) for exit codes and troubleshooting.

Use `unique_raw` for the same literal key semantics in `check`; `unique` still compares normalized values. For shared CI reports, `diff --strict-privacy` keeps the comparison counts and schema but suppresses key, row and category values. It cannot be combined with `--float-tol`.

## Bounded and read-only

Every result is UTF-8 JSON; `--json` makes this contract explicit. Errors also produce JSON with `ok:false`, diagnostics on stderr, and exit status 2. Help exits 0. `check` additionally exits `1` when at least one rule fails: stdout keeps `ok:true` and `passed:false` with per-rule evidence, and stderr stays empty. A rule naming a column the input does not contain is `invalid_rule` (exit 2, `ok:false`) rather than a failed rule; the message lists the available columns (truncated after 20). When `--max-scan-rows` truncates the scan before a JSONL/JSON key appears, that rule is not rejected: `unverified_columns` and `warnings` report it and the rule fails as a data violation (exit 1). `pii --fail-on-pii` and `diff --fail-on-drift` follow the same convention: exit `1` on findings/drift, `ok:true` on stdout, empty stderr. Sources are never edited. Queries are protected by a SQL authorizer, `PRAGMA query_only = ON` and, for SQLite files, `mode=ro`; the DuckDB engine accepts only read-only SELECT/WITH/EXPLAIN, rejects `EXPLAIN ANALYZE`, replacement scans and file/extension/nested-SQL table functions (including quoted names), keeps extension auto-install disabled, and after setup allows DuckDB to open only the input files. `--table` applies only to SQLite inputs and `--sheet` only to XLSX inputs; other combinations are `invalid_arguments`. Unexpected exceptions still return a structured `internal_error` JSON envelope.

Defaults: 20,000 output characters, 200 characters per string, 50 returned query rows/schema entries, 100,000 profiled rows and 100,000 imported query rows. `--max-chars` caps the entire JSON response including its newline; the serializer always keeps it valid. Check truncation and approximation flags before drawing conclusions. Quantiles use a bounded reservoir above 4,096 numeric values; distinct counts cap at 2,048 values. More limits and exact semantics are in [COMMANDS.md](references/COMMANDS.md).

File queries fail when their import exceeds 100,000 rows (configurable up to 1,000,000) or an estimated 64 MiB. `query --also` loads every source under one shared row/byte budget into `data`, `data_2`, ... and returns `tables_loaded`; it requires `--sql`, and secondary SQLite sources must contain one table/view. For larger exact queries, use an existing SQLite database. DuckDB mode registers one view per source and rejects formats such as XLSX with `unsupported_operation` (use `--engine sqlite`). Logs default to scanning at most 1,000,000 lines; `logs --also` applies that shared cap across all shard paths. Profile defaults to 100,000 rows/lines. Sampling traverses the source except in head mode. Stratified samples balance strata and do not estimate population proportions. The DuckDB engine interrupts queries after about 5 seconds, requires UTF-8 CSV/TSV input, and attaches compressed SQLite/Parquet through temporary local snapshots. SQLite table scans (`profile --table`, `check`, `pii`, `diff`, `sample`) have no query timer; `query` and SQLite schema counts keep the 5-second deadline.

`check` scans at most `--max-scan-rows` (default 100,000) and marks `truncated:true` when another valid row exists beyond the cap; rule verdicts then describe the scanned scope. `unique` keeps SHA-256 digests under a 32 MiB budget and fails with `resource_limit` when exceeded. Failing examples are bounded by `--max-examples` (0–5, default 3). `--max-examples 0` or `--strict-privacy` suppresses values with `examples: []` and `examples_suppressed:true`; secret-named columns stay `[REDACTED]`.

Secret redaction is enabled in normal outputs and errors. `logs --no-redact` deliberately exposes original log samples; obtain authorization before using it. Pattern matching does not guarantee removal of every possible secret. Redaction and output truncation do not change SQL calculations.

## Verify offline

```powershell
python -B -m unittest discover -s tests -v
```

See [Agent scenario evaluation](references/EVALUATION.md) (with [recorded results](references/EVALUATION_RESULTS.md)) for blind natural-language tasks and [performance benchmarks](references/BENCHMARKS.md) for reproducible timing and peak memory.

If the optional workspace verifier is available at the path below:

```powershell
node ../scripts/verify-ecosystem.mjs --skill .
```

CI runs the standard-library suite on Windows, macOS and Ubuntu with Python 3.9 and 3.11. The suite needs no network, credentials or database service; build smoke tests and the optional DuckDB job are separate. The source archive contains the standalone skill, and the wheel supplies the same CLI. See [release verification](references/RELEASE.md). License: [MIT](LICENSE).
