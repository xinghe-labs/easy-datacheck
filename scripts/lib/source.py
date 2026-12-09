"""Streaming readers and strictly read-only SQLite snapshots."""
from __future__ import annotations

import codecs
import csv
import datetime as dt
import gzip
import importlib
import json
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .common import DataError, MAX_COLUMNS, MAX_FIELD, MAX_RECORD, quote_identifier

csv.field_size_limit(MAX_FIELD)
FORMATS = {".csv": "csv", ".tsv": "tsv", ".jsonl": "jsonl", ".ndjson": "jsonl",
           ".json": "json", ".sqlite": "sqlite", ".db": "sqlite", ".log": "log", ".txt": "log",
           ".parquet": "parquet"}


def detect_format(path):
    name = path.name.lower()
    if name.endswith(".gz"):
        name = name[:-3]
    suffix = Path(name).suffix
    if suffix not in FORMATS:
        raise DataError("unsupported_format", "Supported: CSV, TSV, JSONL/NDJSON, JSON, SQLite/DB, LOG/TXT, Parquet and .gz variants.")
    return FORMATS[suffix]


def binary_open(path):
    return gzip.open(path, "rb") if path.suffix.lower() == ".gz" else path.open("rb")


def _parquet_value(value):
    """Make DuckDB scalar types JSON-safe without importing optional modules."""
    if isinstance(value, dict):
        return {str(key): _parquet_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_parquet_value(item) for item in value]
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def detect_encoding(path):
    with binary_open(path) as stream:
        # One extra byte distinguishes "sample is the whole file" from "more follows".
        probe = stream.read(65537)
    sample, at_eof = probe[:65536], len(probe) < 65537
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    for bom in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        if sample.startswith(bom):
            # final=True only at real EOF, so a surrogate pair split at the
            # 64 KiB boundary is not a false failure.
            try:
                codecs.getincrementaldecoder("utf-16")().decode(sample, final=at_eof)
            except UnicodeDecodeError as exc:
                raise DataError("encoding_error", "UTF-16 input is truncated or contains an invalid surrogate; transcode it before retrying.") from exc
            return "utf-16"
    for encoding in ("utf-8", "gb18030"):
        try:
            codecs.getincrementaldecoder(encoding)().decode(sample, final=False)
            return encoding
        except UnicodeDecodeError:
            pass
    raise DataError("encoding_error", "Input is not UTF-8, UTF-16, or GB18030/GBK; transcode it before retrying.")


@contextmanager
def text_open(path, encoding):
    import io
    with binary_open(path) as stream:
        with io.TextIOWrapper(stream, encoding=encoding, errors="strict", newline="") as text:
            yield text


def bounded_lines(stream):
    while True:
        line = stream.readline(MAX_RECORD + 1)
        if not line:
            return
        if len(line) > MAX_RECORD:
            while line and not line.endswith("\n"):
                line = stream.readline(MAX_RECORD + 1)
            yield None
        else:
            yield line


def deadline(connection, seconds=5.0):
    start = time.monotonic()
    connection.set_progress_handler(lambda: int(time.monotonic() - start > seconds), 1000)


@contextmanager
def sqlite_snapshot_path(path):
    """Yield a plain SQLite path, decompressing .gz into a bounded temporary snapshot."""
    path = Path(path)
    if path.suffix.lower() != ".gz":
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="easy-datacheck-") as temp:
        target = Path(temp) / "snapshot.sqlite"
        with binary_open(path) as src, target.open("wb") as dst:
            size = 0
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > 512 * 1024 * 1024:
                    raise DataError("resource_limit", "Compressed SQLite exceeds the 512 MiB snapshot limit.")
                dst.write(chunk)
        yield target


@contextmanager
def readonly_database(path):
    with sqlite_snapshot_path(path) as target:
        connection = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            connection.execute("PRAGMA query_only = ON")
            if hasattr(connection, "setlimit"):
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 * 1024 * 1024)
            if hasattr(connection, "enable_load_extension"):
                connection.enable_load_extension(False)
            deadline(connection)
            yield connection
        finally:
            connection.close()


