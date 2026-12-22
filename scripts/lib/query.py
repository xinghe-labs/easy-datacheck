"""SQLite loading, parameterized convenience queries, and SQL authorization."""
from __future__ import annotations

import fnmatch
import os
import re
import json
import sqlite3
import importlib
import threading
from contextlib import ExitStack, closing

from .common import DEFAULT_CELL, DataError, quote_identifier, sanitize, typed
from .source import DataSource, choose_table, deadline, parquet_path, readonly_database, sqlite_snapshot_path, table_names

LOAD_BYTES = 64 * 1024 * 1024
DUCKDB_TIMEOUT = 5.0


class _Schema(dict):
    """Column type map; numeric_text names TEXT columns that hold int64-overflow integers."""

    numeric_text = frozenset()


def storage(value):
    kind, converted = typed(value)
    if kind == "int" and not -(2 ** 63) <= converted < 2 ** 63:
        return "NUMERIC_TEXT", str(converted)
    if kind in ("int", "bool"):
        return "INTEGER", int(converted)
    if kind == "float":
        return "REAL", converted
    if kind == "null":
        return None, None
    return "TEXT", str(converted)


def _collect_rows(source, max_rows, budget):
    """Read one source into a typed buffer under shared row and byte caps."""
    rows, types, size = [], {}, 0
    with closing(source.rows()) as iterator:
        for row in iterator:
            if len(rows) >= max_rows:
                raise DataError("resource_limit", "Input exceeds --max-load-rows; query a SQLite database or a smaller file.")
            converted = {}
            for name, value in row.items():
                kind, item = storage(value)
                size += len(name.encode("utf-8")) + (len(item.encode("utf-8")) if isinstance(item, str) else 16) + 64
                if size > budget:
                    raise DataError("resource_limit", "In-memory query input exceeds the 64 MiB estimated load budget; use SQLite.")
                converted[name] = item
                if name not in types:
                    types[name] = set()
                if kind:
                    types[name].add(kind)
            size += 128
            if size > budget:
                raise DataError("resource_limit", "In-memory query input exceeds the 64 MiB estimated load budget; use SQLite.")
            rows.append(converted)
    return rows, types, size


def _table_schema(source, types):
    if not source.columns:
        raise DataError("empty_input", "Cannot query input with no columns.")
    # SQLite resolves identifiers without ASCII case; reject ambiguous JSON/CSV keys.
    identifiers = [name.lower() for name in source.columns]
    if len(identifiers) != len(set(identifiers)):
        raise DataError("ambiguous_columns", "SQLite column names must be unique ignoring case.")
    schema = _Schema()
    numeric_text = set()
    for name in source.columns:
        kinds = types.get(name, set())
        if "NUMERIC_TEXT" in kinds:
            # Out-of-range integers stay exact as TEXT; numeric_text lets
            # convenience filters/ordering compare them numerically instead of
            # lexicographically.
            schema[name] = "TEXT"
            if "TEXT" not in kinds:
                numeric_text.add(name)
        elif "TEXT" in kinds or not kinds:
            schema[name] = "TEXT"
        elif "REAL" in kinds:
            schema[name] = "REAL"
        else:
            schema[name] = "INTEGER"
    schema.numeric_text = frozenset(numeric_text)
    return schema


def load_memory(source, max_rows):
    # A bounded buffer allows type inference across sparse records without a second read.
    rows, types, _ = _collect_rows(source, max_rows, LOAD_BYTES)
    schema = _table_schema(source, types)
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA temp_store = MEMORY")
        connection.execute("CREATE TABLE data (" + ",".join(quote_identifier(name) + " " + schema[name] for name in source.columns) + ")")
        placeholders = ",".join("?" for _ in source.columns)
        connection.executemany("INSERT INTO data VALUES (" + placeholders + ")",
                               (tuple(row.get(name) for name in source.columns) for row in rows))
        connection.commit()
        connection.execute("PRAGMA query_only = ON")
        return connection, schema, len(rows)
    except Exception:
        connection.close()
        raise


def load_memory_tables(sources, names, max_rows):
    """Load multiple sources into one read-only in-memory connection."""
    connection = sqlite3.connect(":memory:")
    schemas, counts, total, used = {}, {}, 0, 0
    try:
        connection.execute("PRAGMA temp_store = MEMORY")
        for name, source in zip(names, sources):
            rows, types, size = _collect_rows(source, max_rows - total, LOAD_BYTES - used)
            used += size
            total += len(rows)
            schema = _table_schema(source, types)
            table = quote_identifier(name)
            connection.execute("CREATE TABLE " + table + " (" + ",".join(
                quote_identifier(column) + " " + schema[column] for column in source.columns) + ")")
            placeholders = ",".join("?" for _ in source.columns)
            connection.executemany("INSERT INTO " + table + " VALUES (" + placeholders + ")",
                                   (tuple(row.get(column) for column in source.columns) for row in rows))
            schemas[name] = schema
            counts[name] = len(rows)
        connection.commit()
        connection.execute("PRAGMA query_only = ON")
        return connection, schemas, counts
    except Exception:
        connection.close()
        raise


