# easy-datacheck command reference

Reference examples run from the skill directory. To run from your data directory, use an absolute path to the script. Input paths resolve relative to the current working directory; quote paths with spaces or Chinese characters. Python 3.9+ and the standard library suffice for core commands; Parquet uses optional DuckDB.

Load command details only as needed:

- [PROFILE_QUERY.md](PROFILE_QUERY.md): `profile`, `query`, `diff`, `check` and `pii` flags, rule specs, examples, approximations, and SQL safety.
- [SAMPLE_LOGS.md](SAMPLE_LOGS.md): `sample` and `logs` flags, sampling semantics, redaction, and stack clustering.

## Locate the bundled CLI

Prefer the directory containing the `SKILL.md` that was loaded. If that path is unknown, look for `scripts/easy-datacheck.py` in the repository checkout, `./easy-datacheck`, or the local installation under `~/.agents/skills/easy-datacheck`, `~/.claude/skills/easy-datacheck`, or `~/.codex/skills/easy-datacheck`. OpenCode commonly uses `~/.config/opencode/skills/easy-datacheck`.

Use the resolved script path with the interpreter on `PATH`; substitute `python3` if that is the local command. Run a health probe when diagnosing setup or checking whether DuckDB is present:

```bash
python -B "/absolute/skill/path/scripts/easy-datacheck.py" doctor --json
```

```powershell
python -B (Join-Path $SkillDir 'scripts/easy-datacheck.py') doctor --json
```

In PowerShell, set `$SkillDir` to the resolved skill directory first. The script works from the data directory without `pip install` or a build. Install no optional dependency without user approval.

## Common interface

```powershell
python -B scripts/easy-datacheck.py --help
python -B scripts/easy-datacheck.py profile --help
python -B scripts/easy-datacheck.py --version
python -B scripts/easy-datacheck.py doctor --json
```

