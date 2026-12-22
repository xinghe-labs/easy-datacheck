"""Bounded column statistics and SQLite schema inspection."""
from __future__ import annotations

import hashlib
import heapq
import json
import math
import random
import re
from collections import Counter
from contextlib import closing

from .common import DEFAULT_CELL, DataError, is_secret_name, clipped, quote_identifier, typed, value_shape
from .source import choose_table, deadline, readonly_database, table_names

DISTINCT_CAP = 2048
FREQUENCY_CAP = 256
NUMERIC_SAMPLE = 4096
SHORT_KEY_LIMIT = 64
PROPOSAL_VALUE_CHARS = 1024
LEADING_ZERO_RE = re.compile(r"[+-]?0\d+")


def dedup_key(kind, value):
    """Return a hashable key for distinct/frequency counting.

    Hashing every cell dominated profiling time on wide files (100k rows x 4
    columns took ~6s), so short scalars are used as tuple keys directly and
    only long or structured values go through a digest. The digest keeps memory
    bounded by ``DISTINCT_CAP`` no matter how large a single cell is.
    """
    if kind in ("int", "bool"):
        return (kind, value)
    if kind == "float":
        if value != value:  # NaN never equals itself; keep every NaN together.
            return (kind, "nan")
        return (kind, 0.0 if value == 0 else value)  # -0.0 and 0.0 are equal.
    if kind in ("string", "datetime"):
        text = value if isinstance(value, str) else str(value)
        if len(text) <= SHORT_KEY_LIMIT:
            return (kind, text)
        return (kind, hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest())
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return (kind, hashlib.sha256(serialized.encode("utf-8", "surrogatepass")).digest())