def _matching_columns(pattern, columns):
    if pattern in columns:
        return [pattern]
    return [name for name in columns if fnmatch.fnmatchcase(name, pattern)]


def _select_columns(items, columns):
    """Expand --select names/globs and subtract !exclusions, keeping column order."""
    positive = [item for item in items if not item.startswith("!")]
    negative = [item[1:].strip() for item in items if item.startswith("!")]
    for pattern in negative:
        if not _matching_columns(pattern, columns):
            raise DataError("unknown_column", "Column pattern does not match any column: !" + pattern)
    if positive:
        chosen = []
        for pattern in positive:
            matched = _matching_columns(pattern, columns)
            if not matched:
                raise DataError("unknown_column", "Column or pattern does not exist: " + pattern)
            chosen.extend(name for name in matched if name not in chosen)
    else:
        chosen = list(columns)
    for pattern in negative:
        chosen = [name for name in chosen if not fnmatch.fnmatchcase(name, pattern)]
    if not chosen:
        raise DataError("invalid_query", "--select excluded every column.")
    return chosen


def convenience_sql(args, table, columns, numeric_text=()):
    numeric_text = frozenset(numeric_text or ())

    def identifier(name):
        if name not in columns:
            raise DataError("unknown_column", "Column does not exist: " + name)
        return quote_identifier(name)

    def comparable(name):
        quoted = identifier(name)
        return "CAST(" + quoted + " AS REAL)" if name in numeric_text else quoted

    selected = _select_columns([part.strip() for part in args.select.split(",")], columns) if args.select else []
    groups = [part.strip() for part in args.group_by.split(",")] if args.group_by else []
    if groups and selected and any(name not in groups for name in selected):
        raise DataError("invalid_query", "With --group-by, --select may only contain grouped columns.")
    if args.agg and selected and not groups:
        raise DataError("invalid_query", "Combine --select and --agg only with --group-by.")
    expressions = [identifier(name) for name in (selected or groups)]
    aliases = set()
    if args.agg:
        for aggregate in args.agg.split(","):
            aggregate = aggregate.strip()
            if aggregate.lower() == "count":
                expressions.append('COUNT(*) AS "count"')
                aliases.add("count")
                continue
            function, sep, name = aggregate.partition(":")
            function = function.lower()
            if not sep or function not in ("sum", "avg", "min", "max", "count", "count_distinct"):
                raise DataError("invalid_aggregate", "Use count,sum:col,avg:col,min:col,max:col,count:col or count_distinct:col.")
            alias = function + "_" + name
            if function == "count_distinct":
                expressions.append("COUNT(DISTINCT " + identifier(name) + ") AS " + quote_identifier(alias))
            else:
                target = comparable(name) if function in ("sum", "avg", "min", "max") else identifier(name)
                expressions.append(function.upper() + "(" + target + ") AS " + quote_identifier(alias))
            aliases.add(alias)
    sql = "SELECT " + (",".join(expressions) if expressions else "*") + " FROM " + quote_identifier(table)
    parameters, conditions = [], []
    for condition in args.where or []:
        match = re.fullmatch(r"(.+?)(>=|<=|!=|!~|=|>|<|~)(.*)", condition)
        if not match:
            raise DataError("invalid_filter", "Use --where column=value (also !=, >, >=, <, <=, ~, !~); repeat to AND filters.")
        name, operator, value = match.groups()
        name = name.strip()
        column = identifier(name)
        if operator in ("~", "!~"):
            escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append("LOWER(CAST(" + column + " AS TEXT)) " +
                              ("NOT LIKE" if operator == "!~" else "LIKE") + " ? ESCAPE '\\'")
            parameters.append("%" + escaped.lower() + "%")
            continue
        _, converted = storage(value)
        if name in numeric_text:
            # TEXT storage would compare lexicographically; compare as REAL
            # (exact only up to 2**53, ordered for every magnitude).
            column = "CAST(" + column + " AS REAL)"
            if isinstance(converted, str):
                try:
                    converted = float(converted)
                except ValueError:
                    pass
        if converted is None:
            if operator not in ("=", "!="):
                raise DataError("invalid_filter", "NULL supports only = and != comparisons.")
            conditions.append(column + (" IS NULL" if operator == "=" else " IS NOT NULL"))
        else:
            conditions.append(column + " " + operator + " ?")
            parameters.append(converted)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    if groups:
        sql += " GROUP BY " + ",".join(identifier(name) for name in groups)
    if args.order_by:
        ordering = []
        for item in args.order_by.split(","):
            name, sep, direction = item.strip().rpartition(":")
            if not sep:
                name, direction = item.strip(), "asc"
            direction = direction.lower()
            if direction not in ("asc", "desc"):
                raise DataError("invalid_order", "Use --order-by column:asc or column:desc.")
            target = quote_identifier(name) if name in aliases else comparable(name)
            ordering.append(target + " " + direction.upper())
        sql += " ORDER BY " + ",".join(ordering)
    return sql, parameters


