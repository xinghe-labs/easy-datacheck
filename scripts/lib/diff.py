"""Compare two local datasets and summarize schema/value drift."""
from __future__ import annotations

import hashlib
import json
from contextlib import closing

from .common import DataError, sanitize, typed
from .source import choose_table, readonly_database

DIFF_BYTES = 64 * 1024 * 1024


def _value_digest(value):
    if isinstance(value, bytes):
        normalized = {"bytes": value.hex()}
    elif isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        normalized = None
    else:
        normalized = value
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).digest()[:16]


def _row_memory(preview, digests):
    return (len(json.dumps(preview, ensure_ascii=False).encode("utf-8"))
            + len(preview) * 96 + len(digests) * 64 + 128)


def _scan(source, max_scan_rows, key=None, cell_chars=200, byte_budget=DIFF_BYTES):
    columns = []
    seen = set()
    stats = {}
    rows = {} if key else None
    count = 0
    truncated = False
    duplicate_keys = 0
    retained_bytes = 0
    with closing(source.rows()) as iterator:
        for row in iterator:
            if count >= max_scan_rows:
                truncated = True
                break
            count += 1
            for name in row.keys():
                if name not in seen:
                    seen.add(name)
                    columns.append(name)
                    stats[name] = {"types": set(), "nulls": 0, "present": 0}
            for name in columns:
                item = stats[name]
                item["present"] += 1
                kind, _ = typed(row.get(name))
                if kind == "null":
                    item["nulls"] += 1
                else:
                    item["types"].add("number" if kind in ("int", "float") else kind)
            if key:
                key_value = row.get(key)
                _, key_norm = typed(key_value)
                key_text = json.dumps(key_norm, ensure_ascii=False, sort_keys=True)
                if key_text in rows:
                    duplicate_keys += 1
                    continue
                preview = sanitize(row, cell_chars)
                digests = {name: _value_digest(row.get(name)) for name in row.keys()}
                retained_bytes += _row_memory(preview, digests)
                if retained_bytes > byte_budget:
                    raise DataError("resource_limit", "Keyed diff exceeds the 64 MiB memory budget; lower --max-scan-rows or omit --key.")
                rows[key_text] = {
                    "key": sanitize(key_value, cell_chars) if key_norm is not None else None,
                    "preview": preview,
                    "digests": digests,
                }
    for name in list(source.columns):
        if name not in seen:
            columns.append(name)
            stats[name] = {"types": set(), "nulls": 0, "present": 0}
    return columns, stats, count, truncated, rows, duplicate_keys, retained_bytes


def _type_name(info):
    kinds = set(info["types"])
    if not kinds:
        return "null"
    if len(kinds) == 1:
        return next(iter(kinds))
    return "mixed"


def _null_rate(info, rows):
    nulls = info["nulls"] + max(0, rows - info["present"])
    return (nulls / rows) if rows else 0.0


def diff_sources(left, right, args):
    if left.format == "sqlite":
        with readonly_database(left.path) as connection:
            left.table = choose_table(connection, args.table_left)
    if right.format == "sqlite":
        with readonly_database(right.path) as connection:
            right.table = choose_table(connection, args.table_right)

    left_columns, left_stats, left_rows, left_truncated, left_map, left_dups, left_bytes = _scan(
        left, args.max_scan_rows, key=args.key, cell_chars=args.cell_chars
    )
    right_columns, right_stats, right_rows, right_truncated, right_map, right_dups, _ = _scan(
        right, args.max_scan_rows, key=args.key, cell_chars=args.cell_chars, byte_budget=max(1, DIFF_BYTES - left_bytes)
    )

    left_set = set(left_columns)
    right_set = set(right_columns)
    columns_added = [name for name in right_columns if name not in left_set]
    columns_removed = [name for name in left_columns if name not in right_set]
    common = [name for name in left_columns if name in right_set]

    type_changes = []
    null_rate_changes = []
    for name in common:
        left_type = _type_name(left_stats[name])
        right_type = _type_name(right_stats[name])
        if left_type != right_type:
            type_changes.append({"column": name, "left_type": left_type, "right_type": right_type})
        left_rate = _null_rate(left_stats[name], left_rows)
        right_rate = _null_rate(right_stats[name], right_rows)
        delta = right_rate - left_rate
        if abs(delta) > 1e-12:
            null_rate_changes.append({"column": name, "left_null_rate": left_rate, "right_null_rate": right_rate, "delta": delta})

    result = {
        **{"left": left.metadata(), "right": right.metadata()},
        "left_rows": left_rows,
        "right_rows": right_rows,
        "row_count_delta": right_rows - left_rows,
        "row_counts_exact": not (left_truncated or right_truncated),
        "truncated": left_truncated or right_truncated,
        "columns_added": columns_added,
        "columns_removed": columns_removed,
        "type_changes": type_changes,
        "null_rate_changes": null_rate_changes,
    }

    if args.key:
        if args.key not in left_set or args.key not in right_set:
            raise DataError("unknown_column", "Key column must exist in both inputs: " + args.key)
        added_keys = [right_map[k]["key"] for k in right_map.keys() if k not in left_map]
        removed_keys = [left_map[k]["key"] for k in left_map.keys() if k not in right_map]
        changed = []
        changed_count = 0
        shared = [name for name in common if name != args.key]
        null_digest = _value_digest(None)
        for key_text in left_map.keys():
            if key_text not in right_map:
                continue
            left_entry = left_map[key_text]
            right_entry = right_map[key_text]
            left_digests = left_entry["digests"]
            right_digests = right_entry["digests"]
            diffs = [
                name for name in shared
                if left_digests.get(name, null_digest) != right_digests.get(name, null_digest)
            ]
            if diffs:
                changed_count += 1
                if len(changed) < args.limit:
                    left_row = left_entry["preview"]
                    right_row = right_entry["preview"]
                    changed.append({
                        "key": left_entry["key"],
                        "changed_columns": diffs[:20],
                        "changed_columns_truncated": len(diffs) > 20,
                        "left": {name: left_row.get(name) for name in [args.key] + diffs[:20]},
                        "right": {name: right_row.get(name) for name in [args.key] + diffs[:20]},
                    })
        result.update({
            "key_column": args.key,
            "keys_added": added_keys[:args.limit],
            "keys_removed": removed_keys[:args.limit],
            "keys_added_count": len(added_keys),
            "keys_removed_count": len(removed_keys),
            "rows_changed": changed,
            "rows_changed_count": changed_count,
            "duplicate_key_rows_left": left_dups,
            "duplicate_key_rows_right": right_dups,
        })
    return result
