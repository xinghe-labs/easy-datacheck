# Performance benchmarks

From the repository root, with Python 3.9+ on Windows, Linux, or macOS:

```bash
python -B -m tests.benchmark --sizes 1000 10000 100000 --repeats 3
```

No external packages or input files are required. The runner generates deterministic UTF-8 fixtures in a temporary directory. Sizes are records **per input**, excluding CSV headers. The default workloads are `check`, `diff`, and `logs`; select `--workloads diff-wide` explicitly for the wide-table stress test. JSON output records CLI arguments, input byte counts, runtime details, all measured samples, and the storage mode for keyed diffs.

| Workload | Input and operation |
| --- | --- |
| `check` | Scan a three-column CSV and verify that zero-padded order IDs are unique as written (`unique_raw`). |
| `diff` | Compare two three-column CSVs by `order_id`. One in ten rows changes amount; no keys are added or removed. |
| `logs` | Scan a one-event-per-line log. One in ten lines is an ERROR; filter to ERROR/FATAL and return the top five groups. |
| `diff-wide` | Compare two 64-column CSVs by `order_id`. The right input reverses key order and replaces 5% of the keys (rounded down). For even-numbered shared keys, 32 fields change. The runner checks exact counts, which records appear in the bounded previews, and the 20-column preview cap. |

Each workload uses one unreported warmup and three measured runs by default. Every run uses a fresh Python child process and its own temporary directory, with a 10-minute timeout. Allow space for CSV fixtures and the temporary SQLite key store. The runner checks the returned counts and coverage. Median wall time includes process startup and JSON output, but excludes fixture generation and result validation. Peak memory is the largest **total process** resident peak among measured runs, not an allocation delta above an idle interpreter or a measure of SQLite disk use. The runner reads `PeakWorkingSetSize` on Windows and normalizes `ru_maxrss` to bytes on Linux/macOS. Filesystem caches are not cleared, even with `--warmups 0`.

## Baselines: December 17, 2026

Both runs used the optimized working tree later released as easy-datacheck 0.2.1 (the published 0.2.0 build predates `tests/benchmark.py`) on the same Intel Core i5-1155G7 host (8 logical CPUs), with one warmup and three measured runs per cell using the command above. The numbers here and in the same-host comparison below come from separate sessions on the same host; treat cross-table differences as run-to-run variation, not code differences.

- Windows x64 build 26300, Python 3.11.5, 15.8 GiB system memory.
- Ubuntu 24.04 under WSL 2 (x86-64), Python 3.12.3, 7.8 GiB visible to the guest.

| Workload | Records per input | Total input bytes | Windows time (s) / peak (MiB) | WSL time (s) / peak (MiB) | Key store in both |
| --- | ---: | ---: | ---: | ---: | --- |
| `check` | 1,000 | 20,923 | 0.276 / 24.00 | 0.181 / 23.38 | — |
| `check` | 10,000 | 209,023 | 0.324 / 24.54 | 0.208 / 23.96 | — |
| `check` | 100,000 | 2,090,023 | 0.692 / 33.20 | 0.596 / 33.53 | — |
| `diff` | 1,000 | 41,846 | 0.392 / 26.01 | 0.284 / 24.80 | `memory` |
| `diff` | 10,000 | 418,046 | 1.807 / 45.05 | 1.170 / 44.38 | `memory` |
| `diff` | 100,000 | 4,180,046 | 23.980 / 149.03 | 17.474 / 145.09 | `disk` |
| `logs` | 1,000 | 44,000 | 0.314 / 23.80 | 0.206 / 23.37 | — |
| `logs` | 10,000 | 440,000 | 0.966 / 23.90 | 0.510 / 23.38 | — |
| `logs` | 100,000 | 4,400,000 | 4.529 / 24.00 | 3.257 / 23.30 | — |

In both runs, log scanning stayed near 24 MiB, and the largest keyed comparison spilled to temporary SQLite storage and took the longest. The spill threshold applies to estimated key-store size, not raw CSV bytes or total process memory. The OS, Python runtime, temporary storage, and peak-memory counter differ, so these observations do not isolate the effect of any one platform. They are not a maximum supported size, CI cutoff, or SLA. Re-run on the target hardware before extrapolating to wider rows, other formats, or different storage.

## Keyed diff optimization: same-host comparison

A Windows `cProfile` run of the original 100,000-record workload attributed about 87% of profiled time to scanning, including migration to SQLite. Credential redaction alone took about a third of profiled time. The optimized code reuses compiled redaction rules, serializes redacted row previews once, migrates to SQLite without copying the in-memory store to a list, and avoids decoding matches with identical stored digests. It only decodes row previews included in the result.

On the same host and runtimes, the original code at `d9b5c3d` and the optimized code used the same fixtures and CLI arguments. Each version ran one warmup and three measured fresh processes, with the version order alternating across repetitions. The "Before" column measures commit `d9b5c3d`, the pre-optimization tree; "After" measures the optimized tree released as v0.2.1. To repeat the workload on either version, put this same runner at `tests/benchmark.py` alongside that version's `scripts/` and run:

```bash
python -B tests/benchmark.py --workloads diff --sizes 10000 100000 --repeats 3
```

| Runtime | Records per input | Key store | Before (s / MiB) | After (s / MiB) |
| --- | ---: | --- | ---: | ---: |
| Windows | 10,000 | memory | 1.984 / 44.96 | 1.282 / 40.99 |
| Windows | 100,000 | disk | 32.502 / 149.43 | 16.864 / 126.33 |
| WSL 2 | 10,000 | memory | 1.096 / 44.48 | 0.882 / 40.99 |
| WSL 2 | 100,000 | disk | 19.027 / 145.30 | 11.603 / 124.19 |

At 100,000 records per input, median elapsed time fell by 48% on Windows and 39% on WSL, while peak resident memory fell by 23.10 MiB and 21.11 MiB, respectively. Every run retained full coverage and reported 10,000 changed rows with no added or removed keys at that size. This workload has three columns and a 10% change rate; the gain is not a prediction for wide tables or datasets in which most rows change.

## Wide and million-row CSV stress tests

Run these separately with the optimized CLI:

```bash
python -B -m tests.benchmark --workloads diff-wide --sizes 20000 --warmups 1 --repeats 3
python -B -m tests.benchmark --workloads diff --sizes 1000000 --warmups 0 --repeats 1
```

The wide workload uses up to five examples each for added keys, removed keys, and changed rows (`--limit 5`); the million-row workload uses the default preview limit. Both set `--max-scan-rows` to the requested number of records per input and use `--require-complete`. Without an explicit scan cap the CLI scans at most 100,000 rows per input by default. Treat the single million-row run on each runtime as a completed scale check, not a stable timing estimate.

Measured on December 17, 2026, on the same host with the optimized working-tree CLI, not the published v0.2.0 build. Both workloads used the SQLite key store and passed the coverage and result checks:

| Workload | Records per input | Total input bytes | Changed / added / removed | Windows time (s) / peak (MiB) | WSL time (s) / peak (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `diff-wide` (64 columns) | 20,000 | 12,961,152 | 9,500 / 1,000 / 1,000 | 25.892 / 74.01 | 19.658 / 72.52 |
| `diff` (3 columns) | 1,000,000 | 41,800,046 | 100,000 / 0 / 0 | 192.887 / 126.16 | 183.696 / 124.05 |

Width, row count, key order, and change rate differ between the fixtures, so this is not a controlled comparison of those factors. Neither result measures necessary disk capacity or establishes a maximum input size.
