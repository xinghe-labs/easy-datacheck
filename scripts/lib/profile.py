"""Bounded column statistics and SQLite schema inspection."""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections import Counter
from contextlib import closing

from .common import DEFAULT_CELL, DataError, is_secret_name, clipped, quote_identifier, typed
from .source import choose_table, readonly_database, table_names

DISTINCT_CAP = 2048
FREQUENCY_CAP = 256
NUMERIC_SAMPLE = 4096
LEADING_ZERO_RE = re.compile(r"[+-]?0\d+")


class ColumnStats:
    def __init__(self, name):
        self.name = name
        self.types = Counter()
        self.present = 0
        self.nulls = 0
        self.distinct = set()
        self.distinct_capped = False
        self.frequencies = {}
        self.frequency_approximate = False
        self.numeric_count = 0
        self.minimum = self.maximum = None
        self.mean = 0.0
        self.m2 = 0.0
        self.leading_zero_numeric = 0
        self.whitespace_issues = 0
        self.min_length = self.max_length = None
        self.numbers = []
        self.rng = random.Random(42)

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
        serialized = json.dumps(value, ensure_ascii=False, sort_keys=True)
        key = hashlib.sha256((kind + ":" + serialized).encode("utf-8")).digest()
        if key not in self.distinct:
            if len(self.distinct) < DISTINCT_CAP:
                self.distinct.add(key)
            else:
                self.distinct_capped = True
        if key in self.frequencies:
            self.frequencies[key][1] += 1
        elif len(self.frequencies) < FREQUENCY_CAP:
            self.frequencies[key] = [clipped(value, 200), 1, 0]
        else:
            least = min(self.frequencies, key=lambda item: self.frequencies[item][1])
            count = self.frequencies.pop(least)[1]
            self.frequencies[key] = [clipped(value, 200), count + 1, count]
            self.frequency_approximate = True
        if kind in ("int", "float"):
            self.numeric_count += 1
            number = float(value)
            self.minimum = number if self.minimum is None else min(self.minimum, number)
            self.maximum = number if self.maximum is None else max(self.maximum, number)
            delta = number - self.mean
            self.mean += delta / self.numeric_count
            self.m2 += delta * (number - self.mean)
            if len(self.numbers) < NUMERIC_SAMPLE:
                self.numbers.append(number)
            else:
                index = self.rng.randrange(self.numeric_count)
                if index < NUMERIC_SAMPLE:
                    self.numbers[index] = number

    def result(self, rows, top_k):
        kinds = set(self.types)
        kind = "null" if not kinds else next(iter(kinds)) if len(kinds) == 1 else "float" if kinds <= {"int", "float"} else "mixed"
        nulls = self.nulls + rows - self.present
        non_null = self.present - self.nulls
        flags = []
        if rows and nulls / rows >= 0.5:
            flags.append("high_null_rate")
        if kind == "mixed":
            flags.append("mixed_types")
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
                  "is_unique": (len(self.distinct) == non_null) if not self.distinct_capped and non_null > 0 else None,
                  "top_values_approximate": self.frequency_approximate,
                  "top_values": [{"value": value, "count": count, "max_count_error": error}
                                 for value, count, error in sorted(self.frequencies.values(), key=lambda item: (-item[1], item[0]))[:top_k]],
                  "anomalies": flags}
        if self.numbers:
            values = sorted(self.numbers)
            # Nearest-rank p95; use an overflow-safe midpoint for even samples.
            middle = len(values) // 2
            median = values[middle] if len(values) % 2 else values[middle - 1] / 2 + values[middle] / 2
            result["numeric"] = {"count": self.numeric_count, "min": self.minimum, "max": self.maximum,
                                 "mean": self.mean, "stddev": math.sqrt(self.m2 / self.numeric_count),
                                 "median": median,
                                 "p25": values[max(0, math.ceil(len(values) * .25) - 1)],
                                 "p75": values[max(0, math.ceil(len(values) * .75) - 1)],
                                 "p95": values[max(0, math.ceil(len(values) * .95) - 1)],
                                 "p99": values[max(0, math.ceil(len(values) * .99) - 1)],
                                 "quantiles_approximate": self.numeric_count > NUMERIC_SAMPLE,
                                 "quantile_sample_size": len(values)}
        if self.types.get("string"):
            result["string_length"] = {"min": self.min_length, "max": self.max_length}
        if is_secret_name(self.name):
            for item in result["top_values"]:
                item["value"] = "[REDACTED]"
            if "numeric" in result:
                result["numeric"] = {"count": self.numeric_count, "redacted": True}
            if "string_length" in result:
                result["string_length"] = {"redacted": True}
        return result


def tabular_profile(source, max_scan_rows, top_k):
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
    return {**source.metadata(), "scanned_rows": count, "row_count": None if truncated else count,
            "row_count_is_exact": not truncated, "truncated": truncated,
            "column_names": list(columns), "columns": [value.result(count, top_k) for value in columns.values()],
            "anomalies": ["malformed_rows"] if source.malformed_rows else []}


def sqlite_profile(source, args):
    with readonly_database(source.path) as connection:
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
        result["table_profile"] = tabular_profile(source, args.max_scan_rows, args.top_k)
    return result
