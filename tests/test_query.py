import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from support import CliCase
from lib.common import DataError
from lib.query import execute_readonly, query as run_query
from lib.source import DataSource, readonly_database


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
                if 'CREATE VIEW' in sql or 'PRAGMA' in sql or sql.startswith('LOAD'):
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
