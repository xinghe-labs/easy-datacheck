"""Compare two local datasets and summarize schema/value drift."""
from __future__ import annotations

import fnmatch
import json
import math
import os
import random
import sqlite3
import tempfile
from contextlib import closing

from .common import DataError, incomplete_input_reasons, is_missing_key, is_secret_name, sanitize, typed, value_digest
from .source import choose_table, readonly_database

DIFF_BYTES = 64 * 1024 * 1024
DRIFT_SAMPLE = 4096
DRIFT_CATEGORIES = 256
DRIFT_EPSILON = 1e-6
MIN_DRIFT_ROWS = 100
DRIFT_SEVERITY_RANK = {"insufficient_sample": 0, "none": 0, "moderate": 1, "major": 2}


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


def _row_memory(preview, preview_fields, digests, numerics):
    return len(preview.encode("utf-8")) + preview_fields * 96 + len(digests) * 64 + len(numerics) * 64 + 128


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
                bucket[key_text]["duplicate"] = True
                return False
            self.sequence += 1
            bucket[key_text] = dict(entry, seq=self.sequence)
            self.retained_bytes += cost
            if self.retained_bytes > self.byte_budget:
                self._spill()
            return True
        self.sequence += 1
        cursor = self._insert(side, key_text, dict(entry, seq=self.sequence))
        if cursor.rowcount == 1:
            return True
        self.connection.execute("UPDATE keys SET duplicate = 1 WHERE side = ? AND key = ?",
                                (side, key_text))
        return False

    def _connect(self):
        handle, path = tempfile.mkstemp(prefix="easy-datacheck-keys-", suffix=".sqlite")
        os.close(handle)
        self.path = path
        self.connection = connection = sqlite3.connect(path, isolation_level=None)
        connection.execute("PRAGMA journal_mode=OFF")
        connection.execute("PRAGMA synchronous=OFF")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA cache_size=-8192")
        connection.execute(
            "CREATE TABLE keys (side TEXT NOT NULL, seq INTEGER NOT NULL, key TEXT NOT NULL,"
            " display TEXT, preview TEXT NOT NULL, digests TEXT NOT NULL, numerics TEXT NOT NULL,"
            " duplicate INTEGER NOT NULL, PRIMARY KEY (side, key))")
        connection.execute("CREATE INDEX keys_by_sequence ON keys (side, seq)")
        connection.execute("BEGIN IMMEDIATE")

    def _spill(self):
        self._connect()
        for side, bucket in self.rows.items():
            for key_text, entry in bucket.items():
                self._insert(side, key_text, entry)
            bucket.clear()

    def _insert(self, side, key_text, entry):
        return self.connection.execute(
            "INSERT OR IGNORE INTO keys(side, seq, key, display, preview, digests, numerics, duplicate)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (side, entry["seq"], key_text,
             None if entry["key"] is None else json.dumps(entry["key"], ensure_ascii=False),
             entry["preview"],
             json.dumps({name: digest.hex() for name, digest in entry["digests"].items()}),
             json.dumps(entry["numerics"], ensure_ascii=False), bool(entry.get("duplicate"))))

    @staticmethod
    def _entry(display, preview, digests, numerics):
        return {"key": None if display is None else json.loads(display),
                "preview": preview,
                "digests": {name: bytes.fromhex(value) for name, value in json.loads(digests).items()},
                "numerics": json.loads(numerics)}

    def possible_changes(self):
        """Yield unique matches unless their stored digests already agree."""
        if self.connection is None:
            right = self.rows["right"]
            for key_text, entry in self.rows["left"].items():
                other = right.get(key_text)
                if (other is not None and not (entry.get("duplicate") or other.get("duplicate"))
                        and entry["digests"] != other["digests"]):
                    yield entry, other
            return
        cursor = self.connection.execute(
            "SELECT l.display, l.preview, l.digests, l.numerics, r.preview, r.digests, r.numerics"
            " FROM keys AS l JOIN keys AS r ON r.key = l.key"
            " WHERE l.side = 'left' AND r.side = 'right' AND l.duplicate = 0 AND r.duplicate = 0"
            " AND l.digests <> r.digests"
            " ORDER BY l.seq")
        for display, preview, digests, numerics, right_preview, right_digests, right_numerics in cursor:
            yield (self._entry(display, preview, digests, numerics),
                   self._entry(None, right_preview, right_digests, right_numerics))

    def only(self, side):
        """Yield unambiguous entries absent from the other side."""
        other_side = "right" if side == "left" else "left"
        if self.connection is None:
            other = self.rows[other_side]
            for key_text, entry in self.rows[side].items():
                if key_text not in other and not entry.get("duplicate"):
                    yield entry
            return
        cursor = self.connection.execute(
            "SELECT k.display FROM keys AS k WHERE k.side = ? AND k.duplicate = 0 AND NOT EXISTS ("
            "SELECT 1 FROM keys AS o WHERE o.side = ? AND o.key = k.key) ORDER BY k.seq",
            (side, other_side))
        for (display,) in cursor:
            yield {"key": None if display is None else json.loads(display)}

    def close(self):
        if self.connection is not None:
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
            "numeric_seen": 0, "rng": random.Random(42), "categories": {}, "category_buckets": None}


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


