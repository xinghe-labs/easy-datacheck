"""Streaming readers and strictly read-only SQLite snapshots."""
from __future__ import annotations

import codecs
import csv
import datetime as dt
import gzip
import importlib
import io
import json
import math
import re
import sqlite3
import sys
import tempfile
import time
import zipfile
import zlib
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

from .common import DataError, MAX_COLUMNS, MAX_FIELD, MAX_RECORD, quote_identifier

csv.field_size_limit(MAX_FIELD)
FORMATS = {".csv": "csv", ".tsv": "tsv", ".jsonl": "jsonl", ".ndjson": "jsonl",
           ".json": "json", ".sqlite": "sqlite", ".db": "sqlite", ".log": "log", ".txt": "log",
           ".parquet": "parquet", ".xlsx": "xlsx"}
XLSX_ENTRY_LIMIT = 64 * 1024 * 1024
SNAPSHOT_LIMIT = 512 * 1024 * 1024


def detect_format(path):
    name = path.name.lower()
    if name.endswith(".gz"):
        name = name[:-3]
    suffix = Path(name).suffix
    if suffix not in FORMATS:
        raise DataError("unsupported_format", "Supported: CSV, TSV, JSONL/NDJSON, JSON, SQLite/DB, LOG/TXT, Parquet, XLSX and .gz variants.")
    return FORMATS[suffix]


def parse_delimiter(value):
    """Normalize a CSV/TSV delimiter override; None keeps the format default."""
    if value is None:
        return None
    if value.lower() in ("\\t", "tab"):
        return "\t"
    if len(value) != 1 or value in ("\r", "\n"):
        raise DataError("invalid_arguments", "Delimiter must be a single character (or 'tab'/'\\t').")
    return value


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
    return _detect_encoding_from_probe(probe)


def _detect_encoding_from_probe(probe):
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
    with binary_open(path) as stream:
        with io.TextIOWrapper(stream, encoding=encoding, errors="strict", newline="") as text:
            yield text


def bounded_lines(stream):
    for line, _ in bounded_lines_with_prefix(stream):
        yield line


def bounded_lines_with_prefix(stream):
    """Yield (line, None) for normal lines and (None, prefix) for oversized ones."""
    while True:
        line = stream.readline(MAX_RECORD + 1)
        if not line:
            return
        if len(line) > MAX_RECORD:
            prefix = line[:256]
            while line and not line.endswith("\n"):
                line = stream.readline(MAX_RECORD + 1)
            yield None, prefix
        else:
            yield line, None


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
                if size > SNAPSHOT_LIMIT:
                    raise DataError("resource_limit", "Compressed SQLite exceeds the 512 MiB snapshot limit.")
                dst.write(chunk)
        yield target


@contextmanager
def parquet_path(path):
    """Yield a plain Parquet path, decompressing .gz into a bounded temporary snapshot."""
    path = Path(path)
    if path.suffix.lower() != ".gz":
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="easy-datacheck-") as temp:
        target = Path(temp) / "snapshot.parquet"
        with binary_open(path) as src, target.open("wb") as dst:
            size = 0
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > SNAPSHOT_LIMIT:
                    raise DataError("resource_limit", "Compressed Parquet exceeds the 512 MiB snapshot limit.")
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


def _xlsx_local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _xlsx_attribute(element, name):
    for key, value in element.attrib.items():
        if key == name or _xlsx_local(key) == name:
            return value
    return None


def _xlsx_info(archive, name):
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise DataError("invalid_xlsx", "Missing XLSX archive part: " + name) from exc
    if info.file_size > XLSX_ENTRY_LIMIT:
        raise DataError("resource_limit", "XLSX archive entry exceeds the 64 MiB limit: " + name)
    return info


class _XlsxReader:
    def __init__(self, stream, name):
        self.stream = stream
        self.name = name
        self.count = 0

    def read(self, size=-1):
        try:
            chunk = self.stream.read(size)
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            raise DataError("invalid_xlsx", "Corrupt XLSX archive entry: " + self.name) from exc
        self.count += len(chunk)
        if self.count > XLSX_ENTRY_LIMIT:
            raise DataError("resource_limit", "XLSX archive entry exceeds the 64 MiB decompressed limit: " + self.name)
        return chunk

    def close(self):
        self.stream.close()


def _xlsx_read(archive, name):
    reader = _XlsxReader(archive.open(_xlsx_info(archive, name)), name)
    data = bytearray()
    try:
        while True:
            chunk = reader.read(1024 * 1024)
            if not chunk:
                break
            data.extend(chunk)
    finally:
        reader.close()
    return bytes(data)


