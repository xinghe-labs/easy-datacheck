from support import CliCase
import math

from lib.profile import ColumnStats, DISTINCT_CAP, NUMERIC_SAMPLE


class TestProfile(CliCase):
    def test_types_nulls_numeric_statistics_and_anomalies(self):
        path = self.write("types.csv", "integer,decimal,flag,date,empty,mixed\n1,1.5,true,2026-01-01,,1\n2,2,false,2026-01-02,null,no\n3,3.5,true,2026-01-03,,\n")
        result, _ = self.invoke("profile", path, "--top-k", "2")
        columns = {column["name"]: column for column in result["columns"]}
        self.assertEqual([columns[name]["type"] for name in result["column_names"]],
                         ["int", "float", "bool", "datetime", "null", "mixed"])
        self.assertEqual(columns["empty"]["null_count"], 3)
        self.assertEqual(columns["empty"]["null_rate"], 1)
        self.assertIn("high_null_rate", columns["empty"]["anomalies"])
        self.assertIn("mixed_types", columns["mixed"]["anomalies"])
        number = columns["integer"]["numeric"]
        self.assertEqual([number[key] for key in ("min", "max", "mean", "median", "p95")], [1, 3, 2, 2, 3])
        self.assertFalse(number["quantiles_approximate"])
        self.assertEqual(columns["flag"]["top_values"][0]["count"], 2)

    def test_uniqueness_duplicates_quantiles_and_stddev(self):
        path = self.write("stats.csv", "id,dup\n1,a\n2,a\n3,b\n4,b\n")
        result, _ = self.invoke("profile", path)
        columns = {column["name"]: column for column in result["columns"]}
        self.assertTrue(columns["id"]["is_unique"])
        self.assertEqual(columns["id"]["duplicate_count"], 0)
        self.assertFalse(columns["dup"]["is_unique"])
        self.assertEqual(columns["dup"]["duplicate_count"], 2)
        numeric = columns["id"]["numeric"]
        self.assertAlmostEqual(numeric["stddev"], math.sqrt(1.25))
        self.assertEqual([numeric[key] for key in ("p25", "p75", "p99")], [1, 3, 4])

    def test_uniqueness_is_unknown_for_all_null_columns(self):
        result, _ = self.invoke("profile", self.write("nulls.csv", "empty\nnull\nn/a\n"))
        column = result["columns"][0]
        self.assertIsNone(column["is_unique"])
        self.assertEqual(column["duplicate_count"], 0)

    def test_string_length_and_new_anomalies(self):
        path = self.write("anomalies.csv", "constant,code,padded,text\nx,00123,  spaced  ,ab\nx,00456,plain,abcd\n")
        result, _ = self.invoke("profile", path)
        columns = {column["name"]: column for column in result["columns"]}
        self.assertIn("constant_value", columns["constant"]["anomalies"])
        self.assertIn("leading_zero_numeric", columns["code"]["anomalies"])
        self.assertIn("leading_trailing_whitespace", columns["padded"]["anomalies"])
        self.assertNotIn("leading_trailing_whitespace", columns["text"]["anomalies"])
        self.assertEqual(columns["padded"]["string_length"], {"min": 5, "max": 10})
        self.assertEqual(columns["text"]["string_length"], {"min": 2, "max": 4})

    def test_secret_string_length_is_redacted(self):
        path = self.write("secret.csv", "password,note\n  hidden  ,visible\n")
        result, run = self.invoke("profile", path)
        columns = {column["name"]: column for column in result["columns"]}
        self.assertEqual(columns["password"]["string_length"], {"redacted": True})
        self.assertEqual(columns["note"]["string_length"], {"min": 7, "max": 7})
        self.assertNotIn("hidden", run.stdout)

    def test_secret_columns_report_anomalies_without_exposing_values(self):
        path = self.write("secret-anomalies.csv", "password,token\n00123,abc\n  x  ,abc\n")
        result, run = self.invoke("profile", path)
        columns = {column["name"]: column for column in result["columns"]}
        self.assertIn("leading_zero_numeric", columns["password"]["anomalies"])
        self.assertIn("leading_trailing_whitespace", columns["password"]["anomalies"])
        self.assertEqual(columns["password"]["string_length"], {"redacted": True})
        self.assertIn("constant_value", columns["token"]["anomalies"])
        self.assertEqual(columns["token"]["string_length"], {"redacted": True})
        self.assertNotIn("00123", run.stdout)
        self.assertNotIn("abc", run.stdout)

    def test_sparse_json_missing_columns_are_null(self):
        result, _ = self.invoke("profile", self.write("sparse.json", '[{"a":1},{"b":2},{"a":null}]'))
        columns = {column["name"]: column for column in result["columns"]}
        self.assertEqual(columns["a"]["null_count"], 2)
        self.assertEqual(columns["b"]["null_count"], 2)

    def test_scan_lookahead_does_not_add_unscanned_json_columns(self):
        path = self.write("scan.json", '[{"a":1},{"unscanned":2}]')
        result, _ = self.invoke("profile", path, "--max-scan-rows", "1")
        self.assertEqual(result["column_names"], ["a"])

    def test_sensitive_profile_columns_do_not_expose_frequent_values(self):
        path = self.write("private.csv", "password,api_key\n123456789,supersecretkey\n")
        result, run = self.invoke("profile", path)
        self.assertNotIn("123456789", run.stdout)
        self.assertNotIn("supersecretkey", run.stdout)
        self.assertEqual(result["columns"][0]["numeric"], {"count": 1, "redacted": True})

    def test_scan_limit_and_exact_boundary(self):
        path = self.write("scan.csv", "a\n1\n2\n3\n")
        result, _ = self.invoke("profile", path, "--max-scan-rows", "2")
        self.assertEqual(result["scanned_rows"], 2)
        self.assertIsNone(result["row_count"])
        self.assertTrue(result["truncated"])
        self.assertFalse(result["row_count_is_exact"])
        result, _ = self.invoke("profile", path, "--max-scan-rows", "3")
        self.assertEqual(result["row_count"], 3)
        self.assertFalse(result["truncated"])

    def test_capped_distinct_quantiles_and_late_heavy_hitter(self):
        column = ColumnStats("n")
        for number in range(NUMERIC_SAMPLE + 100):
            column.add(number)
        for _ in range(500):
            column.add(999999)
        result = column.result(NUMERIC_SAMPLE + 600, 3)
        self.assertEqual(result["distinct_count"], DISTINCT_CAP)
        self.assertTrue(result["distinct_capped"])
        self.assertIsNone(result["duplicate_count"])
        self.assertIsNone(result["is_unique"])
        self.assertTrue(result["numeric"]["quantiles_approximate"])
        self.assertEqual(result["numeric"]["quantile_sample_size"], NUMERIC_SAMPLE)
        self.assertEqual(result["top_values"][0]["value"], "999999")
        self.assertTrue(result["top_values_approximate"])

    def test_sqlite_schema_views_indexes_and_table_profile(self):
        path = self.database("含空格 #百分号%.sqlite")
        before = path.read_bytes()
        result, _ = self.invoke("profile", path, "--table", "users")
        tables = {table["name"]: table for table in result["tables"]}
        self.assertEqual(tables["users"]["row_count"], 3)
        self.assertEqual(tables["named_users"]["row_count"], 2)
        self.assertEqual(tables["named_users"]["kind"], "view")
        self.assertEqual(tables["users"]["primary_keys"], ["id"])
        self.assertEqual(tables["users"]["indexes"][0]["columns"], ["score"])
        self.assertEqual(result["table_profile"]["scanned_rows"], 3)
        self.assertEqual(path.read_bytes(), before)
