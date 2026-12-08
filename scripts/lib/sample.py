"""Streaming head/tail and deterministic bounded reservoir sampling."""
from __future__ import annotations

import json
import random
from collections import deque
from contextlib import closing

from .common import DataError, sanitize


def sample(source, args):
    if args.mode == "stratified" and not args.col:
        raise DataError("column_required", "Stratified sampling requires --col.")
    rng = random.Random(args.seed)
    rows, groups, counts = [], {}, {}
    tail = deque(maxlen=args.n)
    scanned = 0
    cells_trimmed = False
    retained_bytes = 0

    def row_size(row):
        return len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + len(row) * 96 + 128

    def reserve(row, replacing=None):
        nonlocal retained_bytes
        retained_bytes += row_size(row) - (row_size(replacing) if replacing is not None else 0)
        if retained_bytes > 16 * 1024 * 1024:
            raise DataError("resource_limit", "Sample exceeds the 16 MiB retained-row budget; reduce --n or --cell-chars.")

    with closing(source.rows()) as iterator:
        if args.mode == "head":
            # No lookahead: do not parse record n+1 or consume the rest of the file.
            for _ in range(args.n):
                try:
                    row = next(iterator)
                except StopIteration:
                    break
                scanned += 1
                trimmed = sanitize(row, args.cell_chars)
                cells_trimmed |= trimmed != row
                reserve(trimmed)
                rows.append(trimmed)
        else:
            for row in iterator:
                scanned += 1
                trimmed = sanitize(row, args.cell_chars)
                cells_trimmed |= trimmed != row
                if args.mode == "tail":
                    reserve(trimmed, tail[0] if len(tail) == args.n else None)
                    tail.append(trimmed)
                elif args.mode == "random":
                    if len(rows) < args.n:
                        reserve(trimmed)
                        rows.append(trimmed)
                    else:
                        index = rng.randrange(scanned)
                        if index < args.n:
                            reserve(trimmed, rows[index])
                            rows[index] = trimmed
                else:
                    key = json.dumps(sanitize(row.get(args.col), 4096, secrets=False), sort_keys=True, ensure_ascii=False)
                    if isinstance(row.get(args.col), str) and len(row[args.col]) > 4096:
                        raise DataError("resource_limit", "Stratum values exceed 4096 characters; use a smaller grouping key.")
                    if key not in groups:
                        if len(groups) >= 256:
                            raise DataError("resource_limit", "Stratified sampling exceeds 256 strata; filter the input first.")
                        groups[key], counts[key] = [], 0
                    counts[key] += 1
                    group = groups[key]
                    if len(group) < args.n:
                        reserve(trimmed)
                        group.append(trimmed)
                    else:
                        index = rng.randrange(counts[key])
                        if index < args.n:
                            reserve(trimmed, group[index])
                            group[index] = trimmed
    if args.mode == "tail":
        rows = list(tail)
    if args.mode == "stratified":
        if args.col not in source.columns:
            raise DataError("unknown_column", "Column does not exist: " + args.col)
        # Equal allocation across strata, with unused capacity redistributed.
        buckets = [iter(groups[key]) for key in sorted(groups)]
        while buckets and len(rows) < args.n:
            active = []
            for bucket in buckets:
                try:
                    rows.append(next(bucket))
                    active.append(bucket)
                except StopIteration:
                    continue
                if len(rows) >= args.n:
                    break
            buckets = active
    return {**source.metadata(), "mode": args.mode, "seed": args.seed, "requested_rows": args.n,
            "scanned_rows": scanned, "scan_complete": args.mode != "head" or scanned < args.n,
            "column_names": source.columns, "rows": rows, "output_truncated": cells_trimmed,
            "strata_count": len(groups) if args.mode == "stratified" else None,
            "allocation": "equal, round-robin" if args.mode == "stratified" else None}
