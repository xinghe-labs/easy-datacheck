import codecs
import datetime
import decimal
import json
import io
from types import SimpleNamespace
from unittest.mock import patch

from support import CliCase


class FakeCursor:
    def __init__(self, description, batches):
        self.description = description
        self._batches = list(batches)

    def fetchmany(self, size):
        return self._batches.pop(0) if self._batches else []


class FakeConnection:
    def __init__(self, description, batches):
        self.description = description
        self.batches = batches
        self.statements = []
        self.closed = False

    def execute(self, sql, parameters=None):
        self.statements.append(sql)
        return FakeCursor(self.description, [list(self.batches)])

    def close(self):
        self.closed = True


class FakeDuckDB:
    def __init__(self, description, batches):
        self.description = description
        self.batches = batches
        self.connections = []

    def connect(self, path):
        connection = FakeConnection(self.description, self.batches)
        self.connections.append(connection)
        return connection


class TestFormats(CliCase):
    def test_json_exponent_crossing_chunk_boundary(self):
        from lib.source import json_values

        class Chunked(io.StringIO):
            def read(self, size=-1):
                return super().read(3)

        self.assertEqual(list(json_values(Chunked("[1e10,2e-3,4.56]"))), [1e10, .002, 4.56])

    def test_csv_bom_and_chinese_encodings(self):
        for encoding in ("utf-8", "utf-8-sig", "gbk", "gb18030"):
            with self.subTest(encoding=encoding):
                path = self.write(encoding + ".csv", "姓名,年龄\n张三,20\n李四,30\n", encoding)
                result, run = self.invoke("profile", path, "--json")
                self.assertEqual(result["column_names"], ["姓名", "年龄"])
                self.assertEqual(result["row_count"], 2)
                self.assertIn("张三", run.stdout)
                self.assertEqual(result["columns"][1]["numeric"]["mean"], 25)
                expected = "gb18030" if encoding in ("gbk", "gb18030") else encoding
                self.assertEqual(result["encoding"], expected)

    def test_tsv_and_gzip_variants(self):
        for name, content in (("a.tsv", "id\tname\n1\t中文\n2\tother\n"),
                              ("a.csv", "id,name\n1,中文\n2,other\n"),
                              ("a.jsonl", '{"id":1,"name":"中文"}\n{"id":2,"name":"other"}\n'),
                              ("a.ndjson", '{"id":1}\n{"id":2}\n'),
                              ("a.json", '[{"id":1},{"id":2}]')):
            path = self.write(name, content)
            for input_path in (path, self.gz(path)):
                with self.subTest(path=input_path.name):
                    result, _ = self.invoke("profile", input_path)
                    self.assertEqual(result["row_count"], 2)

    def test_truncated_gzip_is_structured_failure(self):
        path = self.gz(self.write("truncated.csv", "id\n1\n2\n"))
        path.write_bytes(path.read_bytes()[:-6])
        self.invoke("profile", path, ok=False)

    def test_json_array_object_scalar_elements_and_nested_values(self):
        for name, content, rows, columns in (
            ("object.json", '{"a":1,"nested":{"b":2}}', 1, ["a", "nested"]),
            ("array.json", '[{"a":1},{"b":true},{"a":null}]', 3, ["a", "b"]),
            ("scalar-array.json", '[1,2,null,"hi"]', 4, ["value"]),
            ("scalar-lines.jsonl", '1\ntrue\nnull\n"hello"\n', 4, ["value"]),
            ("empty-array.json", '[]', 0, []),
        ):
            with self.subTest(name=name):
                result, _ = self.invoke("profile", self.write(name, content))
                self.assertEqual(result["row_count"], rows)
                self.assertEqual(result["column_names"], columns)

    def test_csv_multiline_quoted_cells_and_unique_headers(self):
        path = self.write("a.csv", 'name,name,\n"line one\nline two",x,5\n')
        result, _ = self.invoke("sample", path)
        self.assertEqual(result["column_names"], ["name", "name_2", "column_3"])
        self.assertEqual(result["rows"][0]["name"], "line one\nline two")
        self.assertTrue(result["warnings"])

    def test_malformed_csv_and_jsonl_are_counted(self):
        for name, content in (("bad.csv", 'a,b\n1,2\n3\n4,5,6\n7,8\n'),
                              ("bad.jsonl", '{"a":1}\nnot-json\n{"a":NaN}\n{"a":2}\n')):
            with self.subTest(name=name):
                result, _ = self.invoke("profile", self.write(name, content))
                self.assertEqual(result["row_count"], 2)
                self.assertEqual(result["malformed_rows"], 2)
                self.assertIn("malformed_rows", result["anomalies"])

    def test_invalid_json_and_bad_inputs_are_structured(self):
        for content in ("", "{bad", "[1,]", "[1] garbage", "42", "{} {}"):
            with self.subTest(content=content):
                result, _ = self.invoke("profile", self.write("invalid.json", content), ok=False)
                self.assertEqual(result["error"]["code"], "invalid_json")
        result, _ = self.invoke("profile", self.directory / "missing.csv", ok=False)
        self.assertEqual(result["error"]["code"], "file_not_found")
        result, _ = self.invoke("profile", self.write("x.zip", "hi"), ok=False)
        self.assertEqual(result["error"]["code"], "unsupported_format")

    def test_empty_and_header_only_csv(self):
        for content, names in (("", []), ("a,b\n", ["a", "b"])):
            result, _ = self.invoke("profile", self.write("empty.csv", content))
            self.assertEqual(result["row_count"], 0)
            self.assertEqual(result["column_names"], names)

    def test_large_json_array_streaming_chunk_boundaries(self):
        data = [{"id": index, "text": "中文" * 50} for index in range(500)]
        path = self.write("large.json", json.dumps(data, ensure_ascii=False))
        result, _ = self.invoke("query", path, "--sql", "SELECT count(*) AS n, max(id) AS last FROM data")
        self.assertEqual(result["rows"], [{"n": 500, "last": 499}])

    def test_compressed_sqlite(self):
        database = self.database()
        result, _ = self.invoke("profile", self.gz(database), "--table", "users")
        self.assertEqual(result["table_profile"]["row_count"], 3)
        result, _ = self.invoke("query", self.gz(database), "--sql", "SELECT count(*) n FROM users")
        self.assertEqual(result["rows"], [{"n": 3}])

    def test_utf16_bom_csv_tsv_and_gzip(self):
        for name, content in (("u16.csv", "id,name\n1,中文\n2,other\n"),
                              ("u16.tsv", "id\tname\n1\t中文\n2\tother\n")):
            path = self.write(name, codecs.BOM_UTF16_LE + content.encode("utf-16-le"))
            for input_path in (path, self.gz(path)):
                with self.subTest(path=input_path.name):
                    result, run = self.invoke("profile", input_path)
                    self.assertEqual(result["encoding"], "utf-16")
                    self.assertEqual(result["column_names"], ["id", "name"])
                    self.assertEqual(result["row_count"], 2)
                    self.assertIn("中文", run.stdout)
                    self.assertEqual(result["columns"][0]["numeric"]["mean"], 1.5)

    def test_utf16_big_endian_bom(self):
        path = self.write("u16be.csv", codecs.BOM_UTF16_BE + "id,name\n1,中文\n".encode("utf-16-be"))
        result, _ = self.invoke("profile", path)
        self.assertEqual(result["encoding"], "utf-16")
        self.assertEqual(result["row_count"], 1)
        self.assertEqual(result["column_names"], ["id", "name"])

    def test_truncated_or_invalid_utf16_is_structured(self):
        payloads = (("truncated.csv", codecs.BOM_UTF16_LE + "id\n1\n".encode("utf-16-le") + b"\x00"),
                    ("surrogate.csv", codecs.BOM_UTF16_LE + b"\x00\xd8"))
        for name, payload in payloads:
            with self.subTest(name=name):
                result, _ = self.invoke("profile", self.write(name, payload), ok=False)
                self.assertEqual(result["error"]["code"], "encoding_error")

    def test_csv_does_not_import_duckdb(self):
        from lib.source import DataSource
        real_import = __import__("importlib").import_module

        def guarded(name, package=None):
            if name == "duckdb":
                raise AssertionError("duckdb must only be imported for parquet inputs")
            return real_import(name, package)

        path = self.write("plain.csv", "id\n1\n")
        with patch("lib.source.importlib.import_module", side_effect=guarded):
            self.assertEqual(list(DataSource(path).rows()), [{"id": "1"}])

    def test_parquet_rows_streaming_with_mocked_duckdb(self):
        from lib.source import DataSource
        path = self.write("data.parquet", "fake")
        description = [("id", "BIGINT"), ("day", "DATE"), ("amount", "DECIMAL(10,2)")]
        batches = [(1, datetime.date(2024, 1, 2), decimal.Decimal("1.50")),
                   (2, datetime.datetime(2024, 1, 3, 4, 5, 6), decimal.Decimal("2.25"))]
        fake = FakeDuckDB(description, batches)
        with patch("lib.source.importlib.import_module", return_value=fake):
            source = DataSource(path)
            rows = list(source.rows())
        self.assertEqual(rows, [{"id": 1, "day": "2024-01-02", "amount": "1.50"},
                                {"id": 2, "day": "2024-01-03T04:05:06", "amount": "2.25"}])
        self.assertEqual(source.columns, ["id", "day", "amount"])
        self.assertTrue(fake.connections[0].closed)
        self.assertTrue(any("read_parquet" in sql for sql in fake.connections[0].statements))

    def test_parquet_rows_falls_back_to_fetchall(self):
        from lib.source import DataSource
        path = self.write("fallback.parquet", "fake")

        class FetchAllCursor:
            description = [("value", None)]

            def fetchall(self):
                return [(None,), (1,)]

        class Connection:
            def execute(self, sql, parameters=None):
                return FetchAllCursor()

            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: Connection())
        with patch("lib.source.importlib.import_module", return_value=fake):
            self.assertEqual(list(DataSource(path).rows()), [{"value": None}, {"value": 1}])

    def test_parquet_missing_duckdb_is_optional_dependency(self):
        from lib.common import DataError
        from lib.source import DataSource
        path = self.write("missing.parquet", "fake")

        def missing(name, package=None):
            raise ModuleNotFoundError("No module named 'duckdb'")

        with patch("lib.source.importlib.import_module", side_effect=missing):
            with self.assertRaises(DataError) as error:
                list(DataSource(path).rows())
        self.assertEqual(error.exception.code, "optional_dependency_missing")

    def test_parquet_profile_sample_and_diff_with_mocked_duckdb(self):
        from lib.diff import diff_sources
        from lib.profile import tabular_profile
        from lib.sample import sample
        from lib.source import DataSource

        description = [("id", None), ("name", None)]
        batches = [(1, "a"), (2, "b"), (3, "a")]
        left = self.write("left.parquet", "fake")
        right = self.write("right.parquet", "fake")

        with patch("lib.source.importlib.import_module", return_value=FakeDuckDB(description, batches)):
            profiled = tabular_profile(DataSource(left), 100, 5)
            sampled = sample(DataSource(left), SimpleNamespace(mode="head", n=2, seed=42, col=None, cell_chars=200))
            diffed = diff_sources(DataSource(left), DataSource(right),
                                  SimpleNamespace(table_left=None, table_right=None, key="id",
                                                  max_scan_rows=100, limit=10, cell_chars=200))

        self.assertEqual(profiled["row_count"], 3)
        self.assertEqual(profiled["column_names"], ["id", "name"])
        self.assertEqual(sampled["rows"], [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])
        self.assertEqual(diffed["left_rows"], 3)
        self.assertEqual(diffed["right_rows"], 3)
        self.assertEqual(diffed["rows_changed_count"], 0)
