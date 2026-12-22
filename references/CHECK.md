# check reference

See [COMMANDS.md](COMMANDS.md) for the common interface, formats, limits and [ERRORS.md](ERRORS.md) for error codes. Examples run from the skill directory.

```powershell
python -B scripts/easy-datacheck.py check orders.csv --rule "not_null:id" --rule "unique:id" --rule "type:amount:number" --json
python -B scripts/easy-datacheck.py check orders.csv --rules rules.json --max-examples 2 --json
python -B scripts/easy-datacheck.py check book.xlsx --sheet Orders --rule "required_columns:id,amount" --strict-privacy --json
python -B scripts/easy-datacheck.py check app.sqlite --table users --rule "max_null_rate:email:0.05" --json
```

`check` streams valid rows with the same readers as `profile`, up to `--max-scan-rows` (default 100000, 1–10000000). `--table` selects a SQLite table/view (rejected for other inputs) and `--sheet` an XLSX worksheet (rejected for other inputs); `--delimiter` overrides the CSV/TSV separator. `--limit` is not used by `check` and is rejected with `invalid_arguments`.

### Proposing rules

`--propose` profiles the dataset and returns a starter rule list (`mode: "propose"`, `rule_count`, `rules`, `inference`, `warnings`) instead of checking; combining it with `--rules`/`--rule` raises `conflicting_options`. Proposals only claim what the sample supports:

- `unique` is limited to key-shaped column names (`id`, `order_id`, `uuid`, `key`, `code`, ...), so a timestamp or free-text column that happens to be unique in the sample is skipped with a warning.
- `min`/`max` use the exact typed bounds, so integers above 2^53 keep every digit and a proposed rule passes on the same data.
- `allowed` uses untruncated frequent values. When any value is longer than `--cell-chars` (default 200), longer than the 1 KiB proposal limit, or would be redacted in the output (for example `Bearer ...`), the rule is omitted with a warning, because a copied rule would no longer match the raw data. Raise `--cell-chars` to include long values up to 1 KiB.
- Columns whose names are longer than `--cell-chars` are skipped with a warning and left out of `required_columns`, for the same reason. Raise `--cell-chars` above the longest column name to include them.
- When the scan was truncated by `--max-scan-rows`, `min`/`max`/`allowed` are omitted (unseen rows can fall outside the sample) and `warnings` says how many rows were scanned.
- `inference` reports `sampled_rows`, `sample_complete`, `bounds_from_sample` and `unique_requires_identifier_name`, so a caller can tell a full-data proposal from a sampled one.

Rule syntax is validated before the first row is read: invalid JSON, missing fields, invalid regex, invalid thresholds and unknown checks fail with `invalid_rule`. A rules file above 1 MiB fails with `resource_limit`; its size is checked before the file is read. Rule columns are validated once the input's columns are known — after the header for CSV/TSV/XLSX/SQLite/Parquet and after the scan for JSONL/JSON — and a rule naming an absent column fails with `invalid_rule`, whose message lists the available columns (up to 20, always kept within the 200-character cell budget) so a mistyped name can be corrected from the error. Specify `--rules` or at least one `--rule`; neither raises `invalid_arguments`.

### Rules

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
| `allowed:col:a,b,c` | non-null values match an allowed value: strings compare after trimming and case-insensitively, and numeric equivalents match (`1` matches `1.0`) |
| `required_columns:col1,col2` | every listed column appears in headers/observed keys |
| `min_rows:1` / `max_rows:1000` | scanned row count within bounds |

Rule objects use `{"check": ..., "column": ...}` (with `name` accepted as an alias for `check`). `allowed` takes `values` (list), `required_columns` takes `columns` (list), `regex` takes `pattern`, and `type`/`min`/`max`/`max_null_rate`/`min_rows`/`max_rows` take `value`.

Use `unique_raw` for identifiers: `001` and `1` remain distinct CSV text, and JSON `"1"` and `1` remain distinct types. The rule skips null, blank text and non-finite numeric keys, not literal text such as `"null"`. It uses the same per-rule 32 MiB memory budget as `unique`. The original `unique` and the rule suggestions from `--propose` keep their existing typed behavior.

### Results and exit codes

Output: `passed`, `total_rules`, `passed_rules`, `failed_rules`, `scanned_rows`, `truncated`, `strict_privacy` and `results`. Each result has `index`, `check`, `column`, `parameters`, `passed`, `failed_rows`, `examples` and `examples_suppressed`. Aggregate checks add `missing_columns` (required_columns) or `scanned_rows`/`scan_truncated`/`note` (row bounds); `max_null_rate` adds `null_count`/`null_rate`.

When a capped JSON/JSONL scan has not observed a rule's column, `unverified_columns` reports it and the rule fails with a `note`, even if it otherwise skips null values. `failed_rows` still counts observed value violations, so it can be zero for an unverified rule. The lookahead row establishes truncation only; its columns do not satisfy `required_columns` or verify row rules.

Exit codes: `0` when every rule passes; `1` when at least one rule fails (stdout keeps `ok:true` and `passed:false`, stderr stays empty); `2` for invalid rules, invalid input or runtime errors. A rule naming a column absent from the input is `invalid_rule` (exit `2`, `ok:false`), not a failed rule; `required_columns` is the exception, because a listed column missing from the input is its own verdict and still exits `1`. Examples are bounded by `--max-examples` (0–5, default 3) and use `{"row": n, "value": ...}` with 1-based scanned rows. `--max-examples 0` or `--strict-privacy` returns `examples: []` with `examples_suppressed:true`; secret-named columns always render `[REDACTED]`. `unique` keeps SHA-256 digests under a 32 MiB budget and raises `resource_limit` when exceeded. `truncated:true` means a valid row exists beyond the scan cap; `required_columns`, `min_rows`, `max_rows`, null-rate and `unique` verdicts are scan-scope.

Rule-check results also carry `data_integrity` (`malformed_rows`, `error_cells`, `complete`, `passed`, `strict`, `truncated`). After the XLSX header, a row with error cells is retained even if all values read as null, so `not_null` can report it. `--strict-malformed` rejects skipped records or XLSX error cells with exit `1` without changing the rule verdicts. The `warnings` from the reader are preserved. Use `--require-complete` to also reject truncated scans or clipped input cells.

If a request limits the scan but asks what the result establishes about the whole file, pair the requested `--max-scan-rows N` with `--require-complete`. Do not read the remaining records separately. On `scan_truncated`, report the observed rule counts and that the whole-file verdict is inconclusive. Exit `1` in that case does not by itself indicate a duplicate or other rule finding.