`--version` prints `easy-datacheck <version>` and exits 0.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--json` | JSON output always | Explicit machine-readable UTF-8 output; diagnostics go to stderr |
| `--max-chars N` | 20000 | Whole response character limit, including newline; 256–1000000 |
| `--cell-chars N` | 200 | Maximum display string/key length; 16–8192. Verdict fields and error codes are exempt |
| `--limit N` | 50 | Query result rows, log groups and SQLite schema entries; 1–1000 |

Common flags work before or after the subcommand; the latter value wins. `--help` exits 0 and prints usage. Commands return JSON even without `--json`. A normal envelope has `ok`, `skill`, `command`, command-specific fields and `output_truncated`. The total character budget takes precedence over detailed output: lists/dictionaries may be shortened or replaced by a minimal success/error envelope. Always inspect the actual returned fields. `rows_returned`/`groups_returned` describe the rows/groups remaining after budget trimming.

Success exits 0. Input, argument, SQL and safety failures exit 2 with:

```json
{"ok":false,"skill":"easy-datacheck","command":"query","error":{"code":"unsafe_sql","message":"Only SELECT, WITH ... SELECT, and EXPLAIN QUERY PLAN are allowed."},"output_truncated":false}
```

`check` is the deliberate exception: it exits `0` when every rule passes, `1` when at least one rule fails, and `2` on invalid rules or input/runtime errors. A rule-failure run still prints `ok:true`, `passed:false` and per-rule evidence to stdout; stderr stays empty. Treat exit `1` as a completed validation with findings, not as a tool failure. A rule naming a column the input does not contain is `invalid_rule` (exit `2`, `ok:false`), not a failed rule; its message lists the available columns, truncated after 20. When `--max-scan-rows` truncates the scan before a JSONL/JSON key appears, such a rule is reported through `unverified_columns` and a `warnings` entry and fails as a data violation (exit `1`) instead of being rejected. `pii --fail-on-pii` (PII detected) and `diff --fail-on-drift` (drift at/above threshold) use the same `1`-with-`ok:true`/empty-stderr convention.
`check --strict-malformed` also exits `1` when the reader skipped malformed rows or found XLSX error cells; the per-rule `results` and the `data_integrity` block stay in stdout either way.

### Complete results for automation

Add `--require-complete` to `check`, `pii`, or `diff` to reject an incomplete result with exit `1`, `ok:true`, and no stderr. `coverage_complete` and `coverage_issues` distinguish a coverage failure from a finding. The flag checks for `scan_truncated`, `malformed_rows`, `cells_truncated`, `error_cells`, or `oversized_lines`. `diff --key` also checks `duplicate_keys` and `missing_keys`; when drift is requested, `diff` also checks `drift_insufficient_sample` and `drift_approximate`. For a rule check, a coverage failure sets `passed:false` without changing the individual rule verdicts.

`--require-complete` does not replace `--fail-on-pii` or `--fail-on-drift`; combine them to require both complete coverage and a passing verdict. An exit `0` from a PII scan means no enabled detector or column heuristic triggered, not that the dataset is anonymous. A bounded output preview (`output_truncated`, `findings_truncated`, `--limit`) is separate from scan coverage. Non-empty XLSX cells beyond the first non-empty row's header width are omitted and counted in `cells_truncated`; extend the header to cover those cells before re-running.

At the minimum output budget, the CLI retains `ok`, the exact `error.code` on errors, and the verdicts present for the selected operation: `passed`, `has_pii`, `drift_detected` and `coverage_complete`/`coverage_issues`. These are not shortened by `--cell-chars`. `drift_severity`, `key_comparison_complete` and envelope metadata may be omitted if they cannot fit. Use the process exit status to determine whether the chosen gate (including its severity threshold) failed.

Interrupts exit 130. Error messages are always redacted, including when `logs --no-redact` is used. A closed stdout pipe ends quietly. Output is JSON rather than a formatted terminal table so agents do not have to parse presentation text.

`doctor` reports `runtime`, `platform` and `optional_accelerators.duckdb.available`. The optional probe checks module discoverability without importing DuckDB; probe failures report false. DuckDB is not required, and discoverability does not verify that it can run.

## Formats and encoding

| Extensions | Interpretation |
| --- | --- |
| `.csv`, `.tsv` | Header row required; comma/tab delimiter, overridable with `--delimiter CHAR` (one character, `tab` or `\t`); `diff` uses `--delimiter-left`/`--delimiter-right`; quoted multiline fields supported |
| `.jsonl`, `.ndjson` | One JSON value per nonblank physical line |
| `.json` | A root array streamed record by record, or one root object interpreted as one row |
| `.sqlite`, `.db` | Tables/views in a read-only SQLite connection |
| `.parquet` | Columnar input for `profile`, `sample`, `diff`, `check` and `query`; requires the optional `duckdb` package |
| `.xlsx` | First worksheet by default; use `--sheet` (or `--sheet-left`/`--sheet-right` for `diff`); stdlib-only ZIP/XML reader with a 64 MiB decompressed XML entry cap |
| `.log`, `.txt` | Plain logs for profile/logs commands; `logs -` reads bounded stdin |
| Any above + `.gz` | Decompress on the fly; SQLite uses a temporary read-only snapshot |

Extensions are case-insensitive. `--delimiter` applies to CSV/TSV readers for `profile`, `check`, `query` and `sample` (and to DuckDB `read_csv_auto`); a multi-character value or a CR/LF raises `invalid_arguments`. Text detection checks a maximum of 64 KiB with incremental decoders: UTF-8 BOM, UTF-16 BOM (LE/BE), UTF-8, then GB18030 (GBK compatible). Pure ASCII is UTF-8. UTF-16 with a BOM is decoded as `utf-16` by the same readers used for CSV/TSV/JSONL/JSON/logs. Encoding detection is heuristic; a later invalid byte causes `encoding_error` rather than silent replacement. Unsupported encodings need transcoding. CSV dialect selection is explicit by extension, not guessed. Parquet is only readable when `duckdb` is installed; no package is installed automatically. XLSX values are read from worksheet XML (shared, inline, numeric, boolean and error cells); the first non-empty row is the header and `null`/error cells count as null. Each decompressed XML entry is capped at 64 MiB and the archive is read in streaming order.

Blank CSV/JSONL lines are ignored. Ragged/broken CSV records and invalid/oversized JSONL lines are skipped, counted in `malformed_rows` and described by bounded `warnings`. A broken multiline CSV record can consume the remainder of that record. Invalid root JSON is a hard error when reached. Head/limited scans intentionally do not validate the unread remainder. Empty/duplicate CSV headers get unique names; JSON keys are the union of observed keys. Missing keys count as null. Nested values become JSON text; scalar JSONL/array elements use column `value`. SQLite BLOBs are displayed as hex. After the XLSX header, rows with spreadsheet errors are retained even if every read value is null. `check` reports `malformed_rows` and `error_cells` in `data_integrity` and rejects nonzero counts with `--strict-malformed` or `--require-complete`.

## Hard resource boundaries and troubleshooting

- Maximum observed columns: 256; column-name length: 1024 characters.
- `check` rules files are capped at 1 MiB. `unique` keeps SHA-256 digests under a 32 MiB budget and raises `resource_limit` when exceeded. At most 5 failing examples per rule are retained (`--max-examples 0-5`, default 3). `pii` retains at most 1000 findings; `diff --drift` keeps per-column numeric reservoirs (4,096 values) and category counters (256 categories); `diff --key` holds keyed rows in memory up to 64 MiB and then spills them to a temporary SQLite file that is removed when the diff finishes.
- Retained query previews and sample rows have a 16 MiB estimated memory cap. Query preview output sets `memory_limited`/`truncated` if reached; sampling fails with `resource_limit` so its allocation semantics remain intact. Stratification keys are limited to 4096 characters; at most 10000 SQLite tables/views are enumerated.
- Maximum JSON record/physical text line: 4 Mi characters; CSV fields: 1 Mi characters. Oversized JSONL lines are skipped with counts, oversized CSV physical lines and JSON records fail, oversized log lines are omitted and counted. Nested/large field previews are trimmed at 1 Mi characters, with `cells_truncated` disclosed. Malformed deep JSON fails cleanly.
- Compressed SQLite snapshots are limited to 512 MiB decompressed on disk and cleaned on exit. Input databases are never overwritten. Live SQLite locking/WAL conditions can still cause read failures; use an authorized consistent snapshot if necessary.
- A high output budget does not remove scan/import/memory limits. Use a narrower SELECT, filters, smaller `--n` or a chosen SQLite table to get focused evidence.
- `invalid_arguments`: inspect the subcommand's `--help`; `--delimiter` must be one character (or `tab`/`\t`). `file_not_found`: check path and working directory. `encoding_error`: transcode to UTF-8 (or provide a BOM-marked UTF-16 file). `invalid_json`: repair the file or use valid JSONL records. `invalid_rule`: fix the `--rule` shorthand/JSON object or the `--rules` file; syntax is validated before any row is read, and every rule `column` must exist in the input — the message lists the available columns (truncated after 20), so a mistyped name is corrected from the error itself (JSONL/JSON keys are only known after the scan; when `--max-scan-rows` truncates the scan, an unobserved rule column is reported as `unverified_columns` plus a warning and fails as a data violation instead). `unknown_sheet`: inspect `sheets` in a profile result and choose `--sheet`. `table_required`: inspect `profile` then select `--table`. `unknown_column`/`invalid_query`: fix `--select`/`--where` names, or note that `--select` patterns/exclusions left no columns. `conflicting_options`: `query --also` requires `--sql` and cannot mix `--sql` with convenience flags. `unsafe_sql`: use one read-only SELECT. `query_timeout`: narrow the query or query an indexed SQLite table. `unsupported_operation`: that format is not readable by the chosen engine (for example XLSX in DuckDB mode); use `--engine sqlite`. `optional_dependency_missing`: install `duckdb` in an authorized environment or choose a supported tabular/SQLite input. `resource_limit`: reduce input, lower `--max-scan-rows`, or use SQLite.