def _unique_column_names(description):
    names = []
    for column in description or []:
        base, suffix = column[0], 2
        name = base
        while name in names:
            name = base + "_" + str(suffix)
            suffix += 1
        names.append(name)
    return names


def execute_readonly(connection, sql, parameters, limit, cell_chars=DEFAULT_CELL):
    prefix = re.sub(r"\A(?:\s|--[^\n]*(?:\n|$)|/\*[\s\S]*?\*/)*", "", sql)
    if not re.match(r"(?i)(?:SELECT\b|WITH\b|EXPLAIN\s+QUERY\s+PLAN\s+(?:SELECT|WITH)\b)", prefix):
        raise DataError("unsafe_sql", "Only SELECT, WITH ... SELECT, and EXPLAIN QUERY PLAN are allowed.")
    denied = []
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
    if hasattr(sqlite3, "SQLITE_RECURSIVE"):
        allowed.add(sqlite3.SQLITE_RECURSIVE)

    def authorize(action, arg1, arg2, database, trigger):
        forbidden_function = action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in {
            "load_extension", "writefile", "readfile", "edit", "fts3_tokenizer", "eval", "sqlite_writefile"}
        forbidden_table = action == sqlite3.SQLITE_READ and (arg1 or "").lower().startswith("pragma_")
        if action not in allowed or forbidden_function or forbidden_table:
            denied.append(action)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    if hasattr(connection, "setlimit"):
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 * 1024 * 1024)
        connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
        connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
        connection.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 100)
    if len(sql) > 65536:
        raise DataError("resource_limit", "SQL exceeds 65536 characters.")
    connection.set_authorizer(authorize)
    # Keep it installed until close(): Python 3.9 does not support clearing it
    # with set_authorizer(None), and these handles only execute read queries.
    deadline(connection)
    try:
        cursor = connection.execute(sql, parameters)
        try:
            names = _unique_column_names(cursor.description)
            rows, size, truncated, clipped_cells, memory_limited = [], 0, False, False, False
            for values in cursor:
                if len(rows) >= limit:
                    truncated = True
                    break
                row = dict(zip(names, values))
                altered = []
                preview = sanitize(row, cell_chars, changed=altered)
                clipped_cells |= bool(altered)
                size += len(json.dumps(preview, ensure_ascii=False).encode("utf-8")) + len(preview) * 96 + 128
                if size > 16 * 1024 * 1024:
                    truncated = memory_limited = True
                    break
                rows.append(preview)
            return {"column_names": names, "rows": rows, "truncated": truncated, "limit": limit,
                    "memory_limited": memory_limited, "output_truncated": clipped_cells or memory_limited}
        finally:
            cursor.close()
    except (sqlite3.Error, sqlite3.Warning) as exc:
        code = "unsafe_sql" if denied else "query_timeout" if "interrupted" in str(exc).lower() else "sql_error"
        raise DataError(code, str(exc)) from exc


def _load_duckdb_module():
    try:
        return importlib.import_module("duckdb")
    except Exception as exc:
        raise DataError("optional_dependency_missing", "DuckDB engine requires optional package 'duckdb'. Install it in an authorized environment or use --engine sqlite for supported tabular files.") from exc


_DUCKDB_FROM_TERMINATORS = frozenset({
    "where", "group", "having", "order", "limit", "offset", "qualify", "window",
    "union", "except", "intersect", "fetch", "sample", "tablesample",
})
_DUCKDB_QUERY_STARTERS = frozenset({"select", "with", "values", "table", "from", "summarize", "describe", "pivot", "unpivot"})
_DUCKDB_TABLE_INTRODUCERS = frozenset({"from", "table", "summarize", "describe", "pivot", "unpivot"})
_DUCKDB_FORBIDDEN_KEYWORDS = re.compile(
    r"^(?:insert|update|delete|drop|alter|create|copy|attach|detach|pragma|install|vacuum|checkpoint)$")