def _xlsx_xml(archive, name):
    try:
        return ET.fromstring(_xlsx_read(archive, name))
    except DataError:
        raise
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise DataError("invalid_xlsx", "Malformed XLSX XML in " + name + ": " + str(exc)) from exc


def _xlsx_target(target):
    target = target.replace("\\", "/")
    if target.startswith("/"):
        parts = []
        target = target.lstrip("/")
    else:
        parts = [] if target.startswith("xl/") else ["xl"]
    for part in target.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _xlsx_worksheets(archive):
    workbook = _xlsx_xml(archive, "xl/workbook.xml")
    relationships = {}
    names = set(archive.namelist())
    if "xl/_rels/workbook.xml.rels" in names:
        rels = _xlsx_xml(archive, "xl/_rels/workbook.xml.rels")
        for element in rels.iter():
            if _xlsx_local(element.tag) != "Relationship":
                continue
            identifier = _xlsx_attribute(element, "Id")
            target = _xlsx_attribute(element, "Target")
            mode = (_xlsx_attribute(element, "TargetMode") or "").lower()
            if identifier and target and mode != "external":
                relationships[identifier] = target
    worksheets = []
    for element in workbook.iter():
        if _xlsx_local(element.tag) != "sheet":
            continue
        name = _xlsx_attribute(element, "name")
        if not name:
            continue
        target = relationships.get(_xlsx_attribute(element, "id"))
        if target is None:
            target = "worksheets/sheet" + str(len(worksheets) + 1) + ".xml"
        worksheets.append((name, _xlsx_target(target)))
    return worksheets


def _xlsx_text(element):
    parts = []
    for child in element:
        tag = _xlsx_local(child.tag)
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "r":
            for node in child:
                if _xlsx_local(node.tag) == "t":
                    parts.append(node.text or "")
    return "".join(parts)


def _xlsx_shared_strings(archive):
    name = "xl/sharedStrings.xml"
    if name not in archive.namelist():
        return []
    root = _xlsx_xml(archive, name)
    return [_xlsx_text(item) for item in root if _xlsx_local(item.tag) == "si"]


def _xlsx_column_index(reference):
    index = 0
    letters = 0
    for char in reference or "":
        if "A" <= char <= "Z" or "a" <= char <= "z":
            index = index * 26 + (ord(char.upper()) - 64)
            letters += 1
            if index > MAX_COLUMNS:
                return MAX_COLUMNS
        else:
            break
    return index - 1 if letters else None


def _xlsx_inline_text(cell):
    for child in cell:
        if _xlsx_local(child.tag) == "is":
            return _xlsx_text(child)
    return ""