class ColumnStats:
    def __init__(self, name):
        self.name = name
        self.types = Counter()
        self.present = 0
        self.nulls = 0
        self.distinct = set()
        self.distinct_capped = False
        self.frequencies = {}
        self.frequency_values = {}
        self.frequency_approximate = False
        self.heap = []
        self.sequence = 0
        self.numeric_count = 0
        self.zero_count = 0
        self.negative_count = 0
        self.minimum = self.maximum = None
        self.exact_minimum = self.exact_maximum = None
        self.mean = 0.0
        self.m2 = 0.0
        self.leading_zero_numeric = 0
        self.whitespace_issues = 0
        self.min_length = self.max_length = None
        self.shapes = Counter()
        self.numbers = []
        self.rng = random.Random(42)

    def _push(self, key, count):
        """Track a (count, insertion order) entry for the eviction heap."""
        self.sequence += 1
        heapq.heappush(self.heap, (count, self.sequence, key))
        if len(self.heap) > FREQUENCY_CAP * 4:
            self.heap = [(entry[1], index, name) for index, (name, entry) in enumerate(self.frequencies.items())]
            heapq.heapify(self.heap)

    def _pop_least(self):
        """Return the least frequent tracked key, discarding stale entries."""
        while self.heap:
            count, _, key = heapq.heappop(self.heap)
            entry = self.frequencies.get(key)
            if entry is not None and entry[1] == count:
                return key
        return next(iter(self.frequencies))

    def add(self, value):
        self.present += 1
        raw = value
        kind, value = typed(value)
        if kind == "null":
            self.nulls += 1
            return
        self.types[kind] += 1
        if kind == "string":
            length = len(value)
            self.min_length = length if self.min_length is None else min(self.min_length, length)
            self.max_length = length if self.max_length is None else max(self.max_length, length)
        if isinstance(raw, str):
            stripped = raw.strip()
            if stripped and raw != stripped:
                self.whitespace_issues += 1
            if kind == "int" and LEADING_ZERO_RE.fullmatch(stripped):
                self.leading_zero_numeric += 1
        key = dedup_key(kind, value)
        if key not in self.distinct:
            if len(self.distinct) < DISTINCT_CAP:
                self.distinct.add(key)
            else:
                self.distinct_capped = True
        if key in self.frequencies:
            entry = self.frequencies[key]
            entry[1] += 1
            self._push(key, entry[1])
        elif len(self.frequencies) < FREQUENCY_CAP:
            self.frequencies[key] = [clipped(value, 200), 1, 0]
            if kind == "string" and len(value) <= PROPOSAL_VALUE_CHARS:
                self.frequency_values[key] = value
            self._push(key, 1)
        else:
            least = self._pop_least()
            count = self.frequencies.pop(least)[1]
            self.frequency_values.pop(least, None)
            self.frequencies[key] = [clipped(value, 200), count + 1, count]
            if kind == "string" and len(value) <= PROPOSAL_VALUE_CHARS:
                self.frequency_values[key] = value
            self._push(key, count + 1)
            self.frequency_approximate = True
        if kind in ("int", "float"):
            self.numeric_count += 1
            number = float(value)
            if number == 0:
                self.zero_count += 1
            if number < 0:
                self.negative_count += 1
            self.minimum = number if self.minimum is None else min(self.minimum, number)
            self.maximum = number if self.maximum is None else max(self.maximum, number)
            # Keep the typed int/float for exact bounds: float(value) rounds
            # integers above 2**53 and would make proposed min/max rules fail.
            self.exact_minimum = value if self.exact_minimum is None else min(self.exact_minimum, value)
            self.exact_maximum = value if self.exact_maximum is None else max(self.exact_maximum, value)
            delta = number - self.mean
            self.mean += delta / self.numeric_count
            self.m2 += delta * (number - self.mean)
            if len(self.numbers) < NUMERIC_SAMPLE:
                self.numbers.append(number)
            else:
                index = self.rng.randrange(self.numeric_count)
                if index < NUMERIC_SAMPLE:
                    self.numbers[index] = number
        if kind in ("string", "datetime"):
            shape = value_shape(str(raw))
            if shape:
                if shape in self.shapes or len(self.shapes) < FREQUENCY_CAP:
                    self.shapes[shape] += 1
                else:
                    least = min(self.shapes, key=self.shapes.get)
                    count = self.shapes.pop(least)
                    self.shapes[shape] = count + 1

    def proposal_hints(self, top_k=20):
        """Exact bounds and untruncated frequent values for check --propose."""
        entries = sorted(self.frequencies.items(), key=lambda item: (-item[1][1], item[1][0]))[:top_k]
        values = [self.frequency_values[key] for key, _ in entries if key in self.frequency_values]
        complete = len(values) == len(entries)
        return {"min": self.exact_minimum, "max": self.exact_maximum,
                "values": values if complete and values else None}

    def result(self, rows, top_k, strict_privacy=False):
        kinds = set(self.types)
        kind = "null" if not kinds else next(iter(kinds)) if len(kinds) == 1 else "float" if kinds <= {"int", "float"} else "mixed"
        nulls = self.nulls + rows - self.present
        non_null = self.present - self.nulls
        is_unique = (len(self.distinct) == non_null) if not self.distinct_capped and non_null > 0 else None
        flags = []
        if rows and nulls / rows >= 0.5:
            flags.append("high_null_rate")
        if kind == "mixed":
            flags.append("mixed_types")
            numeric_count = self.types.get("int", 0) + self.types.get("float", 0)
            if non_null > 0 and numeric_count / non_null >= 0.9:
                flags.append("mostly_numeric")
        if len(self.distinct) == 1 and non_null >= 2 and nulls == 0:
            flags.append("constant_value")
        if self.leading_zero_numeric > 0:
            flags.append("leading_zero_numeric")
        if self.whitespace_issues > 0:
            flags.append("leading_trailing_whitespace")
        result = {"name": self.name, "type": kind, "type_counts": dict(self.types),
                  "null_count": nulls, "null_rate": nulls / rows if rows else 0,
                  "distinct_count": len(self.distinct), "distinct_capped": self.distinct_capped,
                  "duplicate_count": None if self.distinct_capped else non_null - len(self.distinct),
                  "is_unique": is_unique,
                  "top_values_approximate": self.frequency_approximate,
                  "top_values": [{"value": value, "count": count, "max_count_error": error}
                                 for value, count, error in sorted(self.frequencies.values(), key=lambda item: (-item[1], item[0]))[:top_k]],
                  "bottom_values": [{"value": value, "count": count, "max_count_error": error}
                                   for value, count, error in sorted(self.frequencies.values(), key=lambda item: (item[1], item[0]))[:top_k]],
                  "bottom_values_exact": not self.frequency_approximate,
                  "anomalies": flags}
        if self.shapes:
            result["top_shapes"] = [{"shape": shape, "count": count}
                                    for shape, count in sorted(self.shapes.items(), key=lambda item: (-item[1], item[0]))[:min(top_k, 5)]]
        if kind == "null":
            role = "empty"
        elif kind == "bool":
            role = "boolean"
        elif kind == "datetime":
            role = "temporal"
        elif is_unique is True and non_null >= 2 and kind in ("int", "string"):
            role = "identifier"
        elif kind in ("int", "float"):
            role = "metric"
        elif kind == "string" and not self.distinct_capped and len(self.distinct) <= 50 and (non_null >= 5 or len(self.distinct) < non_null):
            role = "dimension"
        elif kind == "string":
            role = "text"
        else:
            role = "mixed"
        result["suggested_role"] = role
        if self.numbers:
            values = sorted(self.numbers)
            # Nearest-rank p95; use an overflow-safe midpoint for even samples.
            middle = len(values) // 2
            median = values[middle] if len(values) % 2 else values[middle - 1] / 2 + values[middle] / 2
            p25 = values[max(0, math.ceil(len(values) * .25) - 1)]
            p75 = values[max(0, math.ceil(len(values) * .75) - 1)]
            result["numeric"] = {"count": self.numeric_count, "min": self.minimum, "max": self.maximum,
                                 "mean": self.mean, "stddev": math.sqrt(self.m2 / self.numeric_count),
                                 "median": median,
                                 "p25": p25,
                                 "p75": p75,
                                 "p95": values[max(0, math.ceil(len(values) * .95) - 1)],
                                 "p99": values[max(0, math.ceil(len(values) * .99) - 1)],
                                 "quantiles_approximate": self.numeric_count > NUMERIC_SAMPLE,
                                 "quantile_sample_size": len(values),
                                 "zero_count": self.zero_count,
                                 "negative_count": self.negative_count}
            if len(values) >= 4:
                iqr = p75 - p25
                if iqr > 0:
                    lower_1_5, upper_1_5 = p25 - 1.5 * iqr, p75 + 1.5 * iqr
                    lower_3_0, upper_3_0 = p25 - 3.0 * iqr, p75 + 3.0 * iqr
                    result["numeric"]["outliers"] = {
                        "iqr_1_5_count": sum(1 for value in values if value < lower_1_5 or value > upper_1_5),
                        "extreme_3_0_count": sum(1 for value in values if value < lower_3_0 or value > upper_3_0),
                        "sample_size": len(values),
                    }
        if self.types.get("string"):
            result["string_length"] = {"min": self.min_length, "max": self.max_length}
        if is_secret_name(self.name):
            for item in result["top_values"]:
                item["value"] = "[REDACTED]"
            for item in result["bottom_values"]:
                item["value"] = "[REDACTED]"
            if "top_shapes" in result:
                for item in result["top_shapes"]:
                    item["shape"] = "[REDACTED]"
            if "numeric" in result:
                result["numeric"] = {"count": self.numeric_count, "redacted": True}
            if "string_length" in result:
                result["string_length"] = {"redacted": True}
        if strict_privacy:
            for item in result["top_values"]:
                item["value"] = "[STRICT_PRIVACY]"
            for item in result["bottom_values"]:
                item["value"] = "[STRICT_PRIVACY]"
            if "numeric" in result:
                result["numeric"] = {"count": self.numeric_count, "strict_privacy": True}
        return result


