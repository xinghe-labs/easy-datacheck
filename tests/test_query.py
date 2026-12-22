import datetime
import decimal
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from support import CliCase
from lib.common import DataError, quote_identifier
from lib.query import execute_readonly, query as run_query
from lib.source import DataSource, readonly_database


class ImmediateTimer:
    """threading.Timer stand-in that fires the timeout callback inside start()."""

    def __init__(self, interval, function):
        self.interval, self.function = interval, function
        self.daemon = False

    def start(self):
        self.function()

    def cancel(self):
        pass


class TestQuery(CliCase):
    def setUp(self):
        super().setUp()
        self.csv = self.write("sales.csv", "id,team,amount,active\n1,A,10,true\n2,A,20,false\n3,B,30,true\n4,B,,false\n")

    def test_sql_inferred_storage_and_with_select(self):
        result, _ = self.invoke("query", self.csv, "--sql", "WITH x AS (SELECT * FROM data WHERE amount >= 20) SELECT sum(amount) AS total FROM x")
        self.assertEqual(result["rows"], [{"total": 50}])
        self.assertEqual(result["storage_types"], {"id": "INTEGER", "team": "TEXT", "amount": "INTEGER", "active": "INTEGER"})
        result, _ = self.invoke("query", self.csv, "--sql", "SELECT typeof(id) i, typeof(team) t FROM data LIMIT 1")
        self.assertEqual(result["rows"], [{"i": "integer", "t": "text"}])

    def test_convenience_select_filters_order_and_limit(self):
        result, _ = self.invoke("query", self.csv, "--select", "id,amount", "--where", "team=A", "--where", "amount>=10", "--order-by", "amount:desc", "--limit", "1")
        self.assertEqual(result["rows"], [{"id": 2, "amount": 20}])
        self.assertTrue(result["truncated"])
        result, _ = self.invoke("query", self.csv, "--where", "amount=null", "--select", "id")
        self.assertEqual(result["rows"], [{"id": 4}])

    def test_convenience_and_identifier_errors_report_exact_codes(self):
        empty = self.write("empty.csv", "")
        result, _ = self.invoke("query", empty, ok=False)
        self.assertEqual(result["error"]["code"], "empty_input")
        ambiguous = self.write("case.csv", "a,A\n1,2\n")
        result, _ = self.invoke("query", ambiguous, "--agg", "count", ok=False)
        self.assertEqual(result["error"]["code"], "ambiguous_columns")
        result, _ = self.invoke("query", self.csv, "--where", "bogus", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_filter")
        result, _ = self.invoke("query", self.csv, "--where", "amount>null", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_filter")
        result, _ = self.invoke("query", self.csv, "--order-by", "amount:sideways", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_order")
        result, _ = self.invoke("query", self.csv, "--order-by", "active")
        self.assertEqual(len(result["rows"]), 4)
        for name in ("", "a\x00b"):
            with self.assertRaises(DataError) as error:
                quote_identifier(name)
            self.assertEqual(error.exception.code, "invalid_identifier")

    def test_convenience_group_all_aggregates_and_alias_order(self):
        result, _ = self.invoke("query", self.csv, "--group-by", "team", "--agg", "count,sum:amount,avg:amount,min:amount,max:amount", "--order-by", "sum_amount:desc,team:asc")
        self.assertEqual(result["rows"], [
            {"team": "A", "count": 2, "sum_amount": 30, "avg_amount": 15, "min_amount": 10, "max_amount": 20},
            {"team": "B", "count": 2, "sum_amount": 30, "avg_amount": 30, "min_amount": 30, "max_amount": 30},
        ])

    def test_count_distinct_aggregate_and_alias_order(self):
        result, _ = self.invoke("query", self.csv, "--group-by", "team", "--agg", "count,count_distinct:amount", "--order-by", "count_distinct_amount:desc")
        self.assertEqual(result["rows"], [
            {"team": "A", "count": 2, "count_distinct_amount": 2},
            {"team": "B", "count": 2, "count_distinct_amount": 1},
        ])
        result, _ = self.invoke("query", self.csv, "--agg", "bad:id", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_aggregate")
        self.assertIn("count_distinct:col", result["error"]["message"])

    def test_convenience_contains_and_excludes_escape_like_wildcards(self):
        path = self.write("search.csv", "id,text\n1,Alpha%One\n2,alpha_two\n3,Beta%One\n4,gamma\n5,alphaXone\n6,alphaXtwo\n")
        result, _ = self.invoke("query", path, "--where", "text~alpha%one", "--select", "id")
        self.assertEqual(result["rows"], [{"id": 1}])
        result, _ = self.invoke("query", path, "--where", "text~alpha_two", "--select", "id")
        self.assertEqual(result["rows"], [{"id": 2}])
        result, _ = self.invoke("query", path, "--where", "text~ALPHA", "--select", "id", "--order-by", "id:asc")
        self.assertEqual(result["rows"], [{"id": 1}, {"id": 2}, {"id": 5}, {"id": 6}])
        result, _ = self.invoke("query", path, "--where", "text!~alpha%one", "--select", "id", "--order-by", "id:asc")
        self.assertEqual(result["rows"], [{"id": 2}, {"id": 3}, {"id": 4}, {"id": 5}, {"id": 6}])
        result, _ = self.invoke("query", path, "--where", "text!~alpha_two", "--select", "id", "--order-by", "id:asc")
        self.assertEqual(result["rows"], [{"id": 1}, {"id": 3}, {"id": 4}, {"id": 5}, {"id": 6}])

    def test_parameterized_values_cannot_inject_sql(self):
        result, _ = self.invoke("query", self.csv, "--where", "team=A' OR 1=1 --")
        self.assertEqual(result["rows"], [])
        result, _ = self.invoke("query", self.csv, "--select", 'id; DROP TABLE data;--', ok=False)
        self.assertEqual(result["error"]["code"], "unknown_column")

    def test_select_explain_and_comments(self):
        for sql in ("EXPLAIN QUERY PLAN SELECT * FROM data", "-- read only\n/* comment */ SELECT 1 AS x", "SELECT 'DROP TABLE data' AS text"):
            with self.subTest(sql=sql):
                result, _ = self.invoke("query", self.csv, "--sql", sql)
                self.assertTrue(result["rows"])

    def test_mutations_are_rejected_on_files_and_sqlite(self):
        database = self.database()
        before = database.read_bytes()
        statements = ("INSERT INTO users VALUES (4, 'x', 1)", "UPDATE users SET score=0", "DELETE FROM users", "DROP TABLE users",
                      "ALTER TABLE users ADD COLUMN foo", "ATTACH DATABASE ':memory:' AS other", "PRAGMA query_only=OFF",
                      "PRAGMA table_info(users)", "VACUUM", "CREATE TABLE x(a)", "BEGIN", "REPLACE INTO users VALUES(1,'a',0)",
                      "WITH x AS (SELECT 1) DELETE FROM users", "WITH x AS (SELECT 1) UPDATE users SET score=0")
        for path in (database, self.csv):
            for sql in statements:
                with self.subTest(path=path.suffix, sql=sql):
                    result, _ = self.invoke("query", path, "--sql", sql, ok=False)
                    self.assertIn(result["error"]["code"], ("unsafe_sql", "sql_error"))
        self.assertEqual(database.read_bytes(), before)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT sum(score) FROM users").fetchone()[0], 60.5)

    def test_extension_pragma_table_and_multiple_statements_rejected(self):
        for sql in ("SELECT load_extension('fake')", "SELECT * FROM pragma_table_info('data')", "SELECT 1; DROP TABLE data"):
            result, _ = self.invoke("query", self.csv, "--sql", sql, ok=False)
            self.assertIn(result["error"]["code"], ("unsafe_sql", "sql_error"))

    def test_sqlite_connection_is_really_readonly(self):
        database = self.database()
        with readonly_database(database) as connection:
            self.assertEqual(connection.execute("PRAGMA query_only").fetchone(), (1,))
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("DELETE FROM users")
            # Even turning off query_only cannot override the underlying mode=ro.
            connection.execute("PRAGMA query_only=OFF")
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("DELETE FROM users")

    def test_authorizer_works_without_python311_none_support(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            class OlderConnection:
                def set_authorizer(self, callback):
                    if callback is None:
                        raise TypeError("Python 3.9 requires a callable authorizer")
                    connection.set_authorizer(callback)

                def __getattr__(self, name):
                    return getattr(connection, name)

            result = execute_readonly(OlderConnection(), "SELECT 1 AS n", [], 1)
            self.assertEqual(result["rows"], [{"n": 1}])

    def test_sqlite_table_selection_and_raw_join(self):
        database = self.database()
        result, _ = self.invoke("query", database, "--sql", "SELECT u.id FROM users u JOIN named_users n ON n.id=u.id ORDER BY u.id")
        self.assertEqual(result["rows"], [{"id": 1}, {"id": 2}])
        result, _ = self.invoke("query", database, "--table", "users", "--select", "name", "--where", "id=1")
        self.assertEqual(result["rows"], [{"name": "张三"}])
        result, _ = self.invoke("query", database, ok=False)
        self.assertEqual(result["error"]["code"], "table_required")
        result, _ = self.invoke("query", database, "--table", "missing", ok=False)
        self.assertEqual(result["error"]["code"], "unknown_table")

    def test_sparse_columns_numeric_widening_and_big_integers(self):
        path = self.write("types.json", '[{"a":1},{"a":2.5,"b":true},{"b":false,"large":9223372036854775808}]')
        result, _ = self.invoke("query", path, "--sql", "SELECT sum(a) total, count(b) n FROM data")
        self.assertEqual(result["rows"], [{"total": 3.5, "n": 2}])
        self.assertEqual(result["storage_types"]["a"], "REAL")
        self.assertEqual(result["storage_types"]["large"], "TEXT")

    def test_limit_caps_raw_sql_and_load_limit_fails_without_partial_result(self):
        result, _ = self.invoke("query", self.csv, "--sql", "SELECT * FROM data", "--limit", "2")
        self.assertEqual(len(result["rows"]), 2)
        self.assertTrue(result["truncated"])
        result, _ = self.invoke("query", self.csv, "--max-load-rows", "2", "--agg", "count", ok=False)
        self.assertEqual(result["error"]["code"], "resource_limit")
        self.assertNotIn("rows", result)

    def test_memory_import_limit_fails_instead_of_partial_aggregation(self):
        from lib.common import DataError
        from lib.query import load_memory
        from lib.source import DataSource
        with patch("lib.query.LOAD_BYTES", 10):
            with self.assertRaises(DataError) as error:
                load_memory(DataSource(self.csv), 100)
        self.assertEqual(error.exception.code, "resource_limit")

    def test_conflicting_or_invalid_options(self):
        for flags in (("--sql", "SELECT 1", "--where", "id=1"), ("--agg", "bad:id"),
                      ("--where", "missing=1"), ("--where", "bad"), ("--order-by", "id:sideways"),
                      ("--group-by", "team", "--select", "id"), ("--table", "other")):
            with self.subTest(flags=flags):
                self.invoke("query", self.csv, *flags, ok=False)

    def test_duplicate_result_names_do_not_lose_values(self):
        result, _ = self.invoke("query", self.csv, "--sql", "SELECT 1 AS x, 2 AS x")
        self.assertEqual(result["rows"], [{"x": 1, "x_2": 2}])

    def test_deadline_interrupts_recursive_query(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            from lib.common import DataError
            with patch("lib.source.time.monotonic", side_effect=[0, 10, 10, 10]):
                with self.assertRaises(DataError) as raised:
                    execute_readonly(connection, "WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x) SELECT sum(n) FROM x", [], 1)
            self.assertEqual(raised.exception.code, "query_timeout")


    def test_engine_sqlite_reports_engine_used(self):
        result, _ = self.invoke('query', self.csv, '--engine', 'sqlite', '--agg', 'count')
        self.assertEqual(result['engine_used'], 'sqlite')
        self.assertEqual(result['rows'][0]['count'], 4)

    def _run_main(self, *argv):
        import io, json
        from contextlib import redirect_stdout, redirect_stderr
        from lib.cli import main
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(argv))
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_engine_auto_csv_does_not_import_duckdb(self):
        real_import = __import__('importlib').import_module
        def guarded(name, package=None):
            if name == 'duckdb':
                raise AssertionError('duckdb should not be imported for auto csv')
            return real_import(name, package) if package is None else real_import(name, package)
        with patch('lib.query.importlib.import_module', side_effect=guarded):
            code, result, _ = self._run_main('query', str(self.csv), '--agg', 'count')
        self.assertEqual(code, 0)
        self.assertNotIn('engine_used', result)

    def test_engine_duckdb_missing_dependency(self):
        real_import = __import__('importlib').import_module
        def missing(name, package=None):
            if name == 'duckdb':
                raise ModuleNotFoundError('No module named duckdb')
            return real_import(name, package)
        with patch('lib.query.importlib.import_module', side_effect=missing):
            code, result, _ = self._run_main('query', str(self.csv), '--engine', 'duckdb', '--agg', 'count')
        self.assertEqual(code, 2)
        self.assertEqual(result['error']['code'], 'optional_dependency_missing')

    def test_parquet_auto_requires_duckdb_when_missing(self):
        parquet = self.write('data.parquet', 'not-a-real-parquet')
        real_import = __import__('importlib').import_module
        def missing(name, package=None):
            if name == 'duckdb':
                raise ModuleNotFoundError('No module named duckdb')
            return real_import(name, package)
        with patch('lib.query.importlib.import_module', side_effect=missing):
            code, result, _ = self._run_main('query', str(parquet), '--sql', 'SELECT 1')
        self.assertEqual(code, 2)
        self.assertEqual(result['error']['code'], 'optional_dependency_missing')

    def test_engine_duckdb_available_mocked(self):
        class FakeCursor:
            description = [('n', None)]
            def fetchall(self):
                return [(4,)]
        class FakeConn:
            def execute(self, sql, params=None):
                if 'LIMIT 0' in sql:
                    return SimpleNamespace(description=[('id', None), ('team', None)])
                return FakeCursor()
            def close(self):
                pass
        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch('lib.query.importlib.import_module', return_value=fake) as imp:
            code, result, _ = self._run_main('query', str(self.csv), '--engine', 'duckdb', '--sql', 'SELECT count(*) AS n FROM data')
        self.assertEqual(code, 0)
        imp.assert_called_with('duckdb')
        self.assertEqual(result['engine_used'], 'duckdb')
        self.assertEqual(result['rows'], [{'n': 4}])

    def test_parquet_with_duckdb_mocked(self):
        parquet = self.write('data.parquet', 'fake')
        class FakeCursor:
            description = [('x', None)]
            def fetchall(self):
                return [(1,)]
        class FakeConn:
            def __init__(self):
                self.sqls = []
            def execute(self, sql, params=None):
                self.sqls.append(sql)
                if 'LIMIT 0' in sql:
                    return SimpleNamespace(description=[('x', None)])
                return FakeCursor()
            def close(self):
                pass
        conn = FakeConn()
        fake = SimpleNamespace(connect=lambda path: conn)
        with patch('lib.query.importlib.import_module', return_value=fake):
            code, result, _ = self._run_main('query', str(parquet), '--engine', 'duckdb', '--sql', 'SELECT 1 AS x')
        self.assertEqual(code, 0)
        self.assertTrue(any('read_parquet' in s for s in conn.sqls))
        self.assertEqual(result['engine_used'], 'duckdb')

    def test_duckdb_sql_guard_rejects_cte_mutations_multistmt_and_external_reads(self):
        class FakeConn:
            def execute(self, sql, params=None):
                if 'LIMIT 0' in sql:
                    return SimpleNamespace(description=[('id', None)])
                if 'CREATE VIEW' in sql or 'PRAGMA' in sql:
                    return SimpleNamespace(description=[])
                raise AssertionError('Unsafe SQL should not execute: ' + sql)
            def close(self):
                pass
        fake = SimpleNamespace(connect=lambda path: FakeConn())
        unsafe_queries = (
            "WITH x AS (SELECT 1) INSERT INTO t VALUES (1)",
            "SELECT 1; DROP TABLE data",
            "SELECT * FROM read_csv_auto('/etc/passwd')",
            "SELECT * FROM parquet_scan('other.parquet')",
            "COPY data TO 'out.csv'",
        )
        with patch('lib.query.importlib.import_module', return_value=fake):
            for sql in unsafe_queries:
                with self.subTest(sql=sql):
                    code, result, _ = self._run_main('query', str(self.csv), '--engine', 'duckdb', '--sql', sql)
                    self.assertEqual(code, 2)
                    self.assertEqual(result['error']['code'], 'unsafe_sql')

    def test_duckdb_allows_string_literals_and_uses_fetchmany(self):
        class StreamingCursor:
            description = [('text', None)]
            def __init__(self):
                self.batches = [[('DROP TABLE data',)], []]
                self.fetchmany_called = 0
            def fetchmany(self, n):
                self.fetchmany_called += 1
                return self.batches.pop(0)
            def fetchall(self):
                raise AssertionError('Should prefer fetchmany over fetchall')
        cur = StreamingCursor()
        class FakeConn:
            def execute(self, sql, params=None):
                if 'LIMIT 0' in sql:
                    return SimpleNamespace(description=[('id', None)])
                if 'CREATE VIEW' in sql or 'PRAGMA' in sql:
                    return SimpleNamespace(description=[])
                return cur
            def close(self):
                pass
        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch('lib.query.importlib.import_module', return_value=fake):
            code, result, _ = self._run_main('query', str(self.csv), '--engine', 'duckdb', '--sql', "SELECT 'DROP TABLE data' AS text")
        self.assertEqual(code, 0)
        self.assertGreaterEqual(cur.fetchmany_called, 1)
        self.assertEqual(result['rows'], [{'text': 'DROP TABLE data'}])

    def test_duckdb_rejects_non_utf8_csv(self):
        path = self.write('gb.csv', 'id,name\n1,中文\n', 'gb18030')
        code, result, _ = self._run_main('query', str(path), '--engine', 'duckdb', '--agg', 'count')
        self.assertEqual(code, 2)
        self.assertEqual(result['error']['code'], 'encoding_error')
        self.assertIn('gb18030', result['error']['message'])

    def test_also_join_across_csv_jsonl_and_xlsx(self):
        from test_formats import xlsx_bytes
        main = self.write("orders.csv", "id,customer,total\n1,a,10\n2,b,20\n3,c,30\n")
        extra = self.write("scores.jsonl", '{"id":1,"score":7}\n{"id":2,"score":9}\n{"id":3,"score":11}\n')
        sheet = "".join((
            '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>region</t></is></c></row>',
            '<row r="2"><c r="A2"><v>1</v></c><c r="B2" t="inlineStr"><is><t>East</t></is></c></row>',
            '<row r="3"><c r="A3"><v>2</v></c><c r="B3" t="inlineStr"><is><t>West</t></is></c></row>',
        ))
        book = self.write("regions.xlsx", xlsx_bytes((("Regions", sheet),)))
        sql = ("SELECT o.id, o.total, s.score, r.region FROM data o "
               "JOIN data_2 s ON s.id = o.id LEFT JOIN data_3 r ON r.id = o.id ORDER BY o.id")
        result, _ = self.invoke("query", main, "--also", extra, "--also", book, "--sql", sql)
        self.assertEqual(result["rows"], [
            {"id": 1, "total": 10, "score": 7, "region": "East"},
            {"id": 2, "total": 20, "score": 9, "region": "West"},
            {"id": 3, "total": 30, "score": 11, "region": None},
        ])
        self.assertEqual(result["tables_loaded"], {"data": 3, "data_2": 3, "data_3": 2})
        self.assertEqual(result["loaded_rows"], 8)
        self.assertEqual(result["engine_used"], "sqlite")
        self.assertEqual(result["format"], "csv")

    def test_also_requires_sql_and_single_file_unchanged(self):
        extra = self.write("extra.csv", "id,v\n1,x\n")
        result, _ = self.invoke("query", self.csv, "--also", extra, "--agg", "count", ok=False)
        self.assertEqual(result["error"]["code"], "conflicting_options")
        self.assertIn("--sql", result["error"]["message"])
        result, _ = self.invoke("query", self.csv, "--agg", "count")
        self.assertNotIn("tables_loaded", result)
        self.assertEqual(result["loaded_rows"], 4)

    def test_also_shares_row_and_memory_budget(self):
        from lib.query import query as run_query
        extra = self.write("extra.csv", "id,v\n1,x\n2,y\n")
        args = SimpleNamespace(sql="SELECT 1 AS n", also=[str(extra)], engine="auto", max_load_rows=3,
                               limit=10, cell_chars=200, where=None, select=None, group_by=None,
                               agg=None, order_by=None, table=None)
        with self.assertRaises(DataError) as error:
            run_query(DataSource(self.csv), args)
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("--max-load-rows", error.exception.args[0])
        args.max_load_rows = 100
        with patch("lib.query.LOAD_BYTES", 10):
            with self.assertRaises(DataError) as error:
                run_query(DataSource(self.csv), args)
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("64 MiB", error.exception.args[0])

    def test_select_exclusions_and_wildcards(self):
        path = self.write("cols.csv", "id,secret,prefix_a,prefix_b,note\n1,x,10,20,hi\n2,y,30,40,ok\n")
        result, _ = self.invoke("query", path, "--select", "!secret", "--order-by", "id:asc")
        self.assertEqual(result["column_names"], ["id", "prefix_a", "prefix_b", "note"])
        result, _ = self.invoke("query", path, "--select", "id,prefix_*")
        self.assertEqual(result["column_names"], ["id", "prefix_a", "prefix_b"])
        result, _ = self.invoke("query", path, "--select", "*,!secret,!note")
        self.assertEqual(result["column_names"], ["id", "prefix_a", "prefix_b"])
        result, _ = self.invoke("query", path, "--select", "prefix_?")
        self.assertEqual(result["column_names"], ["prefix_a", "prefix_b"])
        result, _ = self.invoke("query", path, "--select", "missing_*", ok=False)
        self.assertEqual(result["error"]["code"], "unknown_column")
        result, _ = self.invoke("query", path, "--select", "!missing", ok=False)
        self.assertEqual(result["error"]["code"], "unknown_column")
        result, _ = self.invoke("query", path, "--select", "*,!id,!secret,!prefix_*,!note", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_query")

    def test_delimiter_override_in_query(self):
        path = self.write("semi.csv", "id;name;amount\n1;a;10\n2;b;20\n")
        result, _ = self.invoke("query", path, "--delimiter", ";", "--select", "name,amount", "--order-by", "amount:desc", "--limit", "1")
        self.assertEqual(result["rows"], [{"name": "b", "amount": 20}])
        result, _ = self.invoke("query", path, "--delimiter", "tab", "--select", "name", ok=False)
        self.assertEqual(result["error"]["code"], "unknown_column")

    def test_also_duckdb_rejects_unsupported_format_and_registers_views(self):
        from test_formats import xlsx_bytes
        book = self.write("book.xlsx", xlsx_bytes((("S", '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c></row>'),)))
        class RejectConn:
            def execute(self, sql, params=None):
                return SimpleNamespace(description=[])
            def close(self):
                pass
        with patch("lib.query.importlib.import_module", return_value=SimpleNamespace(connect=lambda path: RejectConn())):
            code, result, _ = self._run_main("query", str(self.csv), "--also", str(book), "--engine", "duckdb", "--sql", "SELECT 1 AS n")
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "unsupported_operation")
        self.assertIn("--engine sqlite", result["error"]["message"])

        extra = self.write("extra.jsonl", '{"id":1}\n')
        statements = []

        class Cursor:
            description = [("n", None)]
            def __init__(self):
                self.batches = [[(2,)], []]
            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []

        class FakeConn:
            def execute(self, sql, params=None):
                statements.append(sql)
                if "LIMIT 0" in sql:
                    return SimpleNamespace(description=[("id", None)])
                if sql.startswith("CREATE VIEW") or sql.startswith("PRAGMA"):
                    return SimpleNamespace(description=[])
                return Cursor()
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch("lib.query.importlib.import_module", return_value=fake):
            code, result, _ = self._run_main("query", str(self.csv), "--also", str(extra), "--engine", "duckdb",
                                             "--sql", "SELECT count(*) AS n FROM data JOIN data_2 USING (id)")
        self.assertEqual(code, 0)
        self.assertEqual(result["rows"], [{"n": 2}])
        self.assertTrue(any(sql.startswith('CREATE VIEW data ') for sql in statements))
        self.assertTrue(any(sql.startswith('CREATE VIEW data_2 ') for sql in statements))
        self.assertEqual(result["tables_loaded"], {"data": str(self.csv.resolve()), "data_2": str(extra.resolve())})

    def test_duckdb_sqlite_gz_attaches_extracted_snapshot(self):
        from lib.query import _query_duckdb
        database = self.database()
        compressed = self.gz(database)
        source = DataSource(compressed)
        attached = []

        class Cursor:
            description = [('n', None)]
            def __init__(self):
                self.batches = [[(3,)]]
            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []

        class FakeConn:
            def execute(self, sql, params=None):
                if sql.startswith('ATTACH'):
                    attached.append(Path(re.search(r"ATTACH '([^']*)'", sql).group(1)))
                    return SimpleNamespace(description=[])
                if 'LIMIT 0' in sql:
                    return SimpleNamespace(description=[('id', None), ('name', None), ('score', None)])
                if 'CREATE VIEW' in sql or 'PRAGMA' in sql or sql.startswith('LOAD'):
                    return SimpleNamespace(description=[])
                return Cursor()
            def close(self):
                pass

        args = SimpleNamespace(table='users', sql='SELECT count(*) AS n FROM data', limit=10, cell_chars=200,
                               where=None, select=None, group_by=None, agg=None, order_by=None)
        with patch('lib.query.importlib.import_module', return_value=SimpleNamespace(connect=lambda path: FakeConn())):
            result = _query_duckdb(source, args)
        self.assertEqual(result['engine_used'], 'duckdb')
        self.assertEqual(result['rows'], [{'n': 3}])
        self.assertEqual(len(attached), 1)
        self.assertEqual(attached[0].suffix, '.sqlite')
        self.assertFalse(attached[0].exists())

    def test_duckdb_timeout_interrupts_and_raises(self):
        from lib.query import _query_duckdb
        interrupted = []
        source = DataSource(self.csv)

        class SlowCursor:
            description = [('n', None)]
            def __init__(self):
                self.calls = 0
            def fetchmany(self, n):
                self.calls += 1
                if self.calls == 1:
                    time.sleep(.2)
                    return [(4,)]
                return []

        class FakeConn:
            def execute(self, sql, params=None):
                if 'LIMIT 0' in sql:
                    return SimpleNamespace(description=[('id', None), ('team', None)])
                if 'CREATE VIEW' in sql or 'PRAGMA' in sql:
                    return SimpleNamespace(description=[])
                return SlowCursor()
            def interrupt(self):
                interrupted.append(True)
            def close(self):
                pass

        args = SimpleNamespace(table=None, sql='SELECT count(*) AS n FROM data', limit=10, cell_chars=200,
                               where=None, select=None, group_by=None, agg=None, order_by=None)
        with patch('lib.query.DUCKDB_TIMEOUT', .02), \
                patch('lib.query.importlib.import_module', return_value=SimpleNamespace(connect=lambda path: FakeConn())):
            with self.assertRaises(DataError) as error:
                _query_duckdb(source, args)
        self.assertEqual(error.exception.code, 'query_timeout')
        self.assertTrue(interrupted)

    def test_duckdb_sqlite_gz_snapshot_survives_view_execute_and_fetch(self):
        database = self.database()
        compressed = self.gz(database)
        attached = []
        observed = {'view': [], 'execute': [], 'fetch': []}

        class Cursor:
            description = [('n', None)]
            def __init__(self):
                self.batches = [[(3,)], []]
            def fetchmany(self, n):
                observed['fetch'].append(attached[0].exists())
                return self.batches.pop(0) if self.batches else []

        class FakeConn:
            def execute(self, sql, params=None):
                if sql.startswith('ATTACH'):
                    attached.append(Path(re.search(r"ATTACH '([^']*)'", sql).group(1)))
                    return SimpleNamespace(description=[])
                if 'LIMIT 0' in sql:
                    observed['view'].append(attached[0].exists())
                    return SimpleNamespace(description=[('id', None), ('name', None), ('score', None)])
                if ('CREATE VIEW' in sql or 'PRAGMA' in sql or sql.startswith('LOAD')
                        or sql.startswith('SET')):
                    return SimpleNamespace(description=[])
                observed['execute'].append(attached[0].exists())
                return Cursor()
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch('lib.query.importlib.import_module', return_value=fake):
            code, result, _ = self._run_main('query', str(compressed), '--engine', 'duckdb', '--table', 'users',
                                             '--sql', 'SELECT count(*) AS n FROM data')
        self.assertEqual(code, 0)
        self.assertEqual(result['rows'], [{'n': 3}])
        self.assertEqual(len(attached), 1)
        self.assertEqual(observed['view'], [True])
        self.assertEqual(observed['execute'], [True])
        self.assertTrue(observed['fetch'])
        self.assertTrue(all(observed['fetch']))
        self.assertFalse(attached[0].exists())

    def test_duckdb_execution_error_becomes_structured_sql_error(self):
        class FakeConn:
            def execute(self, sql, params=None):
                if 'LIMIT 0' in sql:
                    return SimpleNamespace(description=[('id', None), ('team', None)])
                if 'CREATE VIEW' in sql or 'PRAGMA' in sql:
                    return SimpleNamespace(description=[])
                raise RuntimeError('Parser Error: syntax error')
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch('lib.query.importlib.import_module', return_value=fake):
            code, result, _ = self._run_main('query', str(self.csv), '--engine', 'duckdb', '--sql', 'SELECT * FROM data')
        self.assertEqual(code, 2)
        self.assertFalse(result['ok'])
        self.assertEqual(result['error']['code'], 'sql_error')
        self.assertIn('Parser Error: syntax error', result['error']['message'])

    def test_duckdb_view_creation_error_becomes_structured_sql_error(self):
        class FakeConn:
            def execute(self, sql, params=None):
                if 'CREATE VIEW' in sql:
                    raise RuntimeError('Catalog Error: view creation failed')
                return SimpleNamespace(description=[])
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch('lib.query.importlib.import_module', return_value=fake):
            code, result, _ = self._run_main('query', str(self.csv), '--engine', 'duckdb', '--sql', 'SELECT 1 AS n')
        self.assertEqual(code, 2)
        self.assertEqual(result['error']['code'], 'sql_error')
        self.assertIn('view creation failed', result['error']['message'])

    def test_duckdb_rejects_non_utf8_json_and_jsonl(self):
        jsonl = self.write('gb.jsonl', '{"id":1,"name":"中文"}\n', 'gb18030')
        document = self.write('utf16.json', '[{"id":1,"name":"中文"}]', 'utf-16')
        for path, label in ((jsonl, 'JSONL'), (document, 'JSON')):
            with self.subTest(format=label):
                code, result, _ = self._run_main('query', str(path), '--engine', 'duckdb', '--agg', 'count')
                self.assertEqual(code, 2)
                self.assertEqual(result['error']['code'], 'encoding_error')
                self.assertIn('DuckDB ' + label + ' reader requires UTF-8', result['error']['message'])
                self.assertIn('--engine sqlite', result['error']['message'])

    def test_duckdb_deduplicates_names_and_serializes_temporal_values(self):
        class FakeCursor:
            description = [("x", None), ("x", None), ("day", None), ("amount", None), ("elapsed", None)]
            def __init__(self):
                self.batches = [[(1, 2, datetime.date(2026, 1, 2), decimal.Decimal("1.50"),
                                  datetime.timedelta(days=1))], []]
            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []

        class FakeConn:
            def execute(self, sql, params=None):
                if "LIMIT 0" in sql:
                    return SimpleNamespace(description=FakeCursor.description)
                if ("CREATE VIEW" in sql or "PRAGMA" in sql or sql.startswith("SET")
                        or sql.startswith("LOAD")):
                    return SimpleNamespace(description=[])
                return FakeCursor()
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch("lib.query.importlib.import_module", return_value=fake):
            code, result, _ = self._run_main(
                "query", str(self.csv), "--engine", "duckdb",
                "--sql", "SELECT 1 AS x, 2 AS x, DATE '2026-01-02' AS day, 1.50 AS amount, INTERVAL 1 DAY AS elapsed")
        self.assertEqual(code, 0)
        self.assertEqual(result["column_names"], ["x", "x_2", "day", "amount", "elapsed"])
        self.assertEqual(result["rows"], [{"x": 1, "x_2": 2, "day": "2026-01-02", "amount": "1.50",
                                           "elapsed": "1 day, 0:00:00"}])
        # Scalar normalization is not data loss.
        self.assertFalse(result["output_truncated"])

    def test_sanitize_marks_clipped_decimal_and_interval_as_changed(self):
        from lib.common import sanitize
        for value in (decimal.Decimal("12345678901234567890123456789012345678"),
                      datetime.timedelta(days=123456789)):
            with self.subTest(value=type(value).__name__):
                text = str(value)
                changed = []
                result = sanitize({"v": value}, 10, changed=changed)
                self.assertEqual(result["v"], text[:9] + "…")
                self.assertTrue(changed)
                intact = []
                self.assertEqual(sanitize({"v": value}, 1000, changed=intact), {"v": text})
                self.assertEqual(intact, [])

    def test_sanitize_marks_only_real_loss_for_bytes_and_objects(self):
        from lib.common import sanitize
        changed = []
        self.assertEqual(sanitize({"v": b"\x01\x02"}, 10, changed=changed), {"v": "0102"})
        self.assertEqual(changed, [])
        changed = []
        self.assertEqual(sanitize({"v": b"\x01" * 10}, 10, changed=changed), {"v": "010101010…"})
        self.assertTrue(changed)

        class Custom:
            def __str__(self):
                return "0123456789abcdef"

        changed = []
        self.assertEqual(sanitize({"v": Custom()}, 10, changed=changed), {"v": "012345678…"})
        self.assertTrue(changed)
        changed = []
        self.assertEqual(sanitize({"v": Custom()}, 100, changed=changed), {"v": "0123456789abcdef"})
        self.assertEqual(changed, [])

    def test_duckdb_sql_guard_allows_read_functions_and_rejects_replacement_scans(self):
        statements = []
        class Cursor:
            description = [("t", None)]
            def __init__(self):
                self.batches = [[(1,)], []]
            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []

        class FakeConn:
            def execute(self, sql, params=None):
                statements.append(sql)
                if "LIMIT 0" in sql:
                    return SimpleNamespace(description=[("id", None), ("set", None), ("load", None), ("call", None)])
                if ("CREATE VIEW" in sql or "PRAGMA" in sql or sql.startswith("SET")
                        or sql.startswith("LOAD")):
                    return SimpleNamespace(description=[])
                return Cursor()
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        allowed = (
            "SELECT replace(team, 'A', 'Z') AS t FROM data",
            "SELECT set, load, call FROM data",
        )
        rejected = (
            "SELECT * FROM 'secret.csv'",
            "SELECT * FROM data JOIN 'secret.csv' s ON 1 = 1",
            "SELECT * FROM query('SELECT 1')",
            "SELECT * FROM sniff_csv('other.csv')",
            "SELECT * FROM glob('*')",
        )
        with patch("lib.query.importlib.import_module", return_value=fake):
            for sql in allowed:
                with self.subTest(sql=sql):
                    code, result, _ = self._run_main("query", str(self.csv), "--engine", "duckdb", "--sql", sql)
                    self.assertEqual(code, 0)
                    self.assertIn(sql, statements)
            for sql in rejected:
                with self.subTest(sql=sql):
                    code, result, _ = self._run_main("query", str(self.csv), "--engine", "duckdb", "--sql", sql)
                    self.assertEqual(code, 2)
                    self.assertEqual(result["error"]["code"], "unsafe_sql")
                    self.assertNotIn(sql, statements)

    def test_duckdb_sql_guard_tokenizes_comments_literals_and_quoted_names(self):
        from lib.query import _validate_duckdb_sql
        allowed = (
            "SELECT trim('x' FROM team) AS t FROM data",
            "SELECT substring('hello' FROM 2) AS s FROM data",
            "SELECT extract(YEAR FROM DATE '2026-01-02') AS y FROM data",
            "SELECT * FROM /* /* nested */ */ data",
            'SELECT * FROM "data"',
            "SELECT * FROM `data`",
            "SELECT `delete`, `copy` FROM data",
            "SELECT * FROM data, (SELECT 'a', 'b' FROM data) x",
            "SELECT * FROM data, (data d JOIN data d2 ON d.id = d2.id)",
            "SELECT * FROM data, (FROM data SELECT id)",
            "SELECT * FROM data, (TABLE data)",
            "SELECT * FROM data, (DESCRIBE data)",
            "SELECT * FROM data WHERE team = '--' AND id = 1",
            "SELECT * FROM data ORDER BY id;",
            "EXPLAIN SELECT * FROM data",
            "EXPLAIN (FORMAT json) SELECT * FROM data",
            'SELECT "delete", "copy" FROM data',
        )
        rejected = (
            "SELECT * FROM data, 'secret.csv' s",
            "SELECT '--' AS x, s.ssn FROM 'secret.csv' s",
            "SELECT * FROM /* /* ' */ */ 'secret.csv'",
            'SELECT * FROM "secret.csv"',
            "SELECT * FROM `secret.csv`",
            "SELECT * FROM `read_csv`('secret.csv')",
            "SELECT * FROM `query`('SELECT 1')",
            "SELECT * FROM `glob`('*')",
            "SELECT * FROM data, $$secret.csv$$ s",
            "SELECT * FROM data, (data JOIN 'secret.csv' ON true)",
            "SELECT * FROM data WHERE EXISTS (SELECT 1 FROM 'secret.csv')",
            "SELECT * FROM data, (FROM 'secret.csv')",
            "SELECT * FROM (TABLE 'secret.csv') x",
            "SELECT * FROM data, (SUMMARIZE 'secret.csv')",
            "SELECT * FROM (PIVOT 'secret.csv' ON ssn) x",
            "SELECT * FROM (DESCRIBE 'secret.csv') x",
            'SELECT * FROM "read_csv"(\'secret.csv\')',
            "SELECT * FROM json_execute_serialized_sql(json_serialize_sql('SELECT 1'))",
            "SELECT * FROM parquet_full_metadata('x.parquet')",
            "SELECT * FROM sqlite_scan('x.sqlite', 't')",
            "EXPLAIN ANALYZE SELECT * FROM data",
            "EXPLAIN (ANALYZE, FORMAT json) SELECT * FROM data",
            "EXPLAIN CALL pragma_version()",
            "EXPLAIN LOAD sqlite",
            "SELECT 1; SELECT 2",
            "SELECT * FROM data; DROP TABLE data",
        )
        for sql in allowed:
            with self.subTest(allowed=sql):
                _validate_duckdb_sql(sql)
        for sql in rejected:
            with self.subTest(rejected=sql):
                with self.assertRaises(DataError) as caught:
                    _validate_duckdb_sql(sql)
                self.assertEqual(caught.exception.code, "unsafe_sql")

    def test_duckdb_csv_view_uses_sqlite_header_names(self):
        from lib.query import _duckdb_csv_view
        path = self.write("dup3.csv", "a,a,,a\n1,2,3,4\n")
        source = DataSource(path)
        sql = _duckdb_csv_view("data", source, str(path).replace("'", "''"))
        self.assertIn("names=['a', 'a_2', 'column_3', 'a_3']", sql)
        self.assertIn("Empty/duplicate CSV headers were assigned unique names.", source.warnings)

    def test_duckdb_filesystem_lock_restricts_to_input_paths(self):
        from lib.query import _allowed_input_paths, _lock_duckdb_filesystem
        recorded = []

        class Conn:
            def execute(self, sql, params=None):
                recorded.append(sql)
                return SimpleNamespace(description=[])

        database = self.directory / "a.sqlite"
        entries = _allowed_input_paths([(self.csv, False), (database, True)])
        self.assertIn(str(database) + "-wal", entries)
        self.assertIn(str(database) + "-shm", entries)
        _lock_duckdb_filesystem(Conn(), entries)
        self.assertTrue(recorded[0].startswith("SET allowed_paths=["))
        self.assertIn(str(self.csv), recorded[0])
        self.assertEqual(recorded[1], "SET enable_external_access=false")

        class OldDuckDb:
            def execute(self, sql, params=None):
                raise RuntimeError("setting does not exist")

        _lock_duckdb_filesystem(OldDuckDb(), entries)

    def test_duckdb_multi_keeps_sqlite_snapshots_until_the_connection_closes(self):
        from lib.query import _query_duckdb_multi
        database = self.directory / "single.sqlite"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE users(id INTEGER, name TEXT)")
            connection.execute("INSERT INTO users VALUES (1, 'a')")
        compressed = self.gz(database)
        attached, observed = [], {}

        class Cursor:
            description = [("n", None)]
            def __init__(self):
                self.batches = [[(1,)], []]
            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []

        class FakeConn:
            def execute(self, sql, params=None):
                if sql.startswith("ATTACH"):
                    attached.append(Path(re.search(r"ATTACH '([^']*)'", sql).group(1)))
                    return SimpleNamespace(description=[])
                if "LIMIT 0" in sql:
                    observed["view_exists"] = [item.exists() for item in attached]
                    return SimpleNamespace(description=[("n", None)])
                if ("CREATE VIEW" in sql or "PRAGMA" in sql or sql.startswith("SET")
                        or sql.startswith("LOAD")):
                    return SimpleNamespace(description=[])
                return Cursor()
            def close(self):
                observed["close_exists"] = [item.exists() for item in attached]

        args = SimpleNamespace(table=None, sql="SELECT count(*) AS n FROM data JOIN data_2 USING (id)",
                               limit=10, cell_chars=200, where=None, select=None, group_by=None,
                               agg=None, order_by=None)
        sources = [DataSource(self.csv), DataSource(compressed)]
        with patch("lib.query.importlib.import_module",
                   return_value=SimpleNamespace(connect=lambda path: FakeConn())):
            result = _query_duckdb_multi(sources, ["data", "data_2"], args)
        self.assertEqual(result["rows"], [{"n": 1}])
        self.assertEqual(len(attached), 1)
        self.assertEqual(attached[0].suffix, ".sqlite")
        self.assertEqual(observed["view_exists"], [True])
        self.assertEqual(observed["close_exists"], [True])
        self.assertFalse(attached[0].exists())

    def test_duckdb_file_inputs_only_accept_the_data_table_name(self):
        result, _ = self.invoke("query", self.csv, "--table", "other", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_arguments")
        self.assertIn("--table applies only to SQLite inputs", result["error"]["message"])
        result, _ = self.invoke("query", self.csv, "--table", "data", "--agg", "count")
        self.assertEqual(result["rows"], [{"count": 4}])

    def test_huge_integer_columns_compare_and_order_numerically(self):
        path = self.write("huge.csv", "id,v\n1,99999999999999999999\n2,10\n3,9223372036854775809\n4,5\n")
        result, _ = self.invoke("query", path, "--where", "v>=9", "--select", "id", "--order-by", "v:asc")
        self.assertEqual(result["rows"], [{"id": 2}, {"id": 3}, {"id": 1}])
        result, _ = self.invoke("query", path, "--where", "v=99999999999999999999", "--select", "id")
        self.assertEqual(result["rows"], [{"id": 1}])
        result, _ = self.invoke("query", path, "--agg", "min:v,max:v")
        self.assertEqual(result["rows"], [{"min_v": 5.0, "max_v": 1e20}])
        self.assertEqual(result["storage_types"]["v"], "TEXT")

    def test_secondary_sqlite_inputs_must_contain_exactly_one_table(self):
        two = self.directory / "two.sqlite"
        with closing(sqlite3.connect(two)) as connection, connection:
            connection.execute("CREATE TABLE a(x)")
            connection.execute("CREATE TABLE b(y)")
        result, _ = self.invoke("query", self.csv, "--also", two, "--sql", "SELECT 1", ok=False)
        self.assertEqual(result["error"]["code"], "table_required")
        self.assertIn("data_2", result["error"]["message"])
        self.assertIn("--table applies only to the primary input", result["error"]["message"])
        one = self.directory / "one.sqlite"
        with closing(sqlite3.connect(one)) as connection, connection:
            connection.execute("CREATE TABLE a(x)")
            connection.execute("INSERT INTO a VALUES (1)")
        result, _ = self.invoke("query", self.csv, "--also", one,
                                "--sql", "SELECT (SELECT count(*) FROM data_2) AS n")
        self.assertEqual(result["rows"], [{"n": 1}])

    def test_options_that_do_not_apply_to_the_input_are_rejected(self):
        cases = (
            ("profile", str(self.csv), "--table", "users"),
            ("profile", str(self.csv), "--sheet", "Sheet1"),
            ("sample", str(self.csv), "--limit", "5"),
            ("pii", str(self.csv), "--limit", "5"),
            ("check", str(self.csv), "--rule", "not_null:id", "--limit", "5"),
            ("diff", str(self.csv), str(self.csv), "--table-left", "users"),
            ("logs", str(self.csv), "--format", "csv"),
        )
        for arguments in cases:
            with self.subTest(command=arguments[0]):
                result, _ = self.invoke(*arguments, ok=False)
                self.assertEqual(result["error"]["code"], "invalid_arguments")

    def test_readonly_database_leaves_long_scans_unbounded(self):
        with patch("lib.source.deadline") as mocked:
            with readonly_database(self.database()) as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM users").fetchone()[0], 3)
        mocked.assert_not_called()

    def test_sqlite_profile_keeps_a_deadline_for_schema_counts(self):
        from lib.profile import sqlite_profile
        args = SimpleNamespace(table=None, limit=50, max_scan_rows=10, top_k=5, strict_privacy=False)
        with patch("lib.profile.deadline") as mocked:
            result = sqlite_profile(DataSource(self.database()), args)
        self.assertTrue(mocked.called)
        self.assertEqual(result["table_count"], 2)

    def test_sqlite_warning_is_handled_as_sql_error(self):
        with closing(sqlite3.connect(':memory:')) as connection:
            class WarningConnection:
                def set_authorizer(self, callback):
                    pass
                def set_progress_handler(self, *args):
                    pass
                def execute(self, sql, params=()):
                    raise sqlite3.Warning('You can only execute one statement at a time.')
            from lib.common import DataError
            with self.assertRaises(DataError) as ctx:
                execute_readonly(WarningConnection(), 'SELECT 1; SELECT 2', [], 10)
            self.assertEqual(ctx.exception.code, 'sql_error')

    def test_select_with_agg_requires_group_by(self):
        result, _ = self.invoke("query", self.csv, "--select", "team", "--agg", "count", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_query")
        self.assertIn("--group-by", result["error"]["message"])
        result, _ = self.invoke("query", self.csv, "--select", "team", "--group-by", "team", "--agg", "count",
                                "--order-by", "team:asc")
        self.assertEqual(result["rows"], [{"team": "A", "count": 2}, {"team": "B", "count": 2}])

    def test_load_memory_budget_includes_per_row_overhead(self):
        from lib.query import load_memory
        path = self.write("tiny.csv", "a\n1\n")
        # One integer cell costs 1 + 16 + 64 = 81 bytes; the 128-byte row overhead
        # pushes the total past a 100-byte budget only after the cells fit.
        with patch("lib.query.LOAD_BYTES", 100):
            with self.assertRaises(DataError) as error:
                load_memory(DataSource(path), 100)
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("64 MiB", error.exception.args[0])
        with patch("lib.query.LOAD_BYTES", 209):
            connection, schema, count = load_memory(DataSource(path), 100)
            connection.close()
        self.assertEqual(count, 1)
        self.assertEqual(schema["a"], "INTEGER")

    def test_load_memory_closes_connection_when_insert_fails(self):
        from lib.query import load_memory
        source = DataSource(self.csv)

        class FailingConnection:
            def __init__(self):
                self.closed = False
                self.statements = []

            def execute(self, sql, params=None):
                self.statements.append(sql)
                return SimpleNamespace()

            def executemany(self, sql, rows):
                raise sqlite3.OperationalError("disk I/O error")

            def commit(self):
                raise AssertionError("commit must not run after a failed insert")

            def close(self):
                self.closed = True

        connection = FailingConnection()
        with patch("lib.query.sqlite3.connect", return_value=connection):
            with self.assertRaises(sqlite3.OperationalError) as error:
                load_memory(source, 100)
        self.assertTrue(connection.closed)
        self.assertIn("disk I/O error", str(error.exception))
        self.assertTrue(any(sql.startswith("CREATE TABLE data") for sql in connection.statements))

    def test_numeric_text_filter_with_non_numeric_value(self):
        path = self.write("huge.csv", "id,v\n1,99999999999999999999\n2,7.5\n3,100.50\n")
        result, _ = self.invoke("query", path, "--where", "v=abc", "--select", "id")
        self.assertEqual(result["rows"], [])
        result, _ = self.invoke("query", path, "--where", "v!=abc", "--select", "id", "--order-by", "id:asc")
        self.assertEqual(result["rows"], [{"id": 1}, {"id": 2}, {"id": 3}])
        # Lexicographic TEXT order would keep ids 1 and 2; numeric order keeps 1 and 3.
        result, _ = self.invoke("query", path, "--where", "v>=25", "--select", "id", "--order-by", "id:asc")
        self.assertEqual(result["rows"], [{"id": 1}, {"id": 3}])

    def test_execute_readonly_rejects_oversized_sql_text(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            with self.assertRaises(DataError) as error:
                execute_readonly(connection, "SELECT 1 -- " + "x" * 70000, [], 10)
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("65536", error.exception.args[0])

    def test_execute_readonly_memory_limit_truncates_output(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            sql = ("WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 400) "
                   "SELECT n, zeroblob(50000) AS pad FROM c")
            result = execute_readonly(connection, sql, [], 1000, cell_chars=200000)
        self.assertTrue(result["memory_limited"])
        self.assertTrue(result["truncated"])
        self.assertTrue(result["output_truncated"])
        self.assertLess(len(result["rows"]), 400)
        self.assertGreater(len(result["rows"]), 0)
        self.assertEqual(len(result["rows"][0]["pad"]), 100000)

    def test_duckdb_tokenizer_handles_escapes_comments_and_quoted_identifiers(self):
        from lib.query import _sql_tokens, _validate_duckdb_sql

        def shape(sql):
            return [(token.kind, token.text) for token in _sql_tokens(sql)]

        self.assertEqual(shape("SELECT E'it\\'s' AS x"),
                         [("word", "SELECT"), ("string", ""), ("word", "AS"), ("word", "x")])
        self.assertEqual(shape("SELECT X'4142', B'1010', R'a''b' FROM data"),
                         [("word", "SELECT"), ("string", ""), ("punct", ","), ("string", ""),
                          ("punct", ","), ("string", ""), ("word", "FROM"), ("word", "data")])
        self.assertEqual(shape("SELECT 'unterminated"), [("word", "SELECT"), ("string", "")])
        self.assertEqual(shape("SELECT 1 -- comment without newline"), [("word", "SELECT"), ("punct", "1")])
        self.assertEqual(shape('SELECT "a""b", `c``d` FROM data'),
                         [("word", "SELECT"), ("quoted", 'a"b'), ("punct", ","), ("quoted", "c`d"),
                          ("word", "FROM"), ("word", "data")])
        self.assertEqual(shape("SELECT $1, $ FROM data"),
                         [("word", "SELECT"), ("punct", "$"), ("punct", "1"), ("punct", ","),
                          ("punct", "$"), ("word", "FROM"), ("word", "data")])
        for sql in ("SELECT E'it\\'s' AS x FROM data", "SELECT X'4142' AS h, B'1010' AS b FROM data",
                    "SELECT 1 -- trailing comment", "SELECT $1 FROM data", 'SELECT "a""b" FROM data'):
            with self.subTest(sql=sql):
                _validate_duckdb_sql(sql)

    def test_file_reference_detection_edge_cases(self):
        from lib.query import _looks_like_file_ref
        for name in ("", "   ", "data", "data_2"):
            with self.subTest(name=name):
                self.assertFalse(_looks_like_file_ref(name))
        for name in ("/etc/passwd", "dir\\file", "~/secret", "C:secret", "secret.csv", "data.parquet"):
            with self.subTest(name=name):
                self.assertTrue(_looks_like_file_ref(name))

    def test_duckdb_explain_verbose_and_nested_option_parens(self):
        from lib.query import _validate_duckdb_sql
        for sql in ("EXPLAIN VERBOSE SELECT * FROM data",
                    "EXPLAIN (FORMAT (json)) SELECT * FROM data",
                    "EXPLAIN (FORMAT json) SELECT * FROM data"):
            with self.subTest(sql=sql):
                _validate_duckdb_sql(sql)
        with self.assertRaises(DataError) as error:
            _validate_duckdb_sql("EXPLAIN (ANALYZE (SELECT 1)) SELECT * FROM data")
        self.assertEqual(error.exception.code, "unsafe_sql")

    def test_duckdb_sql_length_limit_is_enforced(self):
        from lib.query import _validate_duckdb_sql
        with self.assertRaises(DataError) as error:
            _validate_duckdb_sql("SELECT " + "x" * 70000)
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("65536", error.exception.args[0])
        _validate_duckdb_sql("SELECT " + "x" * 65500)

    def test_duckdb_read_options_cover_tsv_and_custom_delimiters(self):
        from lib.query import _duckdb_read_options
        tsv = self.write("plain.tsv", "id\tname\n1\ta\n")
        jsonl = self.write("plain.jsonl", '{"id": 1}\n')
        self.assertEqual(_duckdb_read_options(DataSource(tsv)), "header=true, delim='\\t'")
        self.assertEqual(_duckdb_read_options(DataSource(tsv, delimiter=",")), "header=true, delim=','")
        self.assertEqual(_duckdb_read_options(DataSource(self.csv)), "header=true")
        self.assertEqual(_duckdb_read_options(DataSource(self.csv, delimiter=";")), "header=true, delim=';'")
        self.assertEqual(_duckdb_read_options(DataSource(self.csv, delimiter="'")), "header=true, delim=''''")
        self.assertEqual(_duckdb_read_options(DataSource(jsonl)), "header=true")

    def test_duckdb_interrupt_failure_still_reports_timeout(self):
        from lib.query import _query_duckdb
        source = DataSource(self.csv)
        attempted = []

        class Cursor:
            description = [("n", None)]

            def fetchmany(self, n):
                return [(4,)]

            def close(self):
                pass

        class FakeConn:
            def execute(self, sql, params=None):
                if "LIMIT 0" in sql:
                    return SimpleNamespace(description=[("id", None), ("team", None)])
                if "CREATE VIEW" in sql or "PRAGMA" in sql or sql.startswith("SET"):
                    return SimpleNamespace(description=[])
                return Cursor()

            def interrupt(self):
                attempted.append(True)
                raise RuntimeError("connection already closed")

            def close(self):
                pass

        args = SimpleNamespace(table=None, sql="SELECT count(*) AS n FROM data", limit=10, cell_chars=200,
                               where=None, select=None, group_by=None, agg=None, order_by=None)
        with patch("lib.query.DUCKDB_TIMEOUT", .02), \
                patch("lib.query.threading.Timer", ImmediateTimer), \
                patch("lib.query.importlib.import_module",
                      return_value=SimpleNamespace(connect=lambda path: FakeConn())):
            with self.assertRaises(DataError) as error:
                _query_duckdb(source, args)
        self.assertEqual(error.exception.code, "query_timeout")
        self.assertIn("0.02-second", error.exception.args[0])
        self.assertTrue(attempted)

    def test_duckdb_execute_exception_after_timeout_reports_timeout(self):
        class FakeConn:
            def execute(self, sql, params=None):
                if "LIMIT 0" in sql:
                    return SimpleNamespace(description=[("id", None), ("team", None)])
                if "CREATE VIEW" in sql or "PRAGMA" in sql or sql.startswith("SET"):
                    return SimpleNamespace(description=[])
                raise RuntimeError("interrupted")

            def interrupt(self):
                pass

            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch("lib.query.DUCKDB_TIMEOUT", .02), \
                patch("lib.query.threading.Timer", ImmediateTimer), \
                patch("lib.query.importlib.import_module", return_value=fake):
            code, result, _ = self._run_main("query", str(self.csv), "--engine", "duckdb",
                                             "--sql", "SELECT * FROM data")
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "query_timeout")
        self.assertIn("0.02-second", result["error"]["message"])

    def test_duckdb_execute_limit_and_memory_guards(self):
        from lib.query import _duckdb_execute

        class LimitCursor:
            description = [("n", None)]
            def __init__(self):
                self.batches = [[(1,)], [(2,)], []]
            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []
            def close(self):
                pass

        class Conn:
            def __init__(self, cursor):
                self.cursor = cursor
            def execute(self, sql, params=None):
                return self.cursor
            def close(self):
                pass

        result = _duckdb_execute(Conn(LimitCursor()), "SELECT n FROM data", [],
                                 SimpleNamespace(limit=1, cell_chars=200))
        self.assertEqual(result["rows"], [{"n": 1}])
        self.assertTrue(result["truncated"])
        self.assertFalse(result["memory_limited"])
        self.assertFalse(result["output_truncated"])

        blob = b"\x00" * 500000
        class BigCursor:
            description = [("v", None)]
            def __init__(self):
                self.rows = [[(blob,)] for _ in range(20)]
            def fetchmany(self, n):
                return self.rows.pop(0) if self.rows else []
            def close(self):
                pass

        result = _duckdb_execute(Conn(BigCursor()), "SELECT v FROM data", [],
                                 SimpleNamespace(limit=100, cell_chars=2000000))
        self.assertTrue(result["memory_limited"])
        self.assertTrue(result["truncated"])
        self.assertTrue(result["output_truncated"])
        self.assertLess(len(result["rows"]), 20)
        self.assertGreater(len(result["rows"]), 0)
        self.assertEqual(len(result["rows"][0]["v"]), 1000000)

    def test_duckdb_single_jsonl_and_json_views(self):
        from lib.query import _query_duckdb

        def run(path):
            statements = []

            class Cursor:
                description = [("n", None)]
                def __init__(self):
                    self.batches = [[(1,)], []]
                def fetchmany(self, n):
                    return self.batches.pop(0) if self.batches else []
                def close(self):
                    pass

            class FakeConn:
                def execute(self, sql, params=None):
                    statements.append(sql)
                    if "LIMIT 0" in sql:
                        return SimpleNamespace(description=[("n", None)])
                    if sql.startswith("CREATE VIEW") or sql.startswith("PRAGMA") or sql.startswith("SET"):
                        return SimpleNamespace(description=[])
                    return Cursor()
                def close(self):
                    pass

            args = SimpleNamespace(table=None, sql="SELECT count(*) AS n FROM data", limit=10, cell_chars=200,
                                   where=None, select=None, group_by=None, agg=None, order_by=None)
            with patch("lib.query.importlib.import_module",
                       return_value=SimpleNamespace(connect=lambda p: FakeConn())):
                result = _query_duckdb(DataSource(path), args)
            return result, statements

        jsonl = self.write("rows.jsonl", '{"id": 1}\n{"id": 2}\n')
        result, statements = run(jsonl)
        self.assertEqual(result["rows"], [{"n": 1}])
        self.assertTrue(any(sql.startswith("CREATE VIEW data AS SELECT * FROM read_json_auto(")
                            and "format='newline_delimited'" in sql for sql in statements))

        document = self.write("rows.json", '[{"id": 1}]')
        result, statements = run(document)
        self.assertEqual(result["rows"], [{"n": 1}])
        self.assertTrue(any(sql.startswith("CREATE VIEW data AS SELECT * FROM read_json_auto(")
                            and "format='auto'" in sql for sql in statements))

    def test_duckdb_rejects_xlsx_input_and_missing_sqlite_extension(self):
        from lib.query import _query_duckdb
        from test_formats import xlsx_bytes

        class Conn:
            def __init__(self, fail_load=False):
                self.fail_load = fail_load
                self.statements = []
            def execute(self, sql, params=None):
                self.statements.append(sql)
                if self.fail_load and sql.startswith("LOAD"):
                    raise RuntimeError('Extension "sqlite" not found')
                return SimpleNamespace(description=[])
            def close(self):
                pass

        args = SimpleNamespace(table=None, sql="SELECT count(*) AS n FROM data", limit=10, cell_chars=200,
                               where=None, select=None, group_by=None, agg=None, order_by=None)
        sheet = '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c></row>'
        book = self.write("book.xlsx", xlsx_bytes((("S", sheet),)))
        with patch("lib.query.importlib.import_module",
                   return_value=SimpleNamespace(connect=lambda path: Conn())):
            with self.assertRaises(DataError) as error:
                _query_duckdb(DataSource(book), args)
        self.assertEqual(error.exception.code, "unsupported_operation")
        self.assertIn("DuckDB engine supports CSV/TSV/JSONL/JSON/SQLite/Parquet inputs.", error.exception.args[0])

        database = self.database()
        sqlite_args = SimpleNamespace(table="users", sql="SELECT count(*) AS n FROM data", limit=10, cell_chars=200,
                                      where=None, select=None, group_by=None, agg=None, order_by=None)
        with patch("lib.query.importlib.import_module",
                   return_value=SimpleNamespace(connect=lambda path: Conn(fail_load=True))):
            with self.assertRaises(DataError) as error:
                _query_duckdb(DataSource(database), sqlite_args)
        self.assertEqual(error.exception.code, "optional_dependency_missing")
        self.assertIn("DuckDB sqlite extension is not installed locally", error.exception.args[0])
        self.assertIn("--engine sqlite", error.exception.args[0])

    def test_duckdb_multi_encoding_and_json_view(self):
        gb = self.write("gb.csv", "id,name\n1,中文\n", "gb18030")
        result, _ = self.invoke("query", self.csv, "--also", gb, "--engine", "duckdb", "--sql", "SELECT 1 AS n",
                                ok=False)
        self.assertEqual(result["error"]["code"], "encoding_error")
        self.assertIn("DuckDB CSV reader requires UTF-8", result["error"]["message"])

        extra = self.write("extra.json", '[{"id": 1}]')
        statements = []

        class Cursor:
            description = [("n", None)]
            def __init__(self):
                self.batches = [[(1,)], []]
            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []
            def close(self):
                pass

        class FakeConn:
            def execute(self, sql, params=None):
                statements.append(sql)
                if "LIMIT 0" in sql:
                    return SimpleNamespace(description=[("id", None)])
                if sql.startswith("CREATE VIEW") or sql.startswith("PRAGMA") or sql.startswith("SET"):
                    return SimpleNamespace(description=[])
                return Cursor()
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch("lib.query.importlib.import_module", return_value=fake):
            code, result, _ = self._run_main("query", str(self.csv), "--also", str(extra), "--engine", "duckdb",
                                             "--sql", "SELECT count(*) AS n FROM data JOIN data_2 USING (id)")
        self.assertEqual(code, 0)
        self.assertEqual(result["rows"], [{"n": 1}])
        self.assertTrue(any(sql.startswith("CREATE VIEW data_2 AS SELECT * FROM read_json_auto(")
                            and "format='auto'" in sql for sql in statements))

    def test_duckdb_multi_primary_sqlite_without_table_uses_no_view(self):
        from lib.query import _query_duckdb_multi
        database = self.database()
        statements = []

        class Cursor:
            description = [("n", None)]
            def __init__(self):
                self.batches = [[(1,)], []]
            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []
            def close(self):
                pass

        class FakeConn:
            def execute(self, sql, params=None):
                statements.append(sql)
                if "LIMIT 0" in sql:
                    return SimpleNamespace(description=[("id", None)])
                if (sql.startswith("CREATE VIEW") or sql.startswith("PRAGMA") or sql.startswith("SET")
                        or sql.startswith("LOAD") or sql.startswith("ATTACH")):
                    return SimpleNamespace(description=[])
                return Cursor()
            def close(self):
                pass

        args = SimpleNamespace(table=None, sql="SELECT count(*) AS n FROM data_2", limit=10, cell_chars=200,
                               where=None, select=None, group_by=None, agg=None, order_by=None)
        sources = [DataSource(database), DataSource(self.csv)]
        with patch("lib.query.importlib.import_module",
                   return_value=SimpleNamespace(connect=lambda path: FakeConn())):
            result = _query_duckdb_multi(sources, ["data", "data_2"], args)
        self.assertEqual(result["rows"], [{"n": 1}])
        self.assertIsNone(sources[0].table)
        self.assertTrue(any(sql.startswith("ATTACH") and " AS srcdb " in sql for sql in statements))
        self.assertFalse(any(sql.startswith("CREATE VIEW data ") for sql in statements))

    def test_duckdb_multi_secondary_sqlite_table_and_extension_errors(self):
        from lib.query import _query_duckdb_multi
        two = self.directory / "two.sqlite"
        with closing(sqlite3.connect(two)) as connection, connection:
            connection.execute("CREATE TABLE a(x)")
            connection.execute("CREATE TABLE b(y)")
        one = self.directory / "one.sqlite"
        with closing(sqlite3.connect(one)) as connection, connection:
            connection.execute("CREATE TABLE a(x)")
        args = SimpleNamespace(table=None, sql="SELECT 1 AS n FROM data", limit=10, cell_chars=200,
                               where=None, select=None, group_by=None, agg=None, order_by=None)

        class FakeConn:
            def __init__(self, fail_load=False):
                self.fail_load = fail_load
                self.statements = []
            def execute(self, sql, params=None):
                self.statements.append(sql)
                if self.fail_load and sql.startswith("LOAD"):
                    raise RuntimeError('Extension "sqlite" not found')
                return SimpleNamespace(description=[])
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch("lib.query.importlib.import_module", return_value=fake):
            with self.assertRaises(DataError) as error:
                _query_duckdb_multi([DataSource(self.csv), DataSource(two)], ["data", "data_2"], args)
        self.assertEqual(error.exception.code, "table_required")
        self.assertIn("Secondary SQLite input data_2 has multiple tables/views", error.exception.args[0])
        self.assertIn("--table applies only to the primary input", error.exception.args[0])

        failing = FakeConn(fail_load=True)
        with patch("lib.query.importlib.import_module",
                   return_value=SimpleNamespace(connect=lambda path: failing)):
            with self.assertRaises(DataError) as error:
                _query_duckdb_multi([DataSource(self.csv), DataSource(one)], ["data", "data_2"], args)
        self.assertEqual(error.exception.code, "optional_dependency_missing")
        self.assertIn("DuckDB sqlite extension is not installed locally", error.exception.args[0])

    def test_duckdb_multi_secondary_sqlite_without_tables_names_the_mount(self):
        from lib.query import _query_duckdb_multi
        empty = self.directory / "empty.sqlite"
        with closing(sqlite3.connect(empty)):
            pass
        args = SimpleNamespace(table=None, sql="SELECT 1 AS n FROM data", limit=10, cell_chars=200,
                               where=None, select=None, group_by=None, agg=None, order_by=None)

        class FakeConn:
            def execute(self, sql, params=None):
                return SimpleNamespace(description=[])
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch("lib.query.importlib.import_module", return_value=fake):
            with self.assertRaises(DataError) as error:
                _query_duckdb_multi([DataSource(self.csv), DataSource(empty)], ["data", "data_2"], args)
        self.assertEqual(error.exception.code, "table_required")
        self.assertIn("Secondary SQLite input data_2 has no tables/views", error.exception.args[0])
        self.assertIn("--table applies only to the primary input", error.exception.args[0])

    def test_duckdb_multi_primary_unknown_table_is_reported(self):
        class FakeConn:
            def execute(self, sql, params=None):
                return SimpleNamespace(description=[])
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch("lib.query.importlib.import_module", return_value=fake):
            code, result, _ = self._run_main("query", str(self.database()), "--also", str(self.csv),
                                             "--engine", "duckdb", "--table", "missing", "--sql", "SELECT 1 AS n")
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "unknown_table")
        self.assertIn("Table/view does not exist: missing", result["error"]["message"])

    def test_duckdb_multi_view_error_becomes_structured_sql_error(self):
        extra = self.write("extra.csv", "id,v\n1,x\n")

        class FakeConn:
            def execute(self, sql, params=None):
                if sql.startswith("CREATE VIEW data_2"):
                    raise RuntimeError("Catalog Error: duplicate view")
                return SimpleNamespace(description=[])
            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: FakeConn())
        with patch("lib.query.importlib.import_module", return_value=fake):
            code, result, _ = self._run_main("query", str(self.csv), "--also", str(extra), "--engine", "duckdb",
                                             "--sql", "SELECT 1 AS n FROM data")
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "sql_error")
        self.assertIn("Catalog Error: duplicate view", result["error"]["message"])

    def test_parquet_with_sqlite_engine_reports_missing_duckdb(self):
        parquet = self.write("data.parquet", "not-a-real-parquet")
        result, _ = self.invoke("query", parquet, "--engine", "sqlite", "--sql", "SELECT 1 AS n", ok=False)
        self.assertEqual(result["error"]["code"], "optional_dependency_missing")
        self.assertIn("Parquet queries require --engine duckdb", result["error"]["message"])
        result, _ = self.invoke("query", self.csv, "--also", parquet, "--engine", "sqlite",
                                "--sql", "SELECT 1 AS n", ok=False)
        self.assertEqual(result["error"]["code"], "optional_dependency_missing")
        self.assertIn("Parquet queries require --engine duckdb", result["error"]["message"])

    def test_query_direct_rejects_unknown_table_for_file_input(self):
        args = SimpleNamespace(sql="SELECT 1", where=None, select=None, group_by=None, agg=None, order_by=None,
                               also=None, engine="auto", table="other", max_load_rows=100, limit=10, cell_chars=200)
        with self.assertRaises(DataError) as error:
            run_query(DataSource(self.csv), args)
        self.assertEqual(error.exception.code, "unknown_table")
        self.assertIn("File inputs are loaded into the table named data.", error.exception.args[0])


class TestCommonHelpers(CliCase):
    def test_value_digest_normalizes_bytes_and_non_finite_floats(self):
        from lib.common import value_digest
        self.assertEqual(value_digest(b"\x01\x02"), value_digest({"bytes": "0102"}))
        self.assertNotEqual(value_digest(b"\x01\x02"), value_digest("0102"))
        self.assertEqual(value_digest(float("nan")), value_digest(None))
        self.assertEqual(value_digest(float("inf")), value_digest(None))
        self.assertNotEqual(value_digest(float("-inf")), value_digest(0))
        self.assertEqual(len(value_digest(b"\xff", hash_key=b"k" * 16)), 16)

    def test_value_shape_handles_none_and_whitespace(self):
        from lib.common import value_shape
        self.assertEqual(value_shape(None), "")
        self.assertEqual(value_shape(" \t\n"), "")
        self.assertEqual(value_shape(12345), "99999")

    def test_timestamp_parses_offsets_and_rejects_invalid_values(self):
        from lib.common import timestamp
        self.assertIsNone(timestamp(123))
        self.assertIsNone(timestamp(None))
        self.assertIsNone(timestamp("01/Foo/2026:00:00:00 +0000"))
        self.assertEqual(timestamp("2026-01-02T03:04:05+0530"), "2026-01-01T21:34:05Z")
        self.assertEqual(timestamp("2026-01-02 03:04:05-0500"), "2026-01-02T08:04:05Z")
        self.assertIsNone(timestamp("2026-13-45"))
        self.assertIsNone(timestamp("2026-02-30T00:00:00Z"))

    def test_typed_json_bytes_non_finite_numbers_and_long_digits(self):
        from lib.common import typed
        self.assertEqual(typed({"a": [1, 2]}), ("string", '{"a":[1,2]}'))
        self.assertEqual(typed([1, "x"]), ("string", '[1,"x"]'))
        self.assertEqual(typed(b"\x01\xff"), ("string", "01ff"))
        self.assertEqual(typed(float("inf")), ("null", None))
        self.assertEqual(typed(float("nan")), ("null", None))
        huge = 10 ** 400
        self.assertEqual(typed(huge), ("string", str(huge)))
        digits = "9" * 309
        self.assertEqual(typed(digits), ("string", digits))
        self.assertEqual(typed("9223372036854775808"), ("int", 9223372036854775808))

    def test_sanitize_marks_tuples_and_non_finite_floats_as_changed(self):
        from lib.common import sanitize
        changed = []
        self.assertEqual(sanitize((1, "a"), 10, changed=changed), [1, "a"])
        self.assertEqual(changed, [True])
        changed = []
        self.assertEqual(sanitize({"v": float("nan"), "w": float("inf")}, 10, changed=changed),
                         {"v": None, "w": None})
        self.assertEqual(changed, [True, True])
        self.assertIsNone(sanitize(float("-inf"), 10))
        self.assertIsNone(sanitize(float("nan"), 10))

    def test_json_default_serializes_temporal_and_fallback_values(self):
        from lib.common import _json_default
        self.assertEqual(_json_default(datetime.datetime(2026, 1, 2, 3, 4, 5)), "2026-01-02T03:04:05")
        self.assertEqual(_json_default(datetime.date(2026, 1, 2)), "2026-01-02")
        self.assertEqual(_json_default(datetime.time(3, 4, 5)), "03:04:05")

        class Custom:
            def __str__(self):
                return "custom-value"

        self.assertEqual(_json_default(Custom()), "custom-value")

    def test_render_fallback_drops_message_halved_to_empty(self):
        from lib.common import render
        text = render({"ok": False, "error": {"code": "bad", "message": "x"}}, 10)
        result = json.loads(text)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], {"code": "bad"})
        self.assertTrue(result["output_truncated"])
        self.assertIn("--max-chars", result["message"])