_DUCKDB_FORBIDDEN_FUNCTIONS = re.compile(
    r"^(?:read_[a-z0-9_]+|parquet_[a-z0-9_]+|sqlite_[a-z0-9_]+|duckdb_[a-z0-9_]+|pragma_[a-z0-9_]+|"
    r"(?:postgres|mysql|iceberg|delta|excel|http|httpfs|s3|azure|gcs)_[a-z0-9_]+|"
    r"json_execute_serialized_sql|json_serialize_sql|glob|getenv|http|url|sniff_csv|query|query_table)$")
_FILE_REF_RE = re.compile(r"(?i)\.[a-z0-9]{1,10}$")


class _SqlToken:
    __slots__ = ("kind", "text")

    def __init__(self, kind, text):
        self.kind = kind
        self.text = text


def _skip_sql_string(sql, start, escape=False):
    index, length = start + 1, len(sql)
    while index < length:
        char = sql[index]
        if escape and char == "\\":
            index += 2
            continue
        if char == "'":
            if index + 1 < length and sql[index + 1] == "'":
                index += 2
                continue
            return index + 1
        index += 1
    return length


def _sql_tokens(sql):
    """Tokenize DuckDB SQL: nested comments, quoted identifiers and every string literal form."""
    tokens, index, length = [], 0, len(sql)
    while index < length:
        char = sql[index]
        if char.isspace():
            index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = length if newline < 0 else newline + 1
            continue
        if sql.startswith("/*", index):
            depth, index = 1, index + 2
            while index < length and depth:
                if sql.startswith("/*", index):
                    depth, index = depth + 1, index + 2
                elif sql.startswith("*/", index):
                    depth, index = depth - 1, index + 2
                else:
                    index += 1
            continue
        if char in ('"', '`'):
            quote = char
            index += 1
            pieces = []
            while index < length:
                if sql[index] == quote:
                    if index + 1 < length and sql[index + 1] == quote:
                        pieces.append(quote)
                        index += 2
                        continue
                    index += 1
                    break
                pieces.append(sql[index])
                index += 1
            tokens.append(_SqlToken("quoted", "".join(pieces)))
            continue
        if char == "'":
            index = _skip_sql_string(sql, index)
            tokens.append(_SqlToken("string", ""))
            continue
        if char == "$":
            tag = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[index:])
            if tag:
                end = sql.find(tag.group(0), index + len(tag.group(0)))
                if end >= 0:
                    tokens.append(_SqlToken("string", ""))
                    index = end + len(tag.group(0))
                    continue
            tokens.append(_SqlToken("punct", char))
            index += 1
            continue
        if char.isalpha() or char == "_":
            end = index + 1
            while end < length and (sql[end].isalnum() or sql[end] in "_$"):
                end += 1
            word = sql[index:end]
            if end < length and sql[end] == "'" and word.lower() in ("e", "b", "x", "u", "r"):
                index = _skip_sql_string(sql, end, escape=word.lower() == "e")
                tokens.append(_SqlToken("string", ""))
                continue
            tokens.append(_SqlToken("word", word))
            index = end
            continue
        tokens.append(_SqlToken("punct", char))
        index += 1
    return tokens


def _looks_like_file_ref(name):
    text = name.strip()
    if not text:
        return False
    if "/" in text or "\\" in text or text.startswith("~") or re.match(r"(?i)^[a-z]:", text):
        return True
    return bool(_FILE_REF_RE.search(text))


def _validate_explain(tokens):
    index, saw_analyze = 1, False
    while index < len(tokens):
        token = tokens[index]
        if token.kind == "word" and token.text.lower() == "analyze":
            saw_analyze = True
            index += 1
            continue
        if token.kind == "punct" and token.text == "(":
            depth, index = 1, index + 1
            while index < len(tokens) and depth:
                current = tokens[index]
                if current.kind == "punct" and current.text == "(":
                    depth += 1
                elif current.kind == "punct" and current.text == ")":
                    depth -= 1
                elif current.kind == "word" and current.text.lower() == "analyze":
                    saw_analyze = True
                index += 1
            continue
        if token.kind == "word" and token.text.lower() == "verbose":
            index += 1
            continue
        break
    if saw_analyze:
        raise DataError("unsafe_sql", "EXPLAIN ANALYZE is not allowed because it executes the statement.")
    if (index >= len(tokens) or tokens[index].kind != "word"
            or tokens[index].text.lower() not in ("select", "with", "values", "from", "table")):
        raise DataError("unsafe_sql", "EXPLAIN is only allowed for SELECT or WITH queries.")


