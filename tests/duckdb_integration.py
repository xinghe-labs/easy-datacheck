"""Real DuckDB integration checks; run only where the optional package exists.

This module deliberately avoids the ``test_`` prefix so offline
``unittest discover -s tests`` stays zero-skip when ``duckdb`` is absent.
Run it directly after installing duckdb::

    python -B tests/duckdb_integration.py
"""
import unittest
from pathlib import Path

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


@unittest.skipUnless(duckdb is not None, "optional package duckdb is not installed")
class TestDuckDbIntegration(CliCase):
    def setUp(self):
        super().setUp()
        self.left = self.directory / "left.parquet"
        parquet(self.left, [(1, "A", 10.0), (2, "A", 20.0), (3, "B", 30.0), (4, "B", 40.0)])
        self.right = self.directory / "right.parquet"
        parquet(self.right, [(1, "A", 10.0), (2, "A", 25.0), (3, "B", 30.0), (5, "C", 50.0)])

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
