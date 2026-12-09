"""SQLite loading, parameterized convenience queries, and SQL authorization."""
from __future__ import annotations

import re
import json
import sqlite3
import importlib
import threading
from contextlib import ExitStack, closing

from .common import DEFAULT_CELL, DataError, quote_identifier, sanitize, typed
from .source import choose_table, deadline, readonly_database, sqlite_snapshot_path

LOAD_BYTES = 64 * 1024 * 1024
DUCKDB_TIMEOUT = 5.0


def storage(value):
    kind, converted = typed(value)
    if kind == "int" and not -(2 ** 63) <= converted < 2 ** 63:
        return "TEXT", str(converted)
    if kind in ("int", "bool"):
        return "INTEGER", int(converted)
    if kind == "float":
        return "REAL", converted
    if kind == "null":
        return None, None
    return "TEXT", str(converted)


def load_memory(source, max_rows):
    # A bounded buffer allows type inference across sparse records without a second read.
    rows, types, size = [], {}, 0
    with closing(source.rows()) as iterator:
        for row in iterator:
            if len(rows) >= max_rows:
                raise DataError("resource_limit", "Input exceeds --max-load-rows; query a SQLite database or a smaller file.")
            converted = {}
            for name, value in row.items():
                kind, item = storage(value)
                size += len(name.encode("utf-8")) + (len(item.encode("utf-8")) if isinstance(item, str) else 16) + 64
                if size > LOAD_BYTES:
                    raise DataError("resource_limit", "In-memory query input exceeds the 64 MiB estimated load budget; use SQLite.")
                converted[name] = item
                if name not in types:
                    types[name] = set()
                if kind:
                    types[name].add(kind)
            size += 128
            if size > LOAD_BYTES:
                raise DataError("resource_limit", "In-memory query input exceeds the 64 MiB estimated load budget; use SQLite.")
            rows.append(converted)
    if not source.columns:
        raise DataError("empty_input", "Cannot query input with no columns.")
    # SQLite resolves identifiers without ASCII case; reject ambiguous JSON/CSV keys.
    identifiers = [name.lower() for name in source.columns]
    if len(identifiers) != len(set(identifiers)):
        raise DataError("ambiguous_columns", "SQLite column names must be unique ignoring case.")
    schema = {}
    for name in source.columns:
        kinds = types.get(name, set())
        schema[name] = "TEXT" if "TEXT" in kinds or not kinds else "REAL" if "REAL" in kinds else "INTEGER"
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


def convenience_sql(args, table, columns):
    def identifier(name):
        if name not in columns:
            raise DataError("unknown_column", "Column does not exist: " + name)
        return quote_identifier(name)

    selected = [part.strip() for part in args.select.split(",")] if args.select else []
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
                expressions.append(function.upper() + "(" + identifier(name) + ") AS " + quote_identifier(alias))
            aliases.add(alias)
    sql = "SELECT " + (",".join(expressions) if expressions else "*") + " FROM " + quote_identifier(table)
    parameters, conditions = [], []
    for condition in args.where or []:
        match = re.fullmatch(r"(.+?)(>=|<=|!=|!~|=|>|<|~)(.*)", condition)
        if not match:
            raise DataError("invalid_filter", "Use --where column=value (also !=, >, >=, <, <=, ~, !~); repeat to AND filters.")
        name, operator, value = match.groups()
        column = identifier(name.strip())
        if operator in ("~", "!~"):
            escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append("LOWER(CAST(" + column + " AS TEXT)) " +
                              ("NOT LIKE" if operator == "!~" else "LIKE") + " ? ESCAPE '\\'")
            parameters.append("%" + escaped.lower() + "%")
            continue
        _, converted = storage(value)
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
            ordering.append((quote_identifier(name) if name in aliases else identifier(name)) + " " + direction.upper())
        sql += " ORDER BY " + ",".join(ordering)
    return sql, parameters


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
        names = []
        for column in cursor.description or []:
            base, suffix = column[0], 2
            name = base
            while name in names:
                name = base + "_" + str(suffix)
                suffix += 1
            names.append(name)
        rows, size, truncated, clipped_cells, memory_limited = [], 0, False, False, False
        for values in cursor:
            if len(rows) >= limit:
                truncated = True
                break
            row = dict(zip(names, values))
            preview = sanitize(row, cell_chars)
            clipped_cells |= preview != row
            size += len(json.dumps(preview, ensure_ascii=False).encode("utf-8")) + len(preview) * 96 + 128
            if size > 16 * 1024 * 1024:
                truncated = memory_limited = True
                break
            rows.append(preview)
        return {"column_names": names, "rows": rows, "truncated": truncated, "limit": limit,
                "memory_limited": memory_limited, "output_truncated": clipped_cells or memory_limited}
    except sqlite3.Error as exc:
        code = "unsafe_sql" if denied else "query_timeout" if "interrupted" in str(exc).lower() else "sql_error"
        raise DataError(code, str(exc)) from exc


def _load_duckdb_module():
    try:
        return importlib.import_module("duckdb")
    except Exception as exc:
        raise DataError("optional_dependency_missing", "DuckDB engine requires optional package 'duckdb'. Install it in an authorized environment or use --engine sqlite for supported tabular files.") from exc


def _strip_sql_literals_and_comments(sql):
    """Replace comments and quoted literals/identifiers with spaces for safe keyword scanning."""
    pattern = re.compile(
        r"--[^\n]*(?:\n|$)"
        r"|/\*[\s\S]*?\*/"
        r"|'(?:''|[^'])*'"
        r'|"(?:""|[^"])*"'
    )
    return pattern.sub(" ", sql)


