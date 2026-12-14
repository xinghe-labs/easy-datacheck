"""Compare two local datasets and summarize schema/value drift."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import random
import sqlite3
import tempfile
from contextlib import closing

from .common import DataError, is_secret_name, sanitize, typed
from .source import choose_table, readonly_database

DIFF_BYTES = 64 * 1024 * 1024
DRIFT_SAMPLE = 4096
DRIFT_CATEGORIES = 256
DRIFT_EPSILON = 1e-6
MIN_DRIFT_ROWS = 100
DRIFT_SEVERITY_RANK = {"insufficient_sample": 0, "none": 0, "moderate": 1, "major": 2}


def _value_digest(value, trim=False, ignore_case=False):
    if isinstance(value, bytes):
        normalized = {"bytes": value.hex()}
    elif isinstance(value, str):
        normalized = value.strip() if trim else value
        if ignore_case:
            normalized = normalized.lower()
    elif isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        normalized = None
    else:
        normalized = value
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).digest()[:16]


def _numeric_value(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        kind, parsed = typed(value)
        if kind in ("int", "float"):
            try:
                number = float(parsed)
            except (OverflowError, ValueError):
                return None
            return number if math.isfinite(number) else None
    return None


def _row_memory(preview, digests, numerics=None):
    return (len(json.dumps(preview, ensure_ascii=False).encode("utf-8"))
            + len(preview) * 96 + len(digests) * 64 + len(numerics or {}) * 64 + 128)


class _KeyStore:
    """Keyed rows for ``--key``, in memory until they outgrow ``DIFF_BYTES``.

    Keyed diffs used to raise ``resource_limit`` at 64 MiB, which a wide table
    reaches quickly. Past the budget the rows spill to a temporary SQLite file
    instead, so the diff keeps bounded memory and the same results.
    """

    def __init__(self, byte_budget=None):
        self.byte_budget = DIFF_BYTES if byte_budget is None else byte_budget
        self.retained_bytes = 0
        self.sequence = 0
        self.rows = {"left": {}, "right": {}}
        self.connection = None
        self.path = None

    @property
    def mode(self):
        return "memory" if self.connection is None else "disk"

    def add(self, side, key_text, entry, cost):
        if self.connection is None:
            bucket = self.rows[side]
            if key_text in bucket:
                return False
            self.sequence += 1
            bucket[key_text] = dict(entry, seq=self.sequence)
            self.retained_bytes += cost
            if self.retained_bytes > self.byte_budget:
                self._spill()
            return True
        self.sequence += 1
        cursor = self._insert(side, key_text, dict(entry, seq=self.sequence))
        self.retained_bytes += cost
        return cursor.rowcount == 1

    def _connect(self):
        handle, path = tempfile.mkstemp(prefix="easy-datacheck-keys-", suffix=".sqlite")
        os.close(handle)
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA journal_mode=OFF")
        connection.execute("PRAGMA synchronous=OFF")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA cache_size=-8192")
        connection.execute(
            "CREATE TABLE keys (side TEXT NOT NULL, seq INTEGER NOT NULL, key TEXT NOT NULL,"
            " display TEXT, preview TEXT NOT NULL, digests TEXT NOT NULL, numerics TEXT NOT NULL,"
            " PRIMARY KEY (side, key))")
        connection.isolation_level = None
        connection.execute("BEGIN IMMEDIATE")
        self.connection = connection
        self.path = path

    def _spill(self):
        self._connect()
        pending = [(side, key_text, entry)
                   for side in ("left", "right")
                   for key_text, entry in self.rows[side].items()]
        self.rows = {"left": {}, "right": {}}
        for side, key_text, entry in pending:
            self._insert(side, key_text, entry)

    def _insert(self, side, key_text, entry):
        return self.connection.execute(
            "INSERT OR IGNORE INTO keys(side, seq, key, display, preview, digests, numerics)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (side, entry["seq"], key_text,
             None if entry["key"] is None else json.dumps(entry["key"], ensure_ascii=False),
             json.dumps(entry["preview"], ensure_ascii=False),
             json.dumps({name: digest.hex() for name, digest in entry["digests"].items()}),
             json.dumps(entry["numerics"], ensure_ascii=False)))

    @staticmethod
    def _entry(display, preview, digests, numerics):
        return {"key": None if display is None else json.loads(display),
                "preview": json.loads(preview),
                "digests": {name: bytes.fromhex(value) for name, value in json.loads(digests).items()},
                "numerics": json.loads(numerics)}

    def matches(self):
        """Yield ``(left_entry, right_entry)`` for keys present on both sides."""
        if self.connection is None:
            right = self.rows["right"]
            for key_text, entry in self.rows["left"].items():
                other = right.get(key_text)
                if other is not None:
                    yield entry, other
            return
        cursor = self.connection.execute(
            "SELECT l.display, l.preview, l.digests, l.numerics, r.preview, r.digests, r.numerics"
            " FROM keys AS l JOIN keys AS r ON r.key = l.key"
            " WHERE l.side = 'left' AND r.side = 'right' ORDER BY l.seq")
        for display, preview, digests, numerics, right_preview, right_digests, right_numerics in cursor:
            yield (self._entry(display, preview, digests, numerics),
                   self._entry(None, right_preview, right_digests, right_numerics))

    def only(self, side):
        """Yield entries whose key exists on ``side`` but not on the other one."""
        other_side = "right" if side == "left" else "left"
        if self.connection is None:
            other = self.rows[other_side]
            for key_text, entry in self.rows[side].items():
                if key_text not in other:
                    yield entry
            return
        cursor = self.connection.execute(
            "SELECT k.display FROM keys AS k WHERE k.side = ? AND NOT EXISTS ("
            "SELECT 1 FROM keys AS o WHERE o.side = ? AND o.key = k.key) ORDER BY k.seq",
            (side, other_side))
        for (display,) in cursor:
            yield {"key": None if display is None else json.loads(display)}

    def close(self):
        if self.connection is None:
            return
        self.connection.close()
        self.connection = None
        if self.path:
            try:
                os.remove(self.path)
            except OSError:
                pass
            self.path = None


def _new_stats():
    return {"types": set(), "nulls": 0, "present": 0, "numeric_sample": [],
            "numeric_seen": 0, "rng": random.Random(42), "categories": {}}


def _drift_numeric(item, number):
    sample = item["numeric_sample"]
    seen = item["numeric_seen"]
    item["numeric_seen"] = seen + 1
    if len(sample) < DRIFT_SAMPLE:
        sample.append(number)
    else:
        index = item["rng"].randrange(seen + 1)
        if index < DRIFT_SAMPLE:
            sample[index] = number


def _drift_category(item, name, raw, cell_chars):
    kind, normalized = typed(raw)
    if kind == "null":
        return
    if is_secret_name(name):
        key = "h:" + hashlib.sha256(
            json.dumps(normalized, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        display = None
    else:
        key = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
        display = sanitize(raw, cell_chars)
    categories = item["categories"]
    if key in categories:
        categories[key][0] += 1
    elif len(categories) < DRIFT_CATEGORIES:
        categories[key] = [1, display]
    else:
        least = min(categories, key=lambda token: categories[token][0])
        categories.pop(least)
        categories[key] = [1, display]


def _scan(source, max_scan_rows, key=None, cell_chars=200, trim=False, ignore_case=False,
          float_tol=None, drift=False, store=None, side="left"):
    columns = []
    seen = set()
    stats = {}
    count = 0
    truncated = False
    duplicate_keys = 0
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
                    stats[name] = _new_stats()
            for name in columns:
                item = stats[name]
                item["present"] += 1
                raw = row.get(name)
                kind, _ = typed(raw)
                if kind == "null":
                    item["nulls"] += 1
                else:
                    item["types"].add("number" if kind in ("int", "float") else kind)
                if drift and kind != "null":
                    number = _numeric_value(raw)
                    if number is not None:
                        _drift_numeric(item, number)
                    _drift_category(item, name, raw, cell_chars)
            if key:
                key_value = row.get(key)
                _, key_norm = typed(key_value)
                key_text = json.dumps(key_norm, ensure_ascii=False, sort_keys=True)
                preview = sanitize(row, cell_chars)
                digests = {name: _value_digest(row.get(name), trim=trim, ignore_case=ignore_case)
                           for name in row.keys()}
                numerics = {}
                if float_tol is not None:
                    for name in row.keys():
                        number = _numeric_value(row.get(name))
                        if number is not None:
                            numerics[name] = number
                entry = {
                    "key": sanitize(key_value, cell_chars) if key_norm is not None else None,
                    "preview": preview,
                    "digests": digests,
                    "numerics": numerics,
                }
                if not store.add(side, key_text, entry, _row_memory(preview, digests, numerics)):
                    duplicate_keys += 1
    for name in list(source.columns):
        if name not in seen:
            columns.append(name)
            stats[name] = _new_stats()
    return columns, stats, count, truncated, duplicate_keys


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


def _quantile(values, fraction):
    index = max(0, math.ceil(len(values) * fraction) - 1)
    return values[min(index, len(values) - 1)]


def _psi(left_probabilities, right_probabilities):
    score = 0.0
    for left_pct, right_pct in zip(left_probabilities, right_probabilities):
        left_pct = max(left_pct, DRIFT_EPSILON)
        right_pct = max(right_pct, DRIFT_EPSILON)
        score += (right_pct - left_pct) * math.log(right_pct / left_pct)
    return score


def _drift_severity(psi):
    if psi >= 0.25:
        return "major"
    if psi >= 0.1:
        return "moderate"
    return "none"


def _bin_probabilities(edges, values):
    counts = [0] * (len(edges) + 1)
    for value in values:
        index = 0
        while index < len(edges) and value > edges[index]:
            index += 1
        counts[index] += 1
    total = len(values)
    return [count / total for count in counts]


def _numeric_drift(name, left_stats, right_stats):
    left_values = left_stats["numeric_sample"]
    right_values = right_stats["numeric_sample"]
    if not left_values or not right_values:
        return None
    edges = sorted({_quantile(sorted(left_values), step / 10) for step in range(1, 11)})
    if len(edges) < 2:
        return None
    psi = _psi(_bin_probabilities(edges, left_values), _bin_probabilities(edges, right_values))
    left_size, right_size = len(left_values), len(right_values)
    adequate = min(left_size, right_size) >= MIN_DRIFT_ROWS
    return {"column": name, "kind": "numeric", "psi": psi,
            "severity": _drift_severity(psi) if adequate else "insufficient_sample",
            "left_sample_size": left_size, "right_sample_size": right_size,
            "sample_adequate": adequate, "min_sample_rows": MIN_DRIFT_ROWS}


def _categorical_drift(name, left_stats, right_stats, limit):
    left_categories = left_stats["categories"]
    right_categories = right_stats["categories"]
    left_total = sum(count for count, _ in left_categories.values())
    right_total = sum(count for count, _ in right_categories.values())
    if not left_total or not right_total:
        return None
    keys = sorted(set(left_categories) | set(right_categories))
    left_probabilities = [left_categories.get(key, (0, None))[0] / left_total for key in keys]
    right_probabilities = [right_categories.get(key, (0, None))[0] / right_total for key in keys]
    psi = _psi(left_probabilities, right_probabilities)
    adequate = min(left_total, right_total) >= MIN_DRIFT_ROWS
    entry = {"column": name, "kind": "categorical", "psi": psi,
             "severity": _drift_severity(psi) if adequate else "insufficient_sample",
             "left_sample_size": left_total, "right_sample_size": right_total,
             "sample_adequate": adequate, "min_sample_rows": MIN_DRIFT_ROWS}
    if is_secret_name(name):
        entry["categories_redacted"] = True
    else:
        entry["new_categories"] = sorted(
            (right_categories[key][1] for key in keys if key not in left_categories), key=str)[:limit]
        entry["removed_categories"] = sorted(
            (left_categories[key][1] for key in keys if key not in right_categories), key=str)[:limit]
    return entry


def _ignored_columns(spec, common):
    if spec is None:
        return []
    patterns = [item.strip() for item in str(spec).split(",") if item.strip()]
    matched = [name for name in common if name in patterns
               or any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)]
    return matched


def _distribution_drift(left_stats, right_stats, common, ignored, limit):
    entries = []
    for name in common:
        if name in ignored:
            continue
        left_type = _type_name(left_stats[name])
        right_type = _type_name(right_stats[name])
        entry = None
        if left_type == "number" and right_type == "number":
            entry = _numeric_drift(name, left_stats[name], right_stats[name])
        if entry is None:
            entry = _categorical_drift(name, left_stats[name], right_stats[name], limit)
        if entry is not None:
            entries.append(entry)
    entries = [entry for entry in entries if entry["psi"] > 0]
    entries.sort(key=lambda entry: -entry["psi"])
    severity = "none"
    inadequate = False
    for entry in entries:
        if entry["severity"] == "insufficient_sample":
            inadequate = True
            continue
        if DRIFT_SEVERITY_RANK[entry["severity"]] > DRIFT_SEVERITY_RANK[severity]:
            severity = entry["severity"]
    if severity == "none" and inadequate:
        severity = "insufficient_sample"
    return entries, severity


def diff_sources(left, right, args):
    if left.format == "sqlite":
        with readonly_database(left.path) as connection:
            left.table = choose_table(connection, args.table_left)
    if right.format == "sqlite":
        with readonly_database(right.path) as connection:
            right.table = choose_table(connection, args.table_right)
    store = _KeyStore() if args.key else None
    try:
        return _compare_sources(left, right, args, store)
    finally:
        if store is not None:
            store.close()


def _compare_sources(left, right, args, store):
    want_drift = bool(getattr(args, "drift", False) or getattr(args, "fail_on_drift", None))
    left_columns, left_stats, left_rows, left_truncated, left_dups = _scan(
        left, args.max_scan_rows, key=args.key, cell_chars=args.cell_chars,
        trim=bool(getattr(args, "trim", False)), ignore_case=bool(getattr(args, "ignore_case", False)),
        float_tol=getattr(args, "float_tol", None), drift=want_drift, store=store, side="left",
    )
    right_columns, right_stats, right_rows, right_truncated, right_dups = _scan(
        right, args.max_scan_rows, key=args.key, cell_chars=args.cell_chars,
        trim=bool(getattr(args, "trim", False)), ignore_case=bool(getattr(args, "ignore_case", False)),
        float_tol=getattr(args, "float_tol", None), drift=want_drift, store=store, side="right",
    )

    left_set = set(left_columns)
    right_set = set(right_columns)
    columns_added = [name for name in right_columns if name not in left_set]
    columns_removed = [name for name in left_columns if name not in right_set]
    common = [name for name in left_columns if name in right_set]
    ignore_spec = getattr(args, "ignore_columns", None)
    ignored = _ignored_columns(ignore_spec, common)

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
    if ignore_spec is not None:
        result["ignored_columns"] = ignored

    if want_drift:
        entries, severity = _distribution_drift(left_stats, right_stats, common, set(ignored), args.limit)
        result.update({
            "drift_severity": severity,
            "drift_detected": severity in ("moderate", "major"),
            "drift_sample_insufficient": severity == "insufficient_sample"
                                        or any(not entry["sample_adequate"] for entry in entries),
            "distribution_drift": entries,
        })

    if args.key:
        if args.key not in left_set or args.key not in right_set:
            raise DataError("unknown_column", "Key column must exist in both inputs: " + args.key)
        added_keys = [entry["key"] for entry in store.only("right")]
        removed_keys = [entry["key"] for entry in store.only("left")]
        changed = []
        changed_count = 0
        shared = [name for name in common if name != args.key and name not in ignored]
        null_digest = _value_digest(None)
        float_tol = getattr(args, "float_tol", None)
        for left_entry, right_entry in store.matches():
            left_digests = left_entry["digests"]
            right_digests = right_entry["digests"]
            diffs = []
            for name in shared:
                if left_digests.get(name, null_digest) == right_digests.get(name, null_digest):
                    continue
                if float_tol is not None:
                    left_number = (left_entry.get("numerics") or {}).get(name)
                    right_number = (right_entry.get("numerics") or {}).get(name)
                    if (left_number is not None and right_number is not None
                            and abs(left_number - right_number) <= float_tol):
                        continue
                diffs.append(name)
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
            "key_store": store.mode,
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