def _bucket_index(key):
    return int.from_bytes(key[:4], "big") % DRIFT_CATEGORIES


def _bucket_counts(categories):
    buckets = [0] * DRIFT_CATEGORIES
    for key, (count, _) in categories.items():
        buckets[_bucket_index(key)] += count
    return buckets


def _drift_category(item, name, raw, normalized, cell_chars, strict_privacy):
    key = value_digest(normalized)
    buckets = item["category_buckets"]
    if buckets is not None:
        buckets[_bucket_index(key)] += 1
        return
    categories = item["categories"]
    if key in categories:
        categories[key][0] += 1
    elif len(categories) < DRIFT_CATEGORIES:
        display = None if strict_privacy or is_secret_name(name) else sanitize(raw, cell_chars)
        categories[key] = [1, display]
    else:
        buckets = _bucket_counts(categories)
        buckets[_bucket_index(key)] += 1
        categories.clear()
        item["category_buckets"] = buckets


def _scan(source, max_scan_rows, key=None, cell_chars=200, trim=False, ignore_case=False,
          float_tol=None, drift=False, store=None, side="left", strict_privacy=False, hash_key=None):
    columns = []
    seen = set()
    stats = {}
    count = 0
    truncated = False
    duplicate_keys = 0
    missing_keys = 0
    secret_key = bool(key and is_secret_name(key))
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
                kind, normalized = typed(raw)
                if kind == "null":
                    item["nulls"] += 1
                else:
                    item["types"].add("number" if kind in ("int", "float") else kind)
                if drift and kind != "null":
                    if kind in ("int", "float"):
                        _drift_numeric(item, float(normalized))
                    _drift_category(item, name, raw, normalized, cell_chars, strict_privacy)
            if key:
                key_value = row.get(key)
                if is_missing_key(key_value):
                    missing_keys += 1
                    continue
                key_text = value_digest(key_value, hash_key=hash_key).hex()
                preview = {} if strict_privacy else sanitize(row, cell_chars)
                digests = {name: value_digest(row[name], trim=trim, ignore_case=ignore_case, hash_key=hash_key)
                           for name in row.keys()}
                numerics = {}
                if float_tol is not None:
                    for name in row.keys():
                        number = _numeric_value(row.get(name))
                        if number is not None:
                            numerics[name] = number
                preview_json = json.dumps(preview, ensure_ascii=False)
                entry = {
                    "key": None if strict_privacy else "[REDACTED]" if secret_key else sanitize(key_value, cell_chars),
                    "preview": preview_json,
                    "digests": digests,
                    "numerics": numerics,
                }
                cost = _row_memory(preview_json, len(preview), digests, numerics) if store.mode == "memory" else 0
                if not store.add(side, key_text, entry, cost):
                    duplicate_keys += 1
    for name in list(source.columns):
        if name not in seen:
            columns.append(name)
            stats[name] = _new_stats()
    return columns, stats, count, truncated, duplicate_keys, missing_keys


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
    baseline = sorted(left_values)
    edges = sorted({_quantile(baseline, step / 10) for step in range(1, 11)})
    if len(edges) < 2:
        return None
    psi = _psi(_bin_probabilities(edges, left_values), _bin_probabilities(edges, right_values))
    left_size, right_size = len(left_values), len(right_values)
    adequate = min(left_size, right_size) >= MIN_DRIFT_ROWS
    return {"column": name, "kind": "numeric", "psi": psi,
            "severity": _drift_severity(psi) if adequate else "insufficient_sample",
            "left_sample_size": left_size, "right_sample_size": right_size,
            "approximate": left_stats["numeric_seen"] > left_size or right_stats["numeric_seen"] > right_size,
            "sample_adequate": adequate, "min_sample_rows": MIN_DRIFT_ROWS}


