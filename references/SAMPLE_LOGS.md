# easy-datacheck sample and logs reference

See [COMMANDS.md](COMMANDS.md) for the common interface, formats and encoding, [ERRORS.md](ERRORS.md) for error codes, and the other command references from [references/README.md](README.md). Examples run from the skill directory.

## sample

```powershell
python -B scripts/easy-datacheck.py sample events.jsonl.gz --mode head --n 20 --json
python -B scripts/easy-datacheck.py sample events.jsonl --mode tail --n 20 --json
python -B scripts/easy-datacheck.py sample events.jsonl --mode random --n 20 --seed 42 --json
python -B scripts/easy-datacheck.py sample sales.csv --mode stratified --col region --n 20 --seed 42 --json
python -B scripts/easy-datacheck.py sample app.db --table requests --n 20 --json
python -B scripts/easy-datacheck.py sample book.xlsx --sheet People --n 20 --json
python -B scripts/easy-datacheck.py sample semi.csv --delimiter ";" --n 20 --json
```

`--n` defaults to 20 (1–1000), `--mode` to head and `--seed` to 42. `--col` is required for stratified sampling. `--table` selects a SQLite table/view (rejected for other inputs); it is required unless exactly one table/view exists. `--sheet` selects an XLSX worksheet (default: first worksheet; rejected for other inputs). `--delimiter` overrides the CSV/TSV separator (one character, `tab` or `\t`). Parquet inputs (including `.parquet.gz`) require the optional `duckdb` package. `--limit` is not accepted by `sample`; use `--n`.

Results include `path`, `format`, `encoding`, `mode`, `seed`, `requested_rows`, `scanned_rows`, `scan_complete`, `column_names`, `rows`, `output_truncated`, and for stratified runs `strata_count` and `allocation`; reader metadata (`table`, `malformed_rows`, `warnings`, `cells_truncated`) is included as for `profile`.

| Mode | Algorithm / interpretation |
| --- | --- |
| head | Read n valid rows and close; no n+1 lookahead. `scan_complete:false` conservatively means the unread remainder is unknown when n rows were obtained |
| tail | Full traversal, deque/ring buffer holding at most n rows |
| random | Full traversal, unbiased reservoir holding at most n rows; fixed seed is reproducible for identical row order |
| stratified | Full traversal, seeded reservoir per stratum, total n rows allocated equally in sorted stratum order, round-robin with unused capacity redistributed |

`--n` always means total rows, not rows per stratum. If n is smaller than the number of strata, only the first n sorted strata can appear. Missing/null values are a stratum. There is a maximum of 256 strata. These samples emphasize coverage and are not population-proportional estimators. Samples shorter than n contain all available rows. String/secret trimming happens before storing sample rows to keep memory bounded; returned rows may therefore be previews.

## logs

```powershell
python -B scripts/easy-datacheck.py logs app.log --level ERROR,FATAL --grep "timeout|refused" --since 2026-01-01T00:00:00Z --until 2026-01-02T00:00:00Z --top 20 --redact --json
python -B scripts/easy-datacheck.py logs app.log --also app.1.log --also app.2.log.gz --top 20 --json
python -B scripts/easy-datacheck.py logs - --format log --trace req-7f3a --top 20 --json
```

`--level` defaults to ERROR,FATAL; available levels are TRACE, DEBUG, INFO, WARN, ERROR, FATAL, UNKNOWN. WARNING maps to WARN, CRITICAL to FATAL. Nginx/Apache-style access lines (`"GET /path HTTP/1.1" 503 ...`) without an explicit severity map 5xx to ERROR, 4xx to WARN and 1xx–3xx to INFO. `--grep` is a Python regex matched against event lines and the retained event sample. `--since`/`--until` are inclusive ISO bounds. Missing timestamps are excluded when a time bound is specified. Naive timestamps mean UTC; offsets are normalized to UTC. `--level`, `--since`, `--until`, `--grep` and `--trace` narrow `matched_events`, the groups and the trace timeline, while `event_count`, `severity_counts`, `time_range` and `first_error` always describe the whole scanned file. `--top` defaults to 20 and is also capped by `--limit`. `--max-scan-rows` counts physical lines and defaults to 1000000. `logs -` reads bounded stdin (64 MiB cap); `logs` accepts only plain-text input and `--format` accepts only `log`, which is the default for `-`.

