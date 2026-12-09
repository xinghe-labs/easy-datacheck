# easy-datacheck

English | [简体中文](README.zh-CN.md)

An offline Agent Skill for profiling local data, running read-only SQL, streaming samples, and grouping multiline error logs. Python >= 3.9; zero third-party runtime or test dependencies.

Part of the [easy Agent Skills ecosystem](https://github.com/xinghe-labs/easy-skills-hub). Agent instructions: [SKILL.md](SKILL.md). Full command reference: [COMMANDS.md](references/COMMANDS.md).

## Run

Clone or copy this repository, or install the skill through the ecosystem:

```bash
npx skills add xinghe-labs/easy-datacheck
```

The bundled CLI runs directly; no pip install or build step is needed. From this repository in PowerShell, Bash, or another shell:

```powershell
python -B scripts/easy-datacheck.py --help
python -B scripts/easy-datacheck.py doctor --json
python -B scripts/easy-datacheck.py profile sales.csv --json
python -B scripts/easy-datacheck.py query sales.csv --group-by region --agg count,sum:amount --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --key id --json
python -B scripts/easy-datacheck.py sample sales.csv --mode random --n 20 --seed 42 --json
python -B scripts/easy-datacheck.py logs app.log.gz --level ERROR,FATAL --top 10 --json
```

Use `python3` if your system does not expose `python`. Paths are resolved independently of the script location, so the skill can run from any working directory.

Optionally, install a global `easy-datacheck` command (the package still has zero runtime dependencies; direct script usage above is unchanged):

```bash
pip install --no-build-isolation -e .
easy-datacheck doctor --json
# or install into an isolated environment:
pipx install .
```

## Commands

| Command | What it returns |
| --- | --- |
| `profile <path>` | Column types, missing values, distinct/uniqueness counts, numeric statistics (including stddev and p25/p75/p99), string lengths, anomalies, frequent values; SQLite schema, PKs, indexes and optional table profile; log counts and time range |
| `query <path>` | Read-only SELECT/WITH/EXPLAIN results from SQLite or an in-memory `data` table; parameterized convenience filters (`=`, `!=`, `>`, `>=`, `<`, `<=`, `~`, `!~`) and aggregation (`count`, `sum/avg/min/max/count:col`, `count_distinct:col`); optional `--engine auto|sqlite|duckdb` (duckdb loaded only when needed) |
| `diff <left> <right>` | Schema/row-count/type/null-rate drift between two datasets; optional `--key` row delta with redacted previews (at most 20 changed columns per row, `changed_columns_truncated` when capped) |
| `sample <path>` | Streaming head, ring-buffer tail, seeded reservoir random, or equal-allocation stratified samples |
| `logs <path>` | Severity breakdown and normalized Python/Node/Java/Go stack clusters, including Go slash/CLF timestamps and single-line JSON logs; `--also` scans rotated shards; secrets redacted by default |
| `doctor` | Runtime health |

Inputs: CSV, TSV, JSONL/NDJSON, JSON arrays/objects, SQLite/DB, LOG/TXT, and Parquet, including `.gz` variants (`.parquet` requires the optional `duckdb` package). Text encoding detection probes the first 64 KiB for UTF-8 BOM, UTF-16 BOM or GB18030 (including GBK). Later decoding failures are reported explicitly. Nested JSON values are rendered as JSON text; scalar array/JSONL elements use a `value` column.

## Bounded and read-only

Every result is UTF-8 JSON; `--json` makes this contract explicit. Errors also produce JSON with `ok:false`, diagnostics on stderr, and exit status 2. Help exits 0. Sources are never edited. Queries are protected by a SQL authorizer, `PRAGMA query_only = ON` and, for SQLite files, `mode=ro`.

Defaults: 20,000 output characters, 200 characters per string, 50 returned query rows/schema entries, 100,000 profiled rows and 100,000 imported query rows. `--max-chars` caps the entire JSON response including its newline; the serializer always keeps it valid. Check truncation and approximation flags before drawing conclusions. Quantiles use a bounded reservoir above 4,096 numeric values; distinct counts cap at 2,048 values. More limits and exact semantics are in [COMMANDS.md](references/COMMANDS.md).

File queries fail when their import exceeds 100,000 rows (configurable up to 1,000,000) or an estimated 64 MiB. For larger exact queries, use an existing SQLite database. Logs default to scanning at most 1,000,000 lines; `logs --also` applies that shared cap across all shard paths. Profile defaults to 100,000 rows/lines. Sampling traverses the source except in head mode. Stratified samples balance strata and do not estimate population proportions. The DuckDB engine interrupts queries after about 5 seconds, requires UTF-8 CSV/TSV input, and attaches compressed SQLite through a temporary local snapshot.

Secret redaction is enabled in normal outputs and errors. `logs --no-redact` deliberately exposes original log samples; obtain authorization before using it. Pattern matching does not guarantee removal of every possible secret. Redaction and output truncation do not change SQL calculations.

## Verify offline

```powershell
python -B -m unittest discover -s tests -v
```

In an `easy` ecosystem checkout with the sibling verifier available:

```powershell
node ../scripts/verify-ecosystem.mjs --skill .
```

CI runs the offline suite on Windows, macOS and Ubuntu with Python 3.9 and 3.11. No network, API credentials, database service or third-party Python packages are used by the tests. The source distribution is a standalone skill directory; the optional pip/pipx entrypoint is only a convenience wrapper. License: [MIT](LICENSE).