def _categorical_drift(name, left_stats, right_stats, limit, strict_privacy):
    left_categories = left_stats["categories"]
    right_categories = right_stats["categories"]
    left_buckets = left_stats["category_buckets"]
    right_buckets = right_stats["category_buckets"]
    keys = sorted(set(left_categories) | set(right_categories))
    approximate = left_buckets is not None or right_buckets is not None or len(keys) > DRIFT_CATEGORIES
    if approximate:
        left_counts = left_buckets if left_buckets is not None else _bucket_counts(left_categories)
        right_counts = right_buckets if right_buckets is not None else _bucket_counts(right_categories)
    else:
        left_counts = [left_categories[key][0] if key in left_categories else 0 for key in keys]
        right_counts = [right_categories[key][0] if key in right_categories else 0 for key in keys]
    left_total, right_total = sum(left_counts), sum(right_counts)
    if not left_total or not right_total:
        return None
    left_probabilities = [count / left_total for count in left_counts]
    right_probabilities = [count / right_total for count in right_counts]
    psi = _psi(left_probabilities, right_probabilities)
    adequate = min(left_total, right_total) >= MIN_DRIFT_ROWS
    entry = {"column": name, "kind": "categorical", "psi": psi,
             "severity": _drift_severity(psi) if adequate else "insufficient_sample",
             "left_sample_size": left_total, "right_sample_size": right_total,
             "approximate": approximate,
             "sample_adequate": adequate, "min_sample_rows": MIN_DRIFT_ROWS}
    if approximate:
        entry["category_buckets"] = DRIFT_CATEGORIES
    if strict_privacy or is_secret_name(name):
        entry["categories_redacted"] = True
    elif not approximate:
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


def _distribution_drift(left_stats, right_stats, common, ignored, limit, strict_privacy):
    entries = []
    comparable = [name for name in common if name not in ignored]
    insufficient = not comparable
    approximate = False
    for name in comparable:
        left_type = _type_name(left_stats[name])
        right_type = _type_name(right_stats[name])
        entry = None
        if left_type == "number" and right_type == "number":
            entry = _numeric_drift(name, left_stats[name], right_stats[name])
        if entry is None:
            entry = _categorical_drift(name, left_stats[name], right_stats[name], limit, strict_privacy)
        if entry is None:
            insufficient = True
            continue
        insufficient |= not entry["sample_adequate"]
        approximate |= entry["approximate"]
        if entry["psi"] > 0:
            entries.append(entry)
    entries.sort(key=lambda entry: -entry["psi"])
    severity = "none"
    for entry in entries:
        if DRIFT_SEVERITY_RANK[entry["severity"]] > DRIFT_SEVERITY_RANK[severity]:
            severity = entry["severity"]
    if severity == "none" and insufficient:
        severity = "insufficient_sample"
    return {"drift_severity": severity, "drift_detected": severity in ("moderate", "major"),
            "drift_sample_insufficient": insufficient, "drift_approximate": approximate,
            "distribution_drift": entries}