def table_names(connection):
    rows = connection.execute("SELECT name, type FROM sqlite_master WHERE type IN ('table','view') "
                              "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchmany(10001)
    if len(rows) > 10000:
        raise DataError("resource_limit", "Database exceeds the 10000-table/view schema limit.")
    return rows


def choose_table(connection, table):
    names = [row[0] for row in table_names(connection)]
    if table is not None:
        if table not in names:
            raise DataError("unknown_table", "Table/view does not exist: " + table)
        return table
    if len(names) != 1:
        raise DataError("table_required", "Specify --table for a database with zero or multiple tables/views.")
    return names[0]


def json_values(stream):
    """Incrementally decode JSON arrays; a root object is one bounded record."""
    decoder = json.JSONDecoder(parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Non-finite JSON number")))
    buffer, eof = "", False

    def read_more():
        nonlocal buffer, eof
        chunk = stream.read(32768)
        eof = not chunk
        buffer += chunk
        if len(buffer) > MAX_RECORD + 32768:
            raise DataError("resource_limit", "JSON record exceeds 4 MiB; use smaller records or JSONL.")

    def whitespace():
        nonlocal buffer
        buffer = buffer.lstrip()
        while not buffer and not eof:
            read_more()
            buffer = buffer.lstrip()

    whitespace()
    if not buffer:
        raise DataError("invalid_json", "JSON input is empty.")
    array = buffer.startswith("[")
    if array:
        buffer = buffer[1:]
        whitespace()
        if buffer.startswith("]"):
            buffer = buffer[1:]
            whitespace()
            if buffer:
                raise DataError("invalid_json", "Unexpected content after JSON array.")
            return
    while True:
        whitespace()
        while True:
            try:
                value, end = decoder.raw_decode(buffer)
                remainder = buffer[end:].lstrip()
                if not eof and (end == len(buffer) or array and (not remainder or remainder[0] not in ",]")):
                    read_more()
                    continue
                break
            except json.JSONDecodeError as exc:
                if eof:
                    raise DataError("invalid_json", "Malformed JSON: " + str(exc)) from exc
                read_more()
        if end > MAX_RECORD:
            raise DataError("resource_limit", "JSON record exceeds 4 MiB; use smaller records or JSONL.")
        buffer = buffer[end:]
        if not array and not isinstance(value, dict):
            raise DataError("invalid_json", "JSON root must be an array or object.")
        yield value
        whitespace()
        if not array:
            if buffer:
                raise DataError("invalid_json", "Unexpected content after JSON object.")
            return
        if buffer.startswith("]"):
            buffer = buffer[1:]
            whitespace()
            if buffer:
                raise DataError("invalid_json", "Unexpected content after JSON array.")
            return
        if not buffer.startswith(","):
            raise DataError("invalid_json", "Expected comma or closing bracket in JSON array.")
        buffer = buffer[1:]


class DataSource:
    def __init__(self, path, table=None):
        self.path = Path(path).expanduser().resolve()
        if not self.path.is_file():
            raise DataError("file_not_found", "Input is not a readable file: " + str(self.path))
        self.format = detect_format(self.path)
        self.encoding = None if self.format in ("sqlite", "parquet") else detect_encoding(self.path)
        self.table = table
        self.columns = []
        self.malformed_rows = 0
        self.warnings = []
        self.cells_truncated = 0

    def metadata(self):
        return {"path": str(self.path), "format": self.format, "encoding": self.encoding,
                "table": self.table, "malformed_rows": self.malformed_rows,
                "warnings": self.warnings, "cells_truncated": self.cells_truncated}

    def warn(self, message):
        if message not in self.warnings and len(self.warnings) < 10:
            self.warnings.append(message)

    def normalize(self, value):
        row = value if isinstance(value, dict) else {"value": value}
        result = {}
        for key, item in row.items():
            if key not in self.columns:
                if len(self.columns) >= MAX_COLUMNS:
                    raise DataError("resource_limit", "Input exceeds the 256-column limit.")
                if len(key) > 1024:
                    raise DataError("resource_limit", "Column name exceeds 1024 characters.")
                self.columns.append(key)
            if isinstance(item, (dict, list)):
                item = json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if isinstance(item, str) and len(item) > MAX_FIELD:
                item = item[:MAX_FIELD]
                self.cells_truncated += 1
            result[key] = item
        return result

    def rows(self):
        if self.format == "log":
            raise DataError("unsupported_operation", "Use profile or logs for plain text logs.")
        if self.format == "parquet":
            try:
                duckdb = importlib.import_module("duckdb")
            except Exception as exc:
                raise DataError("optional_dependency_missing", "Parquet inputs require optional package 'duckdb'. Install it in an authorized environment.") from exc
            connection = duckdb.connect(":memory:")
            try:
                connection.execute("PRAGMA enable_progress_bar=false")
                path_sql = str(self.path).replace("'", "''")
                cursor = connection.execute("SELECT * FROM read_parquet('" + path_sql + "')")
                self.columns = [item[0] for item in (cursor.description or [])]
                if len(self.columns) > MAX_COLUMNS:
                    raise DataError("resource_limit", "Input exceeds the 256-column limit.")
                if hasattr(cursor, "fetchmany"):
                    while True:
                        batch = cursor.fetchmany(1024)
                        if not batch:
                            break
                        for values in batch:
                            yield self.normalize(dict(zip(self.columns, (_parquet_value(item) for item in values))))
                else:
                    for values in cursor.fetchall():
                        yield self.normalize(dict(zip(self.columns, (_parquet_value(item) for item in values))))
            finally:
                connection.close()
            return
        if self.format == "sqlite":
            with readonly_database(self.path) as connection:
                self.table = choose_table(connection, self.table)
                cursor = connection.execute("SELECT * FROM " + quote_identifier(self.table))
                self.columns = [item[0] for item in cursor.description]
                if len(self.columns) > MAX_COLUMNS:
                    raise DataError("resource_limit", "Input exceeds the 256-column limit.")
                for values in cursor:
                    yield self.normalize(dict(zip(self.columns, values)))
            return
        with text_open(self.path, self.encoding) as stream:
            if self.format in ("csv", "tsv"):
                def csv_lines():
                    for line in bounded_lines(stream):
                        if line is None:
                            raise DataError("resource_limit", "CSV physical line exceeds 4 MiB.")
                        yield line

                reader = csv.reader(csv_lines(), delimiter="\t" if self.format == "tsv" else ",", strict=True)
                try:
                    headers = next(reader)
                except StopIteration:
                    return
                if len(headers) > MAX_COLUMNS:
                    raise DataError("resource_limit", "Input exceeds the 256-column limit.")
                for index, name in enumerate(headers):
                    original = name.strip() or "column_" + str(index + 1)
                    name, suffix = original, 2
                    while name in self.columns:
                        name = original + "_" + str(suffix)
                        suffix += 1
                    if name != original or not headers[index].strip():
                        self.warn("Empty/duplicate CSV headers were assigned unique names.")
                    if len(name) > 1024:
                        raise DataError("resource_limit", "Column name exceeds 1024 characters.")
                    self.columns.append(name)
                while True:
                    try:
                        values = next(reader)
                    except StopIteration:
                        return
                    except csv.Error:
                        self.malformed_rows += 1
                        self.warn("Malformed CSV records were skipped.")
                        continue
                    if not values:
                        continue
                    if len(values) != len(self.columns):
                        self.malformed_rows += 1
                        self.warn("CSV records with mismatched column counts were skipped.")
                        continue
                    yield self.normalize(dict(zip(self.columns, values)))
            elif self.format == "jsonl":
                for line in bounded_lines(stream):
                    if line is not None and not line.strip():
                        continue
                    try:
                        if line is None:
                            raise ValueError("Oversized record")
                        value = json.loads(line, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
                    except (ValueError, RecursionError):
                        self.malformed_rows += 1
                        self.warn("Malformed/oversized JSONL records were skipped.")
                        continue
                    yield self.normalize(value)
            else:
                yield from (self.normalize(value) for value in json_values(stream))