def _check_replacement_scans(tokens):
    depth, paren_query, from_clauses = 0, [], []
    for index, token in enumerate(tokens):
        if token.kind == "punct" and token.text == "(":
            if from_clauses and from_clauses[-1]["depth"] == depth and from_clauses[-1]["expect"]:
                from_clauses[-1]["expect"] = False
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            paren_query.append(bool(following and following.kind == "word"
                                    and following.text.lower() in _DUCKDB_QUERY_STARTERS))
            depth += 1
            continue
        if token.kind == "punct" and token.text == ")":
            if paren_query:
                paren_query.pop()
            depth = max(0, depth - 1)
            while from_clauses and from_clauses[-1]["depth"] > depth:
                from_clauses.pop()
            continue
        in_query = depth == 0 or bool(paren_query and paren_query[-1])
        current = from_clauses[-1] if from_clauses else None
        if current is not None and current["depth"] == depth and current["expect"]:
            if token.kind == "string":
                raise DataError("unsafe_sql", "String literals cannot be used as table names; query the data view.")
            if token.kind == "quoted" and _looks_like_file_ref(token.text):
                raise DataError("unsafe_sql", "Quoted file names cannot be used as table names; query the data view.")
            if token.kind != "word" or token.text.lower() not in _DUCKDB_FROM_TERMINATORS:
                current["expect"] = False
        if token.kind == "punct" and token.text == ",":
            if current is not None and current["depth"] == depth:
                current["expect"] = True
            continue
        if token.kind != "word":
            continue
        word = token.text.lower()
        if word in _DUCKDB_TABLE_INTRODUCERS and in_query:
            from_clauses.append({"depth": depth, "expect": True})
            continue
        if word == "join" and from_clauses and depth >= from_clauses[-1]["depth"]:
            if depth == from_clauses[-1]["depth"]:
                from_clauses[-1]["expect"] = True
            else:
                from_clauses.append({"depth": depth, "expect": True})
            continue
        if word in _DUCKDB_FROM_TERMINATORS and current is not None and current["depth"] == depth:
            from_clauses.pop()


def _validate_duckdb_sql(sql):
    if len(sql) > 65536:
        raise DataError("resource_limit", "SQL exceeds 65536 characters.")
    tokens = _sql_tokens(sql)
    first = tokens[0] if tokens else None
    first_word = first.text.lower() if first is not None and first.kind == "word" else ""
    if first_word not in ("select", "with", "explain"):
        raise DataError("unsafe_sql", "Only SELECT, WITH ... SELECT, and EXPLAIN are allowed.")
    for index, token in enumerate(tokens):
        if token.kind == "punct" and token.text == ";" and index != len(tokens) - 1:
            raise DataError("unsafe_sql", "Multiple SQL statements are not allowed.")
    if first_word == "explain":
        _validate_explain(tokens)
    for index, token in enumerate(tokens):
        if token.kind not in ("word", "quoted"):
            continue
        word = token.text.lower()
        if token.kind == "word" and _DUCKDB_FORBIDDEN_KEYWORDS.match(word):
            raise DataError("unsafe_sql", "Only read-only query statements are allowed.")
        if index + 1 < len(tokens) and tokens[index + 1].kind == "punct" and tokens[index + 1].text == "(":
            if _DUCKDB_FORBIDDEN_FUNCTIONS.match(word):
                raise DataError("unsafe_sql", "Direct file/extension access functions are not allowed; query the data view.")
    _check_replacement_scans(tokens)


def _allowed_input_paths(entries):
    paths = []
    for path, sqlite in entries:
        paths.append(str(path))
        if sqlite:
            paths.extend(str(path) + suffix for suffix in ("-wal", "-shm", "-journal"))
    return paths


def _lock_duckdb_filesystem(connection, paths):
    """Allow DuckDB to open only the input files, then disable external access.

    Older DuckDB builds without these settings keep the static SQL validation only.
    """
    entries = []
    for path in paths:
        for candidate in (os.path.abspath(str(path)), os.path.realpath(str(path))):
            if candidate not in entries:
                entries.append(candidate)
    listed = ", ".join("'" + entry.replace("'", "''") + "'" for entry in entries)
    try:
        connection.execute("SET allowed_paths=[" + listed + "]")
        connection.execute("SET enable_external_access=false")
    except Exception:
        pass


def _harden_duckdb(connection):
    """Keep DuckDB offline: never auto-install or auto-load extensions."""
    for statement in ("SET autoinstall_known_extensions=false", "SET autoload_known_extensions=false"):
        try:
            connection.execute(statement)
        except Exception:
            pass


def _duckdb_iter_rows(cursor, batch_size):
    if hasattr(cursor, "fetchmany"):
        while True:
            batch = cursor.fetchmany(batch_size)
            if not batch:
                return
            for row in batch:
                yield row
    else:
        for row in cursor.fetchall():
            yield row