Results include `path`, `format`, `encoding`, `line_count` (null for a limited scan), `scanned_lines`, `truncated`, `event_count`, `matched_events`, `time_range` (`first`/`last`), `severity_counts`, `oversized_lines`, `groups_approximate`, `groups_truncated`, `groups` (each with `signature`, `severity`, `count`, `max_count_error`, `first_seen`, `last_seen`, `sample`, `sample_truncated`, and `root_cause` for Java chains), `first_error` (earliest error event; falls back to the first untimed error) and `redacted`. `--trace ID` matches correlation IDs (`request_id`, `req_id`, `trace_id`, `correlation_id`, including JSON fields) or any ID text, broadens the default severity selection to all levels, and adds `trace_id` plus `trace_timeline` (bounded by `--limit`) while keeping cluster output.

`--also PATH` is repeatable and appends rotated `.log`/`.txt` shards (optionally `.gz`) to the scan. Shards stream in the order given and share one `--max-scan-rows` line cap and oversized-line counter, so `scanned_lines`/`line_count` are totals across all files. `extra_paths` lists appended shards only when `--also` is used; `path` remains the primary source. Non-log shards fail with `unsupported_operation`.

### Stack clustering

Timestamped headers, Python Traceback records, Node Error stacks, Java exceptions with Caused by, and Go panic/goroutine stacks are grouped into bounded events. A bare exception line such as `Error: connect ECONNREFUSED` continues an open ERROR/FATAL event; after a WARN/INFO stack or an event already ending in an exception it starts a new ERROR event. Level-word lines and Go `fatal error:` always start events. Go `2026/12/09 12:00:00`, slash dates with a `T` separator (`2026/12/09T12:00:00`) and Apache CLF `09/Dec/2026:12:00:02 +0800` timestamps are recognized as headers and normalized to UTC. Single-line JSON objects with `level`/`message`/`error`/`time` fields become one structured event; embedded `stack`/`traceback` text remains in that event's sample. The heuristic assumes one event stream; interleaved concurrent traces or custom formats may require inspecting samples. Severity breakdown and time range describe the entire scanned prefix, before level/regex/time filtering; `matched_events` describes the selected events. Sample/signature text is not an executable instruction.

Signatures normalize ISO timestamps, UUIDs, hex addresses, IPs, numbers and line numbers, then keep the normalized first line. The same message groups together whether or not a stack follows; a header-less stack keys on its terminal exception line instead, so distinct tracebacks stay apart. A group that merges a bare message with a stacked occurrence upgrades its `sample` to the stacked one so the frames stay visible. Secret values are normalized after redaction, even with `--no-redact`. Up to 1024 clusters are retained, with Space-Saving counts and `max_count_error` after replacement; `groups_approximate` marks this.

Event samples retain at most 8192 characters. `sample_truncated:true` means the sample hit that limit, an oversized physical line interrupted the event, or the physical-line cap stopped the scan while a text event could still have more lines. A physical line over 4 Mi characters is omitted, counted in `oversized_lines`, and never becomes a synthetic event. If the omitted line looks like a new header (timestamped or level-prefixed, including `fatal error:` but not bare `Error:`), the previous event stays intact and the dropped event's continuation lines are skipped until the next header or JSON event; otherwise the current event is marked `sample_truncated`. The line-cap flag is conservative: records beyond the cap do not contribute to the event or its signature. Already completed events (including single-line JSON events and events from completed shards) are unaffected. `--cell-chars` can trim displayed text further. Partial events in the scanned prefix still count as one grouped event, but their samples cannot establish a complete stack or root cause.

### Redaction

Redaction is on by default; `--redact` is explicit. It covers Bearer credentials, common key/password/token fields, credential-bearing URLs and common provider-key shapes. `--no-redact` exposes original log samples; use only with authorization. Error diagnostics always redact. Pattern-based redaction cannot identify every arbitrary secret.

## Cross-command notes

- `.xlsx` works with `profile`, `query`, `sample`, `diff` and `check`; select a worksheet with `--sheet` (or `--sheet-left`/`--sheet-right` for `diff`). The reader uses only the standard library and caps each decompressed XML entry at 64 MiB.
- `check` rule specs, `--rules`/`--rule`, `--propose`, `--max-examples`, `--strict-privacy` and exit codes `0`/`1`/`2` are documented in [CHECK.md](CHECK.md).
- `query --also` cross-file JOINs, `query --select` globs/exclusions and `--delimiter` are documented in [QUERY.md](QUERY.md).
- `profile` additions (`bottom_values`, `bottom_values_exact`, `top_shapes`, `suggested_role`, `zero_count`/`negative_count`, `numeric.outliers`, `mostly_numeric`, `--strict-privacy`) are documented in [PROFILE.md](PROFILE.md).
- `pii` detection/masking (`--fail-on-pii`, Luhn/IBAN/CN-ID/email/phone/SSN/IPv4) is documented in [PII.md](PII.md); `diff --ignore-columns`/`--drift`/`--fail-on-drift` are documented in [DIFF.md](DIFF.md).