def _xlsx_number(text):
    text = text.strip()
    if not text:
        return None
    if re.fullmatch(r"[+-]?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    try:
        number = float(text)
    except ValueError:
        return text
    return number if math.isfinite(number) else text


_XLSX_ERROR = object()


def _xlsx_cell_value(cell, shared):
    kind = (_xlsx_attribute(cell, "t") or "n").lower()
    if kind == "inlinestr":
        return _xlsx_inline_text(cell)
    value = None
    for child in cell:
        if _xlsx_local(child.tag) == "v":
            value = child.text or ""
            break
    if kind == "s":
        if value is None or not value.strip():
            return None
        try:
            index = int(value.strip())
        except ValueError:
            return None
        return shared[index] if 0 <= index < len(shared) else None
    if kind == "str":
        return value
    if kind == "b":
        text = (value or "").strip().lower()
        if text in ("true", "1"):
            return True
        if text in ("false", "0"):
            return False
        return None
    if kind == "e":
        return _XLSX_ERROR
    if kind == "d":
        return value
    if value is None:
        return None
    return _xlsx_number(value)


def _xlsx_row_values(row, shared):
    values = []
    next_index = 0
    error_count = 0
    for cell in row:
        if _xlsx_local(cell.tag) != "c":
            continue
        index = _xlsx_column_index(_xlsx_attribute(cell, "r"))
        if index is None:
            index = next_index
        if index >= MAX_COLUMNS:
            raise DataError("resource_limit", "Input exceeds the 256-column limit.")
        next_index = index + 1
        while len(values) <= index:
            values.append(None)
        value = _xlsx_cell_value(cell, shared)
        if value is _XLSX_ERROR:
            error_count += 1
            value = None
        values[index] = value
    return values, error_count


def _xlsx_has_content(values):
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            if value.strip():
                return True
        else:
            return True
    return False


def _xlsx_rows(archive, path, shared):
    reader = _XlsxReader(archive.open(_xlsx_info(archive, path)), path)
    try:
        for event, element in ET.iterparse(reader, events=("end",)):
            if _xlsx_local(element.tag) != "row":
                continue
            values, error_count = _xlsx_row_values(element, shared)
            element.clear()
            yield values, error_count
    except DataError:
        raise
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise DataError("invalid_xlsx", "Malformed XLSX worksheet XML in " + path + ": " + str(exc)) from exc
    finally:
        reader.close()


class DataSource:
    def __init__(self, path, table=None, sheet=None, fmt=None, stdin_bytes=None, delimiter=None):
        if str(path) == "-":
            if fmt is None:
                raise DataError("invalid_arguments", "Specify --format (csv, tsv, jsonl, json, log) when reading from stdin '-'.")
            raw = stdin_bytes if stdin_bytes is not None else sys.stdin.buffer.read(64 * 1024 * 1024 + 1)
            if len(raw) > 64 * 1024 * 1024:
                raise DataError("resource_limit", "Stdin input exceeds the 64 MiB limit.")
            self._stdin_bytes = raw
            self.path = Path("-")
            self.format = fmt
            self.encoding = None if fmt in ("sqlite", "parquet", "xlsx") else _detect_encoding_from_probe(raw[:65537])
        else:
            self._stdin_bytes = None
            self.path = Path(path).expanduser().resolve()
            if not self.path.is_file():
                raise DataError("file_not_found", "Input is not a readable file: " + str(self.path))
            self.format = fmt if fmt is not None else detect_format(self.path)
            self.encoding = None if self.format in ("sqlite", "parquet", "xlsx") else detect_encoding(self.path)
        self.table = table
        self.sheet = sheet
        self.delimiter = parse_delimiter(delimiter)
        self.sheets = None
        self.columns = []
        self.malformed_rows = 0
        self.warnings = []
        self.cells_truncated = 0
        self.error_cells = 0

    def open_binary(self):
        if self._stdin_bytes is not None:
            return io.BytesIO(self._stdin_bytes)
        return binary_open(self.path)

    @contextmanager
    def open_text(self):
        if self._stdin_bytes is not None:
            with io.TextIOWrapper(io.BytesIO(self._stdin_bytes), encoding=self.encoding,
                                  errors="strict", newline="") as text:
                yield text
        else:
            with text_open(self.path, self.encoding) as text:
                yield text

    def metadata(self):
        result = {"path": str(self.path), "format": self.format, "encoding": self.encoding,
                  "table": self.table, "malformed_rows": self.malformed_rows,
                  "warnings": self.warnings, "cells_truncated": self.cells_truncated}
        if self.format == "xlsx":
            result["sheet"] = self.sheet
            result["sheets"] = self.sheets
            result["error_cells"] = self.error_cells
        return result

    def warn(self, message):
        if message not in self.warnings and len(self.warnings) < 10:
            self.warnings.append(message)

    def apply_headers(self, headers, label="CSV"):
        if len(headers) > MAX_COLUMNS:
            raise DataError("resource_limit", "Input exceeds the 256-column limit.")
        for index, value in enumerate(headers):
            text = "" if value is None else str(value)
            original = text.strip() or "column_" + str(index + 1)
            name, suffix = original, 2
            while name in self.columns:
                name = original + "_" + str(suffix)
                suffix += 1
            if name != original or not text.strip():
                self.warn("Empty/duplicate " + label + " headers were assigned unique names.")
            if len(name) > 1024:
                raise DataError("resource_limit", "Column name exceeds 1024 characters.")
            self.columns.append(name)

    def read_csv_headers(self):
        """Parse the CSV/TSV header with the same naming rules as row streaming."""
        if self.format not in ("csv", "tsv"):
            return None
        with self.open_text() as stream:
            def csv_lines():
                for line in bounded_lines(stream):
                    if line is None:
                        raise DataError("resource_limit", "CSV physical line exceeds 4 MiB.")
                    yield line

            reader = csv.reader(csv_lines(), delimiter=self.delimiter or ("\t" if self.format == "tsv" else ","),
                                strict=True)
            try:
                headers = next(reader)
            except StopIteration:
                return []
            except csv.Error as exc:
                raise DataError("input_error", "Cannot read CSV header: " + str(exc)) from exc
        self.columns = []
        self.apply_headers(headers, "CSV")
        return list(self.columns)

    def xlsx_rows(self):
        stream = self.open_binary()
        try:
            try:
                archive = zipfile.ZipFile(stream)
            except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, RuntimeError, NotImplementedError,
                    EOFError, ValueError, zlib.error) as exc:
                raise DataError("invalid_xlsx", "Invalid XLSX ZIP archive: " + str(exc)) from exc
            with archive:
                try:
                    for info in archive.infolist():
                        if info.filename.lower().endswith(".xml") and info.file_size > XLSX_ENTRY_LIMIT:
                            raise DataError("resource_limit", "XLSX archive entry exceeds the 64 MiB limit: " + info.filename)
                    worksheets = _xlsx_worksheets(archive)
                    self.sheets = [name for name, _ in worksheets]
                    if self.sheet is not None and self.sheet not in self.sheets:
                        raise DataError("unknown_sheet", "Worksheet does not exist: " + self.sheet)
                    if not worksheets:
                        raise DataError("empty_input", "Workbook has no worksheets.")
                    if self.sheet is None:
                        self.sheet = self.sheets[0]
                    paths = dict(worksheets)
                    shared = _xlsx_shared_strings(archive)
                    header = None
                    errors = 0
                    for values, row_errors in _xlsx_rows(archive, paths[self.sheet], shared):
                        if row_errors:
                            errors += row_errors
                            self.error_cells = max(self.error_cells, errors)
                            self.warn("Spreadsheet error cells (e.g. #DIV/0!, #N/A) are treated as"
                                      " null; error_cells counts them.")
                        if not (header is not None and row_errors) and not _xlsx_has_content(values):
                            continue
                        if header is None:
                            self.apply_headers(values, "XLSX")
                            header = len(self.columns)
                            continue
                        extra_cells = sum(_xlsx_has_content((value,)) for value in values[header:])
                        if extra_cells:
                            self.cells_truncated += extra_cells
                            self.warn("Non-empty XLSX cells beyond the header width were omitted;"
                                      " cells_truncated counts them.")
                        row = list(values[:header]) + [None] * max(0, header - len(values))
                        yield self.normalize(dict(zip(self.columns, row)))
                except DataError:
                    raise
                except (ET.ParseError, LookupError, ValueError) as exc:
                    raise DataError("invalid_xlsx", "Malformed XLSX XML: " + str(exc)) from exc
                except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, RuntimeError, NotImplementedError,
                        EOFError, zlib.error) as exc:
                    raise DataError("invalid_xlsx", "Cannot read XLSX workbook: " + str(exc)) from exc
        finally:
            stream.close()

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
        if self.format == "xlsx":
            yield from self.xlsx_rows()
            return
        if self.format == "parquet":
            try:
                duckdb = importlib.import_module("duckdb")
            except Exception as exc:
                raise DataError("optional_dependency_missing", "Parquet inputs require optional package 'duckdb'. Install it in an authorized environment.") from exc
            with parquet_path(self.path) as parquet:
                connection = None
                cursor = None
                try:
                    connection = duckdb.connect(":memory:")
                    connection.execute("PRAGMA enable_progress_bar=false")
                    path_sql = str(parquet).replace("'", "''")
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
                except DataError:
                    raise
                except Exception as exc:
                    raise DataError("input_error", "Cannot read Parquet input: " + str(exc)) from exc
                finally:
                    if cursor is not None and hasattr(cursor, "close"):
                        cursor.close()
                    if connection is not None:
                        connection.close()
            return
        if self.format == "sqlite":
            with readonly_database(self.path) as connection:
                self.table = choose_table(connection, self.table)
                cursor = connection.execute("SELECT * FROM " + quote_identifier(self.table))
                try:
                    self.columns = [item[0] for item in cursor.description]
                    if len(self.columns) > MAX_COLUMNS:
                        raise DataError("resource_limit", "Input exceeds the 256-column limit.")
                    for values in cursor:
                        yield self.normalize(dict(zip(self.columns, values)))
                finally:
                    # Finalize the statement before the connection (and the .gz
                    # snapshot directory) is released; Windows keeps the file
                    # locked while a cursor is still open.
                    cursor.close()
            return
        with self.open_text() as stream:
            if self.format in ("csv", "tsv"):
                def csv_lines():
                    for line in bounded_lines(stream):
                        if line is None:
                            raise DataError("resource_limit", "CSV physical line exceeds 4 MiB.")
                        yield line

                reader = csv.reader(csv_lines(), delimiter=self.delimiter or ("\t" if self.format == "tsv" else ","), strict=True)
                try:
                    headers = next(reader)
                except StopIteration:
                    return
                self.apply_headers(headers, "CSV")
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