def _validate_duckdb_sql(sql):
    if len(sql) > 65536:
        raise DataError("resource_limit", "SQL exceeds 65536 characters.")
    skeleton = _strip_sql_literals_and_comments(sql).strip()
    if not re.match(r"(?i)(?:SELECT\b|WITH\b|EXPLAIN\b)", skeleton):
        raise DataError("unsafe_sql", "Only SELECT, WITH ... SELECT, and EXPLAIN are allowed.")
    body = skeleton[:-1].rstrip() if skeleton.endswith(";") else skeleton
    if ";" in body:
        raise DataError("unsafe_sql", "Multiple SQL statements are not allowed.")
    forbidden_kw = re.search(
        r"(?i)\b(?:insert|update|delete|drop|alter|create|copy|attach|detach|pragma|install|load|"
        r"call|export|import|vacuum|checkpoint|replace|merge|set|reset|use|begin|commit|rollback|"
        r"truncate|grant|revoke)\b",
        body,
    )
    if forbidden_kw:
        raise DataError("unsafe_sql", "Only read-only query statements are allowed.")
    forbidden_fn = re.search(
        r"(?i)\b(?:read_[a-z0-9_]+|parquet_scan|sqlite_scan|sqlite_attach|glob|"
        r"duckdb_secrets|duckdb_extensions|getenv)\s*\(",
        body,
    )
    if forbidden_fn:
        raise DataError("unsafe_sql", "Direct file/extension access functions are not allowed; query the data view.")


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


def _query_duckdb(source, args):
    if source.format in ("csv", "tsv", "jsonl", "json") and source.encoding not in (None, "utf-8", "utf-8-sig"):
        raise DataError("encoding_error", "DuckDB " + source.format.upper() + " reader requires UTF-8; use --engine sqlite for " + str(source.encoding) + " files.")
    duckdb = _load_duckdb_module()
    with ExitStack() as stack:
        # The extracted .sqlite.gz snapshot must outlive view creation, execution
        # and row iteration; DuckDB closes before the snapshot directory is removed.
        sqlite_path = stack.enter_context(sqlite_snapshot_path(source.path)) if source.format == "sqlite" else None
        connection = stack.enter_context(closing(duckdb.connect(":memory:")))
        path_sql = str(source.path).replace("'", "''")
        if source.format == "sqlite":
            with readonly_database(sqlite_path) as sqlite_conn:
                source.table = choose_table(sqlite_conn, args.table)
        try:
            if hasattr(connection, "execute"):
                connection.execute("PRAGMA enable_progress_bar=false")
            if source.format == "parquet":
                connection.execute("CREATE VIEW data AS SELECT * FROM read_parquet('" + path_sql + "')")
                source.table = "data"
            elif source.format == "csv":
                connection.execute("CREATE VIEW data AS SELECT * FROM read_csv_auto('" + path_sql + "', header=true)")
            elif source.format == "tsv":
                connection.execute("CREATE VIEW data AS SELECT * FROM read_csv_auto('" + path_sql + "', header=true, delim='\\t')")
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
                connection.execute("CREATE VIEW data AS SELECT * FROM srcdb." + quote_identifier(source.table))
            else:
                raise DataError("unsupported_operation", "DuckDB engine supports CSV/TSV/JSONL/JSON/SQLite/Parquet inputs.")
            description = connection.execute("SELECT * FROM data LIMIT 0").description or []
        except DataError:
            raise
        except Exception as exc:
            raise DataError("sql_error", str(exc)) from exc
        source.columns = [item[0] for item in description]
        sql, parameters = (args.sql, []) if args.sql else convenience_sql(args, "data", source.columns)
        _validate_duckdb_sql(sql)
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
            names = [col[0] for col in (cursor.description or [])]
            rows, size, truncated, clipped_cells, memory_limited = [], 0, False, False, False
            for values in _duckdb_iter_rows(cursor, min(args.limit + 1, 256)):
                if len(rows) >= args.limit:
                    truncated = True
                    break
                row = dict(zip(names, values))
                preview = sanitize(row, args.cell_chars)
                clipped_cells |= preview != row
                size += len(json.dumps(preview, ensure_ascii=False, default=str).encode("utf-8")) + len(preview) * 96 + 128
                if size > 16 * 1024 * 1024:
                    truncated = memory_limited = True
                    break
                rows.append(preview)
            if timed_out:
                raise DataError("query_timeout", "DuckDB query exceeded the 5-second limit.")
            return {"column_names": names, "rows": rows, "truncated": truncated, "limit": args.limit,
                    "memory_limited": memory_limited, "output_truncated": clipped_cells or memory_limited,
                    "engine_used": "duckdb"}
        except DataError:
            raise
        except Exception as exc:
            if timed_out:
                raise DataError("query_timeout", "DuckDB query exceeded the 5-second limit.") from exc
            raise DataError("sql_error", str(exc)) from exc
        finally:
            timer.cancel()


def query(source, args):
    if args.sql and any((args.where, args.select, args.group_by, args.agg, args.order_by)):
        raise DataError("conflicting_options", "Use either --sql or convenience query flags.")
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
            sql, parameters = (args.sql, []) if args.sql else convenience_sql(args, "data", source.columns)
            result = execute_readonly(connection, sql, parameters, args.limit, args.cell_chars)
            result.update({"storage_types": schema, "loaded_rows": count})
    if engine == "sqlite":
        result["engine_used"] = "sqlite"
    return {**source.metadata(), **result}
