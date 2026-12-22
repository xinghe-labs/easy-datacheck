from support import CliCase
import math
import sqlite3
from contextlib import closing

from lib.common import value_shape
from lib.profile import ColumnStats, DISTINCT_CAP, FREQUENCY_CAP, NUMERIC_SAMPLE, dedup_key


class TestProfile(CliCase):
    def test_value_shape_masks_structure(self):
        self.assertEqual(value_shape("ORD-1042"), "AAA-9999")
        self.assertEqual(value_shape("2026-01-01"), "9999-99-99")
        self.assertEqual(value_shape("a_b.c/d@e:f"), "a_a.a/a@a:a")
        self.assertEqual(value_shape("  "), "")
        self.assertEqual(value_shape(""), "")
        self.assertEqual(value_shape("中文"), "**")
        self.assertEqual(len(value_shape("x" * 100)), 40)

    def test_bottom_values_zero_negative_and_shapes(self):
        path = self.write(
            "distribution.csv",
            "n,code,when\n-2,ORD-1042,2026-01-01\n0,ORD-2000,2026-02-03\n0,ORD-1042,2026-01-01\n"
            "3,ABC-1,2026-02-03\n-1,ORD-1042,2026-01-01\n",
        )
        result, _ = self.invoke("profile", path, "--top-k", "2")
        columns = {column["name"]: column for column in result["columns"]}
        self.assertEqual([item["value"] for item in columns["code"]["bottom_values"]],
                         ["ABC-1", "ORD-2000"])
        self.assertTrue(columns["code"]["bottom_values_exact"])
        self.assertEqual(columns["n"]["numeric"]["zero_count"], 2)
        self.assertEqual(columns["n"]["numeric"]["negative_count"], 2)
        self.assertEqual(columns["code"]["top_shapes"], [{"shape": "AAA-9999", "count": 4},
                                                          {"shape": "AAA-9", "count": 1}])
        self.assertEqual(columns["when"]["top_shapes"], [{"shape": "9999-99-99", "count": 5}])
        self.assertNotIn("top_shapes", columns["n"])

    def test_bottom_values_exact_flag_tracks_frequency_approximation(self):
        column = ColumnStats("v")
        for index in range(300):
            column.add("v" + str(index))
        result = column.result(300, 3)
        self.assertTrue(result["top_values_approximate"])
        self.assertFalse(result["bottom_values_exact"])
        self.assertEqual(len(result["bottom_values"]), 3)

    def test_suggested_roles_are_deterministic(self):
        def role(*values):
            column = ColumnStats("x")
            for value in values:
                column.add(value)
            return column.result(len(values), 5)["suggested_role"]

        self.assertEqual(role(), "empty")
        self.assertEqual(role("true", "false"), "boolean")
        self.assertEqual(role("2026-01-01", "2026-01-02"), "temporal")
        self.assertEqual(role("1", "2", "3"), "identifier")
        self.assertEqual(role("10", "10", "20"), "metric")
        self.assertEqual(role("1.5", "2.5"), "metric")
        self.assertEqual(role("a", "b", "a"), "dimension")
        self.assertEqual(role(*["note" + str(index) for index in range(60)] + ["note0"]), "text")
        self.assertEqual(role("1", "x"), "mixed")

    def test_secret_columns_redact_bottom_values_and_shapes(self):
        path = self.write("secret-bottom.csv", "password\nsecret1\nsecret2\n")
        result, run = self.invoke("profile", path)
        column = result["columns"][0]
        self.assertTrue(all(item["value"] == "[REDACTED]" for item in column["bottom_values"]))
        self.assertEqual(column["top_shapes"][0]["shape"], "[REDACTED]")
        self.assertNotIn("numeric", column)
        self.assertNotIn("secret1", run.stdout)

    def test_strict_privacy_hides_values_and_numeric_ranges(self):
        path = self.write(
            "strict.csv",
            "value,code,password\n10,ORD-1042,secret1\n20,ORD-2000,secret2\n-5,ABC-1,secret3\n",
        )
        result, run = self.invoke("profile", path, "--strict-privacy")
        self.assertTrue(result["strict_privacy"])
        columns = {column["name"]: column for column in result["columns"]}
        self.assertEqual(columns["value"]["numeric"], {"count": 3, "strict_privacy": True})
        self.assertNotIn("min", columns["value"]["numeric"])
        self.assertNotIn("zero_count", columns["value"]["numeric"])
        self.assertNotIn("negative_count", columns["value"]["numeric"])
        for name in ("value", "code", "password"):
            self.assertTrue(all(item["value"] == "[STRICT_PRIVACY]" for item in columns[name]["top_values"]))
            self.assertTrue(all(item["value"] == "[STRICT_PRIVACY]" for item in columns[name]["bottom_values"]))
        self.assertEqual(columns["code"]["top_shapes"][0], {"shape": "AAA-9999", "count": 2})
        self.assertEqual(columns["password"]["top_shapes"][0]["shape"], "[REDACTED]")
        self.assertEqual(columns["password"]["string_length"], {"redacted": True})
        self.assertNotIn("secret1", run.stdout)
        self.assertNotIn("ORD-1042", run.stdout)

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

    def test_numeric_outliers_iqr_and_extreme(self):
        column = ColumnStats("n")
        for value in (1, 2, 3, 4, 5, 6, 15, 100):
            column.add(value)
        result = column.result(8, 5)
        self.assertEqual(result["numeric"]["outliers"],
                         {"iqr_1_5_count": 2, "extreme_3_0_count": 1, "sample_size": 8})

    def test_outliers_omitted_when_iqr_is_zero(self):
        column = ColumnStats("n")
        for value in (1, 1, 1, 1, 1, 1):
            column.add(value)
        result = column.result(6, 5)
        self.assertNotIn("outliers", result["numeric"])

    def test_mostly_numeric_anomaly(self):
        rows = "".join("%d,%d\n" % (index, index) for index in range(1, 9))
        path = self.write("mostly.csv", "mostly,borderline\n" + rows + "9,\nx,x\n")
        result, _ = self.invoke("profile", path)
        columns = {column["name"]: column for column in result["columns"]}
        self.assertEqual(columns["mostly"]["type"], "mixed")
        self.assertIn("mostly_numeric", columns["mostly"]["anomalies"])
        self.assertIn("mixed_types", columns["mostly"]["anomalies"])
        self.assertNotIn("mostly_numeric", columns["borderline"]["anomalies"])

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

    def test_dedup_key_keeps_short_and_long_values_apart(self):
        long_prefix = "x" * 64
        self.assertEqual(dedup_key("string", "abc"), ("string", "abc"))
        self.assertEqual(dedup_key("string", long_prefix), ("string", long_prefix))
        # Values past the short-key limit are digested, but still deduplicate.
        self.assertEqual(dedup_key("string", long_prefix + "1"), dedup_key("string", long_prefix + "1"))
        self.assertNotEqual(dedup_key("string", long_prefix + "1"), dedup_key("string", long_prefix + "2"))
        self.assertNotEqual(dedup_key("string", "1"), dedup_key("int", 1))
        self.assertEqual(dedup_key("float", -0.0), dedup_key("float", 0.0))
        self.assertEqual(dedup_key("float", float("nan")), dedup_key("float", float("nan")))

    def test_frequency_eviction_heap_stays_bounded(self):
        column = ColumnStats("v")
        for index in range(FREQUENCY_CAP * 20):
            column.add("value-" + str(index))
        self.assertEqual(len(column.frequencies), FREQUENCY_CAP)
        self.assertLessEqual(len(column.heap), FREQUENCY_CAP * 4)
        for _ in range(50):
            column.add("hot")
        result = column.result(FREQUENCY_CAP * 20 + 50, 1)
        self.assertEqual(result["top_values"][0]["value"], "hot")
        # Space-Saving seeds a replacement with the evicted count plus one.
        self.assertGreaterEqual(result["top_values"][0]["count"], 50)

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

    def test_dedup_key_digests_structured_values(self):
        digest = dedup_key("mixed", {"b": 1, "a": 2})
        self.assertEqual(digest[0], "mixed")
        self.assertEqual(len(digest[1]), 32)
        self.assertEqual(digest, dedup_key("mixed", {"a": 2, "b": 1}))
        self.assertNotEqual(digest, dedup_key("mixed", {"a": 1, "b": 2}))
        self.assertEqual(dedup_key("list", [1, [2, 3]]), dedup_key("list", [1, [2, 3]]))

    def test_frequency_heap_rebuild_keeps_entries_bounded(self):
        column = ColumnStats("v")
        for index in range(FREQUENCY_CAP):
            column.add("k" + str(index))
        for _ in range(900):
            column.add("hot")
        self.assertEqual(len(column.frequencies), FREQUENCY_CAP)
        # Without the rebuild the heap would hold one entry per add (1156 > 1024).
        self.assertLess(len(column.heap), FREQUENCY_CAP * 4)
        result = column.result(FREQUENCY_CAP + 900, 1)
        self.assertEqual(result["top_values"][0], {"value": "hot", "count": 901, "max_count_error": 1})

    def test_pop_least_falls_back_when_heap_has_no_valid_entry(self):
        column = ColumnStats("v")
        column.frequencies = {"only": ["only", 2, 0]}
        column.heap = [(1, 1, "stale")]
        self.assertEqual(column._pop_least(), "only")

    def test_shape_frequency_evicts_least_common_shape(self):
        column = ColumnStats("shape")
        punctuation = "".join(chr(code) for code in range(33, 127) if not chr(code).isalnum())
        self.assertEqual(len(punctuation), 32)
        for index in range(300):
            first, second = divmod(index, 32)
            column.add(punctuation[first] + punctuation[second])
        self.assertEqual(len(column.shapes), FREQUENCY_CAP)
        self.assertEqual(sum(column.shapes.values()), 300)
        self.assertEqual(max(column.shapes.values()), 2)
        self.assertEqual(len(column.result(300, 5)["top_shapes"]), 5)

    def test_sqlite_table_exceeding_256_columns_is_resource_limit(self):
        path = self.directory / "wide.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE wide (%s)" % ",".join("c%d" % index for index in range(257)))
        result, _ = self.invoke("profile", path, ok=False)
        self.assertEqual(result["error"]["code"], "resource_limit")
        self.assertIn("Table exceeds the 256-column limit", result["error"]["message"])

    def test_sqlite_index_limit_and_strict_privacy_flag(self):
        path = self.directory / "indexed.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE t (a TEXT, b INTEGER, c TEXT)")
            connection.execute("INSERT INTO t VALUES ('x', 1, 'p'), ('y', 2, 'q')")
            connection.execute("CREATE INDEX t_a ON t(a)")
            connection.execute("CREATE INDEX t_b ON t(b)")
            connection.execute("CREATE INDEX t_c ON t(c)")
        result, _ = self.invoke("profile", path, "--limit", "1", "--strict-privacy", "--table", "t")
        self.assertTrue(result["strict_privacy"])
        table = result["tables"][0]
        self.assertEqual(table["name"], "t")
        self.assertTrue(table["indexes_truncated"])
        self.assertEqual(len(table["indexes"]), 1)
        table_profile = result["table_profile"]
        self.assertTrue(table_profile["strict_privacy"])
        self.assertEqual(table_profile["row_count"], 2)
        columns = {column["name"]: column for column in table_profile["columns"]}
        for column in columns.values():
            self.assertTrue(all(item["value"] == "[STRICT_PRIVACY]" for item in column["top_values"]))
        self.assertEqual(columns["b"]["numeric"], {"count": 2, "strict_privacy": True})
