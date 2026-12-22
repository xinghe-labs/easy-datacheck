# easy-datacheck command reference

Reference examples run from the skill directory. To run from your data directory, use an absolute path to the script. Input paths resolve relative to the current working directory; quote paths with spaces or Chinese characters. Python 3.9+ and the standard library suffice for core commands; Parquet uses optional DuckDB.

Load command details only as needed:

- [PROFILE.md](PROFILE.md): `profile` flags, column statistics, SQLite schema and strict privacy.
- [QUERY.md](QUERY.md): `query` flags, convenience filters/aggregates, `--also` JOINs, engines and SQL safety.
- [DIFF.md](DIFF.md): `diff` keyed comparisons, `--ignore-columns` and PSI drift.
- [CHECK.md](CHECK.md): `check` rule specs, `--propose`, results and exit codes.
- [PII.md](PII.md): `pii` detectors, column heuristics and masking.
- [SAMPLE_LOGS.md](SAMPLE_LOGS.md): `sample` and `logs` flags, sampling semantics, redaction, stack clustering.
- [ERRORS.md](ERRORS.md): exit codes, the complete error-code table and troubleshooting.

## Locate the bundled CLI

Prefer the directory containing the `SKILL.md` that was loaded. If that path is unknown, look for `scripts/easy-datacheck.py` in the repository checkout, `./easy-datacheck`, or the local installation under `~/.agents/skills/easy-datacheck`, `~/.claude/skills/easy-datacheck`, `~/.codex/skills/easy-datacheck`, or `~/.config/opencode/skills/easy-datacheck` (OpenCode).

```bash
SKILL_DIR="${SKILL_DIR:-}"
for candidate in "${SKILL_DIR:-.}" "$HOME/.agents/skills/easy-datacheck" "$HOME/.claude/skills/easy-datacheck" "$HOME/.codex/skills/easy-datacheck" "$HOME/.config/opencode/skills/easy-datacheck"; do
  if [ -f "$candidate/scripts/easy-datacheck.py" ]; then SKILL_DIR="$candidate"; break; fi
done
[ -n "$SKILL_DIR" ] || { echo "easy-datacheck skill directory not found" >&2; exit 2; }
PYTHON=python
command -v "$PYTHON" >/dev/null 2>&1 || PYTHON=python3
"$PYTHON" -B "$SKILL_DIR/scripts/easy-datacheck.py" doctor --json
```

```powershell
python -B (Join-Path $SkillDir 'scripts/easy-datacheck.py') doctor --json
```

In PowerShell, set `$SkillDir` to the resolved skill directory first. Use the interpreter on `PATH`; substitute `python3` for `python` when needed. The script works from the data directory without `pip install` or a build. Install no optional dependency without user approval.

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
| `--limit N` | 50 | Query result rows, log groups, trace timeline and SQLite schema entries; 1–1000. Rejected by `check`, `pii`, `sample` and `doctor` |
| `--format NAME` | inferred | `csv`, `tsv`, `jsonl`, `json` or `log`; required for stdin `-` except `logs`, which accepts only `log` and defaults to it |
| `--table NAME` | auto | SQLite table/view; rejected for non-SQLite inputs (`query` also accepts `data` for file inputs) |
| `--sheet NAME` | first sheet | XLSX worksheet; rejected for non-XLSX inputs |

Common flags work before or after the subcommand; the latter value wins. `--help` exits 0 and prints usage. Commands return JSON even without `--json`. A normal envelope has `ok`, `skill`, `command`, command-specific fields and `output_truncated`. The total character budget takes precedence over detailed output: lists/dictionaries may be shortened or replaced by a minimal success/error envelope. Always inspect the actual returned fields. `rows_returned`/`groups_returned` describe the rows/groups remaining after budget trimming.

Success exits 0. Input, argument, SQL and safety failures exit 2 with an error envelope; the full list of error codes is in [ERRORS.md](ERRORS.md).

`check` is the deliberate exception: it exits `0` when every rule passes, `1` when at least one rule fails, and `2` on invalid rules or input/runtime errors. A rule-failure run still prints `ok:true`, `passed:false` and per-rule evidence to stdout; stderr stays empty. Treat exit `1` as a completed validation with findings, not as a tool failure. `pii --fail-on-pii` (PII detected) and `diff --fail-on-drift` (drift at/above threshold) use the same `1`-with-`ok:true`/empty-stderr convention. `check --strict-malformed` also exits `1` when the reader skipped malformed rows or found XLSX error cells; the per-rule `results` and the `data_integrity` block stay in stdout either way.

For `--require-complete` coverage gates, `coverage_complete`/`coverage_issues` semantics and the minimum-budget envelope, see [complete results for automation](ERRORS.md#complete-results-for-automation). Interrupts exit 130. Error messages are always redacted, including when `logs --no-redact` is used. A closed stdout pipe ends quietly. Output is JSON rather than a formatted terminal table so agents do not have to parse presentation text. An unexpected exception type is still reported as a structured `internal_error` JSON envelope (exit 2), never a traceback.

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
| `.log`, `.txt` | Plain logs for `profile`, `logs` and `pii`; `logs -` reads bounded stdin |
| Any above + `.gz` | Text formats decompress on the fly; SQLite and Parquet use a bounded (512 MiB) temporary read-only snapshot |

Extensions are case-insensitive. `--delimiter` applies to CSV/TSV readers for `profile`, `check`, `query` and `sample` (and to DuckDB `read_csv_auto`); a multi-character value or a CR/LF raises `invalid_arguments`. Text detection checks a maximum of 64 KiB with incremental decoders: UTF-8 BOM, UTF-16 BOM (LE/BE), UTF-8, then GB18030 (GBK compatible). Pure ASCII is UTF-8. UTF-16 with a BOM is decoded as `utf-16` by the same readers used for CSV/TSV/JSONL/JSON/logs. Encoding detection is heuristic; a later invalid byte causes `encoding_error` rather than silent replacement. Unsupported encodings need transcoding. CSV dialect selection is explicit by extension, not guessed. Parquet (including `.parquet.gz`) is only readable when `duckdb` is installed; no package is installed automatically. XLSX values are read from worksheet XML (shared, inline, numeric, boolean and error cells); the first non-empty row is the header and `null`/error cells count as null. Each decompressed XML entry is capped at 64 MiB and the archive is read in streaming order.

Blank CSV/JSONL lines are ignored. Ragged/broken CSV records and invalid/oversized JSONL lines are skipped, counted in `malformed_rows` and described by bounded `warnings`. A broken multiline CSV record can consume the remainder of that record. Invalid root JSON is a hard error when reached. Head/limited scans intentionally do not validate the unread remainder. Empty/duplicate CSV headers get unique names; JSON keys are the union of observed keys. Missing keys count as null. Nested values become JSON text; scalar JSONL/array elements use column `value`. SQLite BLOBs are displayed as hex. After the XLSX header, rows with spreadsheet errors are retained even if every read value is null. `check` reports `malformed_rows` and `error_cells` in `data_integrity` and rejects nonzero counts with `--strict-malformed` or `--require-complete`.

Hard boundaries (columns, rows, bytes, snapshots) are listed in [LIMITS.md](LIMITS.md).