def _duckdb_read_options(source):
    if source.format == "csv":
        delimiter = source.delimiter
    elif source.format == "tsv":
        delimiter = source.delimiter or "\t"
    else:
        return "header=true"
    if delimiter is None:
        return "header=true"
    escaped = "\\t" if delimiter == "\t" else delimiter.replace("'", "''")
    return "header=true, delim='" + escaped + "'"


def _duckdb_csv_view(view, source, path_sql):
    """Create a CSV/TSV view with header names matching the SQLite loader (a, a_2, a_3)."""
    options = _duckdb_read_options(source)
    names = source.read_csv_headers()
    if names:
        listed = ", ".join("'" + name.replace("'", "''") + "'" for name in names)
        options += ", names=[" + listed + "]"
    return "CREATE VIEW " + view + " AS SELECT * FROM read_csv_auto('" + path_sql + "', " + options + ")"


def _duckdb_execute(connection, sql, parameters, args):
    timed_out = []

    def interrupt():
        timed_out.append(True)
        if hasattr(connection, "interrupt"):
            try:
                connection.interrupt()
            except Exception:
                pass

    timer = threading.Timer(DUCKDB_TIMEOUT, interrupt)
    timer.daemon = True
    timer.start()
    try:
        cursor = connection.execute(sql, parameters)
        try:
            names = _unique_column_names(cursor.description)
            rows, size, truncated, clipped_cells, memory_limited = [], 0, False, False, False
            for values in _duckdb_iter_rows(cursor, min(args.limit + 1, 256)):
                if len(rows) >= args.limit:
                    truncated = True
                    break
                row = dict(zip(names, values))
                altered = []
                preview = sanitize(row, args.cell_chars, changed=altered)
                clipped_cells |= bool(altered)
                size += len(json.dumps(preview, ensure_ascii=False, default=str).encode("utf-8")) + len(preview) * 96 + 128
                if size > 16 * 1024 * 1024:
                    truncated = memory_limited = True
                    break
                rows.append(preview)
            if timed_out:
                raise DataError("query_timeout", "DuckDB query exceeded the %g-second limit." % DUCKDB_TIMEOUT)
            return {"column_names": names, "rows": rows, "truncated": truncated, "limit": args.limit,
                    "memory_limited": memory_limited, "output_truncated": clipped_cells or memory_limited,
                    "engine_used": "duckdb"}
        finally:
            if hasattr(cursor, "close"):
                cursor.close()
    except DataError:
        raise
    except Exception as exc:
        if timed_out:
            raise DataError("query_timeout", "DuckDB query exceeded the %g-second limit." % DUCKDB_TIMEOUT) from exc
        raise DataError("sql_error", str(exc)) from exc
    finally:
        timer.cancel()


def _query_duckdb(source, args):
    if source.format in ("csv", "tsv", "jsonl", "json") and source.encoding not in (None, "utf-8", "utf-8-sig"):
        raise DataError("encoding_error", "DuckDB " + source.format.upper() + " reader requires UTF-8; use --engine sqlite for " + str(source.encoding) + " files.")
    duckdb = _load_duckdb_module()
    with ExitStack() as stack:
        # The extracted .sqlite.gz/.parquet.gz snapshot must outlive view creation,
        # execution and row iteration; DuckDB closes before the snapshot directory is removed.
        sqlite_path = stack.enter_context(sqlite_snapshot_path(source.path)) if source.format == "sqlite" else None
        parquet_file = stack.enter_context(parquet_path(source.path)) if source.format == "parquet" else None
        connection = stack.enter_context(closing(duckdb.connect(":memory:")))
        path_sql = str(source.path).replace("'", "''")
        if source.format == "sqlite":
            with readonly_database(sqlite_path) as sqlite_conn:
                if args.sql and not args.table and len(table_names(sqlite_conn)) != 1:
                    source.table = None
                else:
                    source.table = choose_table(sqlite_conn, args.table)
        try:
            if hasattr(connection, "execute"):
                connection.execute("PRAGMA enable_progress_bar=false")
            _harden_duckdb(connection)
            if source.format == "parquet":
                parquet_sql = str(parquet_file).replace("'", "''")
                connection.execute("CREATE VIEW data AS SELECT * FROM read_parquet('" + parquet_sql + "')")
                source.table = "data"
            elif source.format in ("csv", "tsv"):
                connection.execute(_duckdb_csv_view("data", source, path_sql))
            elif source.format == "jsonl":
                connection.execute("CREATE VIEW data AS SELECT * FROM read_json_auto('" + path_sql + "', format='newline_delimited')")
            elif source.format == "json":
                connection.execute("CREATE VIEW data AS SELECT * FROM read_json_auto('" + path_sql + "', format='auto')")
            elif source.format == "sqlite":
                try:
                    connection.execute("LOAD sqlite;")
                except Exception as exc:
                    raise DataError("optional_dependency_missing", "DuckDB sqlite extension is not installed locally; use --engine sqlite for offline SQLite queries.") from exc
                attach_sql = str(sqlite_path).replace("'", "''")
                connection.execute("ATTACH '" + attach_sql + "' AS srcdb (TYPE sqlite, READ_ONLY)")
                if source.table is not None:
                    connection.execute("CREATE VIEW data AS SELECT * FROM srcdb." + quote_identifier(source.table))
            else:
                raise DataError("unsupported_operation", "DuckDB engine supports CSV/TSV/JSONL/JSON/SQLite/Parquet inputs.")
            if source.format != "sqlite":
                source.table = "data"
            if source.format == "sqlite" and source.table is None:
                description = []
            else:
                description = connection.execute("SELECT * FROM data LIMIT 0").description or []
        except DataError:
            raise
        except Exception as exc:
            raise DataError("sql_error", str(exc)) from exc
        source.columns = _unique_column_names(description)
        input_path = parquet_file if source.format == "parquet" else sqlite_path if source.format == "sqlite" else source.path
        _lock_duckdb_filesystem(connection, _allowed_input_paths([(input_path, source.format == "sqlite")]))
        sql, parameters = (args.sql, []) if args.sql else convenience_sql(args, "data", source.columns)
        _validate_duckdb_sql(sql)
        return _duckdb_execute(connection, sql, parameters, args)