def tabular_profile(source, max_scan_rows, top_k, strict_privacy=False, hints=None):
    columns = {}
    count, truncated = 0, False
    scanned_names = []
    with closing(source.rows()) as iterator:
        for row in iterator:
            if count >= max_scan_rows:
                truncated = True
                break
            count += 1
            scanned_names = list(source.columns)
            for name, value in row.items():
                if name not in columns:
                    columns[name] = ColumnStats(name)
                columns[name].add(value)
    for name in scanned_names if count else source.columns:
        if name not in columns:
            columns[name] = ColumnStats(name)
    if hints is not None:
        for name, stats in columns.items():
            hints[name] = stats.proposal_hints()
    result = {**source.metadata(), "scanned_rows": count, "row_count": None if truncated else count,
              "row_count_is_exact": not truncated, "truncated": truncated,
              "column_names": list(columns), "columns": [value.result(count, top_k, strict_privacy) for value in columns.values()],
              "anomalies": ["malformed_rows"] if source.malformed_rows else []}
    if strict_privacy:
        result["strict_privacy"] = True
    return result


def sqlite_profile(source, args, strict_privacy=False):
    strict_privacy = bool(strict_privacy or getattr(args, "strict_privacy", False))
    with readonly_database(source.path) as connection:
        # Schema counts are metadata queries; the 5-second query deadline keeps
        # a pathological database from stalling profile (row scans are unlimited).
        deadline(connection)
        names = table_names(connection)
        if args.table:
            choose_table(connection, args.table)
        tables = []
        for name, kind in names[:args.limit]:
            quoted = quote_identifier(name)
            schema = connection.execute("PRAGMA table_info(" + quoted + ")").fetchall()
            if len(schema) > 256:
                raise DataError("resource_limit", "Table exceeds the 256-column limit: " + name)
            indexes = []
            for item in connection.execute("PRAGMA index_list(" + quoted + ")"):
                indexes.append({"name": item[1], "unique": bool(item[2]),
                                "columns": [col[2] for col in connection.execute("PRAGMA index_info(" + quote_identifier(item[1]) + ")")]})
                if len(indexes) > args.limit:
                    break
            tables.append({"name": name, "kind": kind,
                           "row_count": connection.execute("SELECT count(*) FROM " + quoted).fetchone()[0],
                           "columns": [{"name": item[1], "declared_type": item[2], "not_null": bool(item[3]),
                                        "primary_key_position": item[5]} for item in schema[:256]],
                           "primary_keys": [item[1] for item in sorted(schema, key=lambda item: item[5]) if item[5]],
                           "indexes": indexes[:args.limit], "indexes_truncated": len(indexes) > args.limit})
    result = {**source.metadata(), "tables": tables, "table_count": len(names), "tables_truncated": len(names) > args.limit}
    if args.table:
        result["table_profile"] = tabular_profile(source, args.max_scan_rows, args.top_k, strict_privacy)
    if strict_privacy:
        result["strict_privacy"] = True
    return result
