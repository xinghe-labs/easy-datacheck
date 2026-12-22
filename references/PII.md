# pii reference

See [COMMANDS.md](COMMANDS.md) for the common interface, formats, limits and [ERRORS.md](ERRORS.md) for error codes. Examples run from the skill directory.

```powershell
python -B scripts/easy-datacheck.py pii customers.csv --max-examples 2 --json
python -B scripts/easy-datacheck.py pii customers.csv --fail-on-pii --json
python -B scripts/easy-datacheck.py pii app.log.gz --strict-privacy --json
```

`pii` scans tabular cells or plain `.log`/`.txt` lines (and `-` stdin) up to `--max-scan-rows` (default 100000). Detectors cover Luhn-valid card numbers, IBAN (MOD-97), CN ID (MOD 11-2), email, phone, SSN and IPv4. Phone detection accepts separated formats, compact E.164 numbers, and — only in recognized phone columns, including `phone` and `手机号码` — bare Chinese country-code numbers stored without a leading `+`. Column heuristics report `pii_columns` even when no value matches; they recognize qualified English headers and common simplified/traditional Chinese headers such as `客户姓名`, `家庭住址`, `用户.手机号码` and `聯絡電話`. This is field-name detection, not name/address recognition in arbitrary text. Matched examples are masked; `--max-examples` (0–5, default 3) bounds them per type/column and `--strict-privacy` suppresses them.

Output: `has_pii`, `scanned_rows`, `truncated`, `strict_privacy`, `pii_type_counts`, `pii_columns`, `findings` (bounded at 1000) and `findings_truncated`; log scans also report skipped `oversized_lines` (oversized log lines are omitted and counted, never treated as clean text). `--fail-on-pii` exits `1` when `has_pii` is true, keeping `ok:true` on stdout and stderr empty. Combine it with `--require-complete` to reject input coverage gaps as well. A complete scan with no findings is not evidence that all PII is absent. `--table`, `--sheet`, `--format` and `--delimiter` select SQLite/XLSX/CSV input like `profile`; `--table` and `--sheet` are rejected for inputs of other formats, and `--limit` is not used by `pii`.