def _query_duckdb_multi(sources, names, args):
    for source in sources:
        if source.format in ("csv", "tsv", "jsonl", "json") and source.encoding not in (None, "utf-8", "utf-8-sig"):
            raise DataError("encoding_error", "DuckDB " + source.format.upper() + " reader requires UTF-8; use --engine sqlite for " + str(source.encoding) + " files.")
    duckdb = _load_duckdb_module()
    with ExitStack() as stack:
        # Extract every snapshot before opening the connection: ExitStack unwinds
        # in reverse, so DuckDB closes before any snapshot directory is removed.
        sqlite_snapshots, parquet_snapshots = {}, {}
        for index, source in enumerate(sources, 1):
            if source.format == "sqlite":
                sqlite_snapshots[index] = stack.enter_context(sqlite_snapshot_path(source.path))
            elif source.format == "parquet":
                parquet_snapshots[index] = stack.enter_context(parquet_path(source.path))
        connection = stack.enter_context(closing(duckdb.connect(":memory:")))
        try:
            if hasattr(connection, "execute"):
                connection.execute("PRAGMA enable_progress_bar=false")
            _harden_duckdb(connection)
            for index, (name, source) in enumerate(zip(names, sources), 1):
                view = name
                path_sql = str(source.path).replace("'", "''")
                if source.format == "parquet":
                    parquet_sql = str(parquet_snapshots[index]).replace("'", "''")
                    connection.execute("CREATE VIEW " + view + " AS SELECT * FROM read_parquet('" + parquet_sql + "')")
                    source.table = name
                elif source.format in ("csv", "tsv"):
                    connection.execute(_duckdb_csv_view(view, source, path_sql))
                elif source.format == "jsonl":
                    connection.execute("CREATE VIEW " + view + " AS SELECT * FROM read_json_auto('" + path_sql + "', format='newline_delimited')")
                elif source.format == "json":
                    connection.execute("CREATE VIEW " + view + " AS SELECT * FROM read_json_auto('" + path_sql + "', format='auto')")
                elif source.format == "sqlite":
                    snapshot = sqlite_snapshots[index]
                    with readonly_database(snapshot) as sqlite_conn:
                        if index == 1 and args.sql and not args.table and len(table_names(sqlite_conn)) != 1:
                            source.table = None
                        else:
                            try:
                                source.table = choose_table(sqlite_conn, args.table if index == 1 else None)
                            except DataError as exc:
                                if index > 1 and exc.code == "table_required":
                                    detail = ("has multiple tables/views" if len(table_names(sqlite_conn)) > 1
                                              else "has no tables/views")
                                    raise DataError("table_required", "Secondary SQLite input " + name + " " + detail
                                                    + "; --table applies only to the primary input. "
                                                    "Export the needed table to CSV/JSONL first.") from exc
                                raise
                    try:
                        connection.execute("LOAD sqlite;")
                    except Exception as exc:
                        raise DataError("optional_dependency_missing", "DuckDB sqlite extension is not installed locally; use --engine sqlite for offline SQLite queries.") from exc
                    alias = "srcdb" if index == 1 else "srcdb_" + str(index)
                    attach_sql = str(snapshot).replace("'", "''")
                    connection.execute("ATTACH '" + attach_sql + "' AS " + alias + " (TYPE sqlite, READ_ONLY)")
                    if source.table is not None:
                        connection.execute("CREATE VIEW " + view + " AS SELECT * FROM " + alias + "." + quote_identifier(source.table))
                else:
                    raise DataError("unsupported_operation", "DuckDB engine supports CSV/TSV/JSONL/JSON/SQLite/Parquet inputs; use --engine sqlite for ." + source.format + " inputs.")
                if source.format == "sqlite" and source.table is None:
                    description = []
                else:
                    description = connection.execute("SELECT * FROM " + view + " LIMIT 0").description or []
                source.columns = _unique_column_names(description)
        except DataError:
            raise
        except Exception as exc:
            raise DataError("sql_error", str(exc)) from exc
        entries = []
        for index, source in enumerate(sources, 1):
            if source.format == "sqlite":
                entries.append((sqlite_snapshots[index], True))
            elif source.format == "parquet":
                entries.append((parquet_snapshots[index], False))
            else:
                entries.append((source.path, False))
        _lock_duckdb_filesystem(connection, _allowed_input_paths(entries))
        _validate_duckdb_sql(args.sql)
        return _duckdb_execute(connection, args.sql, [], args)


