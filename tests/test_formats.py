import json
import io

from support import CliCase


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
