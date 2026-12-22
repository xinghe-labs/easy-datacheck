"""Real DuckDB integration checks; discovered by unittest and skipped when duckdb is absent.

Install the optional package and run them directly (or as part of the full
suite) with::

    python -B -m unittest discover -s tests -p "test_duckdb_integration.py"

The SQLite-attach checks also need the DuckDB ``sqlite`` extension available
locally (``duckdb.connect().execute("LOAD sqlite")``); they skip otherwise.
"""
import gzip
import shutil
import sqlite3
import unittest
from contextlib import closing

from support import CliCase

try:
    import duckdb
except Exception:  # optional dependency: absent means the whole module skips
    duckdb = None


def parquet(path, rows):
    """Materialize real Parquet with DuckDB so readers are exercised for real."""
    connection = duckdb.connect(":memory:")
    try:
        connection.execute("CREATE TABLE data (id INTEGER, team VARCHAR, amount DOUBLE)")
        values = ", ".join("(" + str(int(identifier)) + ", '" + str(team) + "', " + repr(float(amount)) + ")" for identifier, team, amount in rows)
        connection.execute("INSERT INTO data VALUES " + values)
        connection.execute("COPY data TO '" + str(path).replace("'", "''") + "' (FORMAT PARQUET)")
    finally:
        connection.close()


def sqlite_extension_ready():
    if duckdb is None:
        return False
    connection = None
    try:
        connection = duckdb.connect(":memory:")
        # Probe local availability only; never install extensions from tests.
        connection.execute("SET autoinstall_known_extensions=false")
        connection.execute("SET autoload_known_extensions=false")
        connection.execute("LOAD sqlite")
        return True
    except Exception:
        return False
    finally:
        if connection is not None:
            connection.close()


SQLITE_EXTENSION = sqlite_extension_ready()