def _query_multiple(source, args, also_paths):
    if not args.sql:
        raise DataError("conflicting_options", "Use --sql when querying multiple datasets with --also.")
    sources = [source] + [DataSource(path, delimiter=getattr(args, "delimiter", None)) for path in also_paths]
    names = ["data"] + ["data_" + str(index) for index in range(2, len(sources) + 1)]
    for index, item in enumerate(sources[1:], 2):
        if item.format == "sqlite":
            with readonly_database(item.path) as connection:
                if len(table_names(connection)) != 1:
                    raise DataError("table_required", "Secondary SQLite input " + names[index - 1]
                                    + " must contain exactly one table/view; --table applies only to the primary input. "
                                    "Export the needed table to CSV/JSONL first.")
    engine = getattr(args, "engine", "auto")
    if engine == "auto":
        engine = "duckdb" if any(item.format == "parquet" for item in sources) else "sqlite"
    if engine == "duckdb":
        result = _query_duckdb_multi(sources, names, args)
        tables_loaded = {name: str(item.path) for name, item in zip(names, sources)}
    else:
        if any(item.format == "parquet" for item in sources):
            raise DataError("optional_dependency_missing", "Parquet queries require --engine duckdb with duckdb installed.")
        connection, _, counts = load_memory_tables(sources, names, args.max_load_rows)
        with closing(connection):
            result = execute_readonly(connection, args.sql, [], args.limit, args.cell_chars)
            result["loaded_rows"] = sum(counts.values())
        tables_loaded = counts
        result["engine_used"] = "sqlite"
    result["tables_loaded"] = tables_loaded
    return {**source.metadata(), **result}


def query(source, args):
    if args.sql and any((args.where, args.select, args.group_by, args.agg, args.order_by)):
        raise DataError("conflicting_options", "Use either --sql or convenience query flags.")
    also = list(getattr(args, "also", None) or [])
    if also:
        return _query_multiple(source, args, also)
    engine = getattr(args, "engine", "auto")
    if source.format == "parquet" and engine == "auto":
        engine = "duckdb"
    if engine == "duckdb" or (engine == "auto" and source.format == "parquet"):
        result = _query_duckdb(source, args)
        return {**source.metadata(), **result}
    if source.format == "parquet":
        raise DataError("optional_dependency_missing", "Parquet queries require --engine duckdb with duckdb installed.")
    if source.format == "sqlite":
        with readonly_database(source.path) as connection:
            table = choose_table(connection, args.table) if not args.sql or args.table else None
            if args.sql:
                sql, parameters = args.sql, []
            else:
                columns = [item[1] for item in connection.execute("PRAGMA table_info(" + quote_identifier(table) + ")")]
                sql, parameters = convenience_sql(args, table, columns)
            result = execute_readonly(connection, sql, parameters, args.limit, args.cell_chars)
            source.table = table
    else:
        if args.table and args.table != "data":
            raise DataError("unknown_table", "File inputs are loaded into the table named data.")
        connection, schema, count = load_memory(source, args.max_load_rows)
        with closing(connection):
            sql, parameters = (args.sql, []) if args.sql else convenience_sql(
                args, "data", source.columns, getattr(schema, "numeric_text", ()))
            result = execute_readonly(connection, sql, parameters, args.limit, args.cell_chars)
            result.update({"storage_types": schema, "loaded_rows": count})
    if engine == "sqlite":
        result["engine_used"] = "sqlite"
    return {**source.metadata(), **result}