def _key_examples(entries, limit):
    examples, count = [], 0
    for entry in entries:
        count += 1
        if len(examples) < limit:
            examples.append(entry["key"])
    return examples, count


def diff_sources(left, right, args):
    strict_privacy = bool(getattr(args, "strict_privacy", False))
    if strict_privacy and getattr(args, "float_tol", None) is not None:
        raise DataError("conflicting_options", "--strict-privacy cannot use --float-tol, which retains numeric cells.")
    if left.format == "sqlite":
        with readonly_database(left.path) as connection:
            left.table = choose_table(connection, args.table_left)
    if right.format == "sqlite":
        with readonly_database(right.path) as connection:
            right.table = choose_table(connection, args.table_right)
    store = _KeyStore() if args.key else None
    try:
        return _compare_sources(left, right, args, store, strict_privacy)
    finally:
        if store is not None:
            store.close()


def _compare_sources(left, right, args, store, strict_privacy):
    want_drift = bool(getattr(args, "drift", False) or getattr(args, "fail_on_drift", None))
    hash_key = os.urandom(32) if strict_privacy and args.key else None
    float_tol = getattr(args, "float_tol", None)
    scan_options = dict(
        key=args.key, cell_chars=args.cell_chars,
        trim=bool(getattr(args, "trim", False)), ignore_case=bool(getattr(args, "ignore_case", False)),
        float_tol=float_tol, drift=want_drift, store=store, strict_privacy=strict_privacy, hash_key=hash_key,
    )
    left_columns, left_stats, left_rows, left_truncated, left_dups, left_missing = _scan(
        left, args.max_scan_rows, side="left", **scan_options,
    )
    right_columns, right_stats, right_rows, right_truncated, right_dups, right_missing = _scan(
        right, args.max_scan_rows, side="right", **scan_options,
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
        "strict_privacy": strict_privacy,
        "columns_added": columns_added,
        "columns_removed": columns_removed,
        "type_changes": type_changes,
        "null_rate_changes": null_rate_changes,
    }
    if ignore_spec is not None:
        result["ignored_columns"] = ignored

    if want_drift:
        result.update(_distribution_drift(left_stats, right_stats, common, set(ignored), args.limit, strict_privacy))

    if args.key:
        if args.key not in left_set or args.key not in right_set:
            raise DataError("unknown_column", "Key column must exist in both inputs: " + args.key)
        preview_limit = 0 if strict_privacy else args.limit
        added_keys, added_count = _key_examples(store.only("right"), preview_limit)
        removed_keys, removed_count = _key_examples(store.only("left"), preview_limit)
        changed = []
        changed_count = 0
        shared = [name for name in common if name != args.key and name not in ignored]
        null_digest = value_digest(None, hash_key=hash_key)
        for left_entry, right_entry in store.possible_changes():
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
                if len(changed) < preview_limit:
                    left_row = json.loads(left_entry["preview"])
                    right_row = json.loads(right_entry["preview"])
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
            "key_comparison_complete": not (left_dups or right_dups or left_missing or right_missing
                                            or incomplete_input_reasons((result["left"], result["right"]), result["truncated"])),
            "keys_added": added_keys,
            "keys_removed": removed_keys,
            "keys_added_count": added_count,
            "keys_removed_count": removed_count,
            "rows_changed": changed,
            "rows_changed_count": changed_count,
            "duplicate_key_rows_left": left_dups,
            "duplicate_key_rows_right": right_dups,
            "missing_key_rows_left": left_missing,
            "missing_key_rows_right": right_missing,
        })
    return result