@unittest.skipUnless(duckdb is not None, "optional package duckdb is not installed")
class TestDuckDbIntegration(CliCase):
    def invoke(self, *arguments, **kwargs):
        # Real DuckDB imports and extension loads are slow on loaded Windows runners.
        kwargs.setdefault("timeout", 60)
        return super().invoke(*arguments, **kwargs)

    def setUp(self):
        super().setUp()
        self.left = self.directory / "left.parquet"
        parquet(self.left, [(1, "A", 10.0), (2, "A", 20.0), (3, "B", 30.0), (4, "B", 40.0)])
        self.right = self.directory / "right.parquet"
        parquet(self.right, [(1, "A", 10.0), (2, "A", 25.0), (3, "B", 30.0), (5, "C", 50.0)])

    def gz_copy(self, source, name):
        target = self.directory / name
        with open(source, "rb") as reader, gzip.open(target, "wb") as writer:
            shutil.copyfileobj(reader, writer)
        return target

    def test_doctor_reports_duckdb_available(self):
        result, _ = self.invoke("doctor", "--json")
        self.assertTrue(result["optional_accelerators"]["duckdb"]["available"])

    def test_parquet_queries_across_auto_and_duckdb_engines(self):
        result, _ = self.invoke("query", self.left, "--agg", "count")
        self.assertEqual(result["engine_used"], "duckdb")
        self.assertEqual(result["rows"], [{"count": 4}])
        result, _ = self.invoke("query", self.left, "--engine", "duckdb", "--agg", "count")
        self.assertEqual(result["engine_used"], "duckdb")
        self.assertEqual(result["rows"], [{"count": 4}])

    def test_parquet_count_distinct_and_contains_filter(self):
        result, _ = self.invoke("query", self.left, "--engine", "duckdb", "--agg", "count_distinct:team")
        self.assertEqual(result["rows"], [{"count_distinct_team": 2}])
        result, _ = self.invoke("query", self.left, "--engine", "duckdb", "--where", "team~a", "--select", "id",
                                "--order-by", "id:asc")
        self.assertEqual(result["rows"], [{"id": 1}, {"id": 2}])

    def test_parquet_profile_sample_and_diff(self):
        result, _ = self.invoke("profile", self.left)
        self.assertEqual(result["format"], "parquet")
        self.assertEqual(result["scanned_rows"], 4)
        names = [column["name"] for column in result["columns"]]
        self.assertEqual(names, ["id", "team", "amount"])
        result, _ = self.invoke("sample", self.left, "--mode", "head", "--n", "2")
        self.assertEqual(result["format"], "parquet")
        self.assertEqual(len(result["rows"]), 2)
        result, _ = self.invoke("diff", self.left, self.right, "--key", "id")
        self.assertEqual(result["row_count_delta"], 0)
        self.assertEqual(result["keys_added_count"], 1)
        self.assertEqual(result["keys_removed_count"], 1)
        self.assertEqual(result["rows_changed_count"], 1)
        self.assertEqual(result["rows_changed"][0]["key"], 2)

    def test_parquet_supports_literal_key_checks(self):
        result, _ = self.invoke("check", self.left, "--rule", "unique_raw:id", "--require-complete")
        self.assertEqual(result["scanned_rows"], 4)
        self.assertTrue(result["passed"])
        self.assertTrue(result["coverage_complete"])

    def test_real_duckdb_error_becomes_clean_sql_error(self):
        result, run = self.invoke("query", self.left, "--engine", "duckdb", "--sql", "SELECT * FRM data", ok=False)
        self.assertEqual(run.returncode, 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "sql_error")
        self.assertTrue(result["error"]["message"])
        self.assertNotIn("Traceback", result["error"]["message"])
        self.assertNotIn("Traceback", run.stdout)

    def test_duplicate_column_names_and_temporal_values_serialize(self):
        result, _ = self.invoke(
            "query", self.left, "--engine", "duckdb", "--sql",
            "SELECT 1 AS x, 2 AS x, DATE '2026-01-02' AS day, DECIMAL '1.50' AS amount, INTERVAL 1 DAY AS elapsed")
        self.assertEqual(result["column_names"], ["x", "x_2", "day", "amount", "elapsed"])
        self.assertEqual(result["rows"], [{"x": 1, "x_2": 2, "day": "2026-01-02", "amount": "1.500",
                                           "elapsed": "1 day, 0:00:00"}])
        self.assertFalse(result["output_truncated"])

    def test_sql_guard_blocks_file_reads_but_allows_read_functions(self):
        self.write("secret.csv", "ssn\n123-45-6789\n")
        for sql in ("SELECT * FROM 'secret.csv'",
                    "SELECT * FROM data JOIN 'secret.csv' s ON 1 = 1",
                    "SELECT * FROM data, 'secret.csv' s",
                    "SELECT '--' AS x, s.ssn FROM 'secret.csv' s",
                    "SELECT * FROM /* /* ' */ */ 'secret.csv'",
                    'SELECT * FROM "secret.csv"',
                    "SELECT * FROM `secret.csv`",
                    "SELECT * FROM `read_csv`('secret.csv')",
                    "SELECT * FROM `query`('SELECT 1')",
                    "SELECT * FROM data, (FROM 'secret.csv')",
                    "SELECT * FROM (TABLE 'secret.csv') x",
                    "SELECT * FROM data, (SUMMARIZE 'secret.csv')",
                    "SELECT * FROM (PIVOT 'secret.csv' ON ssn) x",
                    "SELECT * FROM (DESCRIBE 'secret.csv') x",
                    "SELECT * FROM read_csv_auto('secret.csv')",
                    'SELECT * FROM "read_csv"(\'secret.csv\')',
                    "SELECT * FROM parquet_full_metadata('secret.csv')",
                    "SELECT * FROM json_execute_serialized_sql(json_serialize_sql('SELECT * FROM read_csv_auto(''secret.csv'')'))",
                    "SELECT * FROM query('SELECT 1')",
                    "EXPLAIN ANALYZE CALL pragma_version()",
                    "EXPLAIN ANALYZE LOAD sqlite"):
            with self.subTest(sql=sql):
                result, run = self.invoke("query", self.left, "--engine", "duckdb", "--sql", sql, ok=False)
                self.assertEqual(result["error"]["code"], "unsafe_sql")
                self.assertNotIn("123-45-6789", run.stdout)
        result, _ = self.invoke("query", self.left, "--engine", "duckdb",
                                "--sql", "SELECT replace(team, 'A', 'Z') AS t FROM data ORDER BY id LIMIT 1")
        self.assertEqual(result["rows"], [{"t": "Z"}])
        result, _ = self.invoke("query", self.left, "--engine", "duckdb",
                                "--sql", "SELECT trim('x' FROM team) AS t FROM data ORDER BY id LIMIT 1")
        self.assertEqual(result["rows"], [{"t": "A"}])
        result, _ = self.invoke("query", self.left, "--engine", "duckdb",
                                "--sql", "SELECT * FROM /* /* nested */ still comment */ data ORDER BY id LIMIT 1")
        self.assertEqual(result["rows"], [{"id": 1, "team": "A", "amount": 10.0}])
        result, _ = self.invoke("query", self.left, "--engine", "duckdb", "--sql", "EXPLAIN SELECT * FROM data")
        self.assertTrue(result["ok"])

    def test_duckdb_filesystem_lock_blocks_unlisted_files(self):
        self.write("secret", "ssn\n999-99-9999\n")
        result, run = self.invoke("query", self.left, "--engine", "duckdb",
                                  "--sql", 'SELECT * FROM "secret"', ok=False)
        self.assertEqual(run.returncode, 2)
        self.assertNotIn("999-99-9999", run.stdout)
        self.assertIn(result["error"]["code"], ("sql_error", "unsafe_sql"))
        result, run = self.invoke("query", self.left, "--engine", "duckdb",
                                  "--sql", "SELECT * FROM 'secret'", ok=False)
        self.assertEqual(result["error"]["code"], "unsafe_sql")
        result, _ = self.invoke("query", self.left, "--also", self.right, "--engine", "duckdb",
                                "--sql", "SELECT count(*) AS n FROM data JOIN data_2 ON data.id = data_2.id")
        self.assertEqual(result["rows"], [{"n": 3}])

    def test_duplicate_csv_headers_match_sqlite_names(self):
        path = self.write("dup3.csv", "a,a,a\n1,2,3\n")
        duck, _ = self.invoke("query", path, "--engine", "duckdb")
        sqlite, _ = self.invoke("query", path)
        self.assertEqual(duck["column_names"], ["a", "a_2", "a_3"])
        self.assertEqual(sqlite["column_names"], ["a", "a_2", "a_3"])
        self.assertEqual(duck["rows"], sqlite["rows"])
        self.assertIn("Empty/duplicate CSV headers were assigned unique names.", duck["warnings"])

    @unittest.skipUnless(SQLITE_EXTENSION, "duckdb sqlite extension is not available locally")
    def test_sqlite_multi_table_raw_sql_without_table(self):
        database = self.directory / "two.sqlite"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE t(a INTEGER)")
            connection.execute("INSERT INTO t VALUES (1)")
            connection.execute("CREATE TABLE u(b INTEGER)")
            connection.execute("INSERT INTO u VALUES (2)")
        result, _ = self.invoke("query", database, "--engine", "duckdb", "--sql",
                                "SELECT t.a, u.b FROM srcdb.t t, srcdb.u u")
        self.assertEqual(result["rows"], [{"a": 1, "b": 2}])
        result, _ = self.invoke("query", database, "--engine", "duckdb", "--table", "t",
                                "--sql", "SELECT * FROM data")
        self.assertEqual(result["rows"], [{"a": 1}])
        result, _ = self.invoke("query", database, "--engine", "duckdb", "--sql", "SELECT * FROM data", ok=False)
        self.assertEqual(result["error"]["code"], "sql_error")
        result, _ = self.invoke("query", database, "--engine", "duckdb", "--agg", "count", ok=False)
        self.assertEqual(result["error"]["code"], "table_required")

    def test_parquet_gz_profile_query_sample_and_diff(self):
        compressed_left = self.gz_copy(self.left, "left.parquet.gz")
        compressed_right = self.gz_copy(self.right, "right.parquet.gz")
        result, _ = self.invoke("profile", compressed_left)
        self.assertEqual(result["format"], "parquet")
        self.assertEqual(result["scanned_rows"], 4)
        result, _ = self.invoke("query", compressed_left, "--agg", "count")
        self.assertEqual(result["rows"], [{"count": 4}])
        result, _ = self.invoke("sample", compressed_left, "--n", "2")
        self.assertEqual(len(result["rows"]), 2)
        result, _ = self.invoke("diff", compressed_left, compressed_right, "--key", "id")
        self.assertEqual(result["rows_changed_count"], 1)
        self.assertEqual(list(self.directory.glob("easy-datacheck-*")), [])

    def test_duckdb_convenience_huge_integers_and_table_alias(self):
        path = self.write("huge.csv", "id,v\n1,99999999999999999999\n2,10\n3,9223372036854775809\n4,5\n")
        result, _ = self.invoke("query", path, "--engine", "duckdb", "--where", "v>=9",
                                "--select", "id", "--order-by", "v:asc")
        self.assertEqual(result["rows"], [{"id": 2}, {"id": 3}, {"id": 1}])
        result, _ = self.invoke("query", path, "--engine", "duckdb", "--table", "data", "--agg", "count")
        self.assertEqual(result["rows"], [{"count": 4}])
        result, _ = self.invoke("query", path, "--engine", "duckdb", "--table", "other", "--agg", "count", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_arguments")

    @unittest.skipUnless(SQLITE_EXTENSION, "duckdb sqlite extension is not available locally")
    def test_sqlite_gz_attach_and_also_clean_up_snapshots(self):
        database = self.directory / "single.sqlite"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE users(id INTEGER, name TEXT)")
            connection.execute("INSERT INTO users VALUES (1, 'a'), (2, 'b')")
        compressed = self.gz_copy(database, "single.sqlite.gz")
        result, _ = self.invoke("query", compressed, "--engine", "duckdb", "--sql", "SELECT count(*) AS n FROM data")
        self.assertEqual(result["rows"], [{"n": 2}])
        self.assertEqual(list(self.directory.glob("easy-datacheck-*")), [])
        result, _ = self.invoke("query", self.left, "--also", compressed, "--engine", "duckdb",
                                "--sql", "SELECT d.id, s.name FROM data d JOIN data_2 s ON s.id = d.id ORDER BY d.id")
        self.assertEqual(result["rows"], [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])
        self.assertEqual(list(self.directory.glob("easy-datacheck-*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
