import codecs
import datetime
import decimal
import json
import io
import re
import sqlite3
import struct
import sys
import zipfile
import zlib
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from support import CliCase

XLSX_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
XLSX_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XLSX_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def xlsx_from_parts(parts):
    """Build an XLSX zip from an ordered mapping of archive part names to XML text."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def xlsx_workbook(sheets):
    return ('<?xml version="1.0"?><workbook xmlns="%s" xmlns:r="%s"><sheets>%s</sheets></workbook>'
            % (XLSX_MAIN, XLSX_REL, sheets))


def xlsx_relationships(pairs):
    return ('<?xml version="1.0"?><Relationships xmlns="%s">%s</Relationships>' % (XLSX_PKG_REL, "".join(
        '<Relationship Id="%s" Type="%s/worksheet" Target="%s"/>' % (identifier, XLSX_REL, target)
        for identifier, target in pairs)))


def xlsx_sheet(rows):
    return ('<?xml version="1.0"?><worksheet xmlns="%s"><sheetData>%s</sheetData></worksheet>'
            % (XLSX_MAIN, rows))


def xlsx_bytes(sheets, shared=None):
    """Build a minimal multi-sheet XLSX archive in memory."""
    workbook = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                '<workbook xmlns="%s" xmlns:r="%s"><sheets>' % (XLSX_MAIN, XLSX_REL)]
    relationships = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                     '<Relationships xmlns="%s">' % XLSX_PKG_REL]
    for index, (name, _) in enumerate(sheets, 1):
        workbook.append('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (name, index, index))
        relationships.append(
            '<Relationship Id="rId%d" Type="%s/worksheet" Target="worksheets/sheet%d.xml"/>'
            % (index, XLSX_REL, index))
    workbook.append("</sheets></workbook>")
    relationships.append("</Relationships>")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", "".join(workbook))
        archive.writestr("xl/_rels/workbook.xml.rels", "".join(relationships))
        if shared is not None:
            archive.writestr("xl/sharedStrings.xml",
                             '<?xml version="1.0"?><sst xmlns="%s">%s</sst>' % (XLSX_MAIN, shared))
        for index, (_, rows) in enumerate(sheets, 1):
            archive.writestr(
                "xl/worksheets/sheet%d.xml" % index,
                '<?xml version="1.0"?><worksheet xmlns="%s"><sheetData>%s</sheetData></worksheet>'
                % (XLSX_MAIN, rows))
    return buffer.getvalue()


def xlsx_entry_name_position(data, part, central=False):
    """Return (name offset, flag offset) for one entry's stored name in a local or central header."""
    signature = b"PK\x01\x02" if central else b"PK\x03\x04"
    position = 0
    while True:
        start = data.index(signature, position)
        if central:
            length = struct.unpack_from("<H", data, start + 28)[0]
            name_at, flags_at = start + 46, start + 8
        else:
            length = struct.unpack_from("<H", data, start + 26)[0]
            name_at, flags_at = start + 30, start + 6
        if data[name_at:name_at + length] == part.encode("ascii"):
            return name_at, flags_at
        position = start + 4


def xlsx_with_invalid_utf8_name(data, part, central=False):
    """Mark one stored ZIP entry name as UTF-8 and replace its first byte with invalid UTF-8."""
    corrupted = bytearray(data)
    name_at, flags_at = xlsx_entry_name_position(corrupted, part, central)
    struct.pack_into("<H", corrupted, flags_at, struct.unpack_from("<H", corrupted, flags_at)[0] | 0x800)
    corrupted[name_at] = 0xFF
    return bytes(corrupted)


def corrupt_gzip_deflate(data):
    """A gzip member whose deflate block type is reserved (3), which raises zlib.error on read."""
    header = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03"
    return header + b"\x07" + struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF)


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
    def test_xlsx_profile_shared_inline_sparse_bool_error_and_numeric(self):
        shared = "".join("<si>%s</si>" % item for item in (
            "<t>id</t>", "<t>code</t>", "<t>active</t>", "<t>amount</t>",
            "<t>ORD-1042</t>", "<t>ORD-2000</t>",
            "<r><t>Rich</t></r><r><t> Text</t></r>",
            "<t>张三</t>", "<t>London</t>",
        ))
        orders = "".join((
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
            '<c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c>'
            '<c r="E1" t="inlineStr"><is><t>note</t></is></c></row>',
            '<row r="2"><c r="A2"><v>1</v></c><c r="B2" t="s"><v>4</v></c>'
            '<c r="C2" t="b"><v>true</v></c><c r="D2"><v>10.5</v></c>'
            '<c r="E2" t="inlineStr"><is><t>hello</t></is></c></row>',
            '<row r="3"><c r="A3"><v>2</v></c><c r="C3" t="b"><v>false</v></c>'
            '<c r="D3"><v>20</v></c></row>',
            '<row r="4"><c r="A4"><v>3</v></c><c r="B4" t="s"><v>6</v></c>'
            '<c r="C4" t="b"><v>0</v></c><c r="D4"><v>30</v></c>'
            '<c r="E4" t="e"><v>#DIV/0!</v></c></row>',
            '<row r="5"><c r="A5"><v>4</v></c><c r="B5" t="str"><v>computed</v></c>'
            '<c r="C5" t="b"><v>1</v></c><c r="D5"><v>1</v></c>'
            '<c r="E5" t="inlineStr"><is><r><t>In</t></r><r><t>line</t></r></is></c></row>',
        ))
        people = "".join((
            '<row r="1"><c r="A1" t="inlineStr"><is><t>name</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>city</t></is></c></row>',
            '<row r="2"><c r="A2" t="s"><v>7</v></c>'
            '<c r="B2" t="inlineStr"><is><t>Beijing</t></is></c></row>',
            '<row r="3"><c r="A3" t="inlineStr"><is><t>Bob</t></is></c>'
            '<c r="B3" t="s"><v>8</v></c></row>',
        ))
        path = self.write("orders.xlsx", xlsx_bytes((("Orders", orders), ("People", people)), shared))
        result, run = self.invoke("profile", path, "--json")
        self.assertEqual(result["format"], "xlsx")
        self.assertIsNone(result["encoding"])
        self.assertEqual(result["sheet"], "Orders")
        self.assertEqual(result["sheets"], ["Orders", "People"])
        self.assertEqual(result["column_names"], ["id", "code", "active", "amount", "note"])
        self.assertEqual(result["row_count"], 4)
        columns = {column["name"]: column for column in result["columns"]}
        self.assertEqual(columns["code"]["null_count"], 1)
        self.assertEqual(columns["note"]["null_count"], 2)
        self.assertEqual(columns["active"]["type"], "bool")
        self.assertEqual(columns["active"]["top_values"][0]["count"], 2)
        self.assertEqual(columns["amount"]["type"], "float")
        self.assertEqual(columns["amount"]["numeric"]["min"], 1)
        self.assertEqual(columns["amount"]["numeric"]["max"], 30)
        self.assertEqual(columns["amount"]["numeric"]["count"], 4)
        shapes = {item["shape"] for item in columns["code"]["top_shapes"]}
        self.assertIn("AAA-9999", shapes)
        self.assertIn("Aaaa Aaaa", shapes)
        self.assertIn("aaaaaaaa", shapes)
        self.assertEqual(columns["id"]["suggested_role"], "identifier")
        sample, _ = self.invoke("sample", path, "--n", "10")
        self.assertEqual(sample["rows"], [
            {"id": 1, "code": "ORD-1042", "active": True, "amount": 10.5, "note": "hello"},
            {"id": 2, "code": None, "active": False, "amount": 20, "note": None},
            {"id": 3, "code": "Rich Text", "active": False, "amount": 30, "note": None},
            {"id": 4, "code": "computed", "active": True, "amount": 1, "note": "Inline"},
        ])
        self.assertIn("ORD-1042", run.stdout)

    def test_xlsx_error_cells_are_counted_and_reported(self):
        sheet = "".join((
            '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>result</t></is></c></row>',
            '<row r="2"><c r="A2"><v>1</v></c><c r="B2"><v>10</v></c></row>',
            '<row r="3"><c r="A3"><v>2</v></c><c r="B3" t="e"><v>#DIV/0!</v></c></row>',
            '<row r="4"><c r="A4"><v>3</v></c><c r="B4" t="e"><v>#N/A</v></c></row>',
        ))
        path = self.write("errors.xlsx", xlsx_bytes((("Sheet1", sheet),)))
        result, run = self.invoke("profile", path)
        self.assertEqual(result["error_cells"], 2)
        self.assertIn("Spreadsheet error cells", result["warnings"][0])
        columns = {column["name"]: column for column in result["columns"]}
        self.assertEqual(columns["result"]["null_count"], 2)
        self.assertEqual(columns["result"]["type"], "int")
        self.assertEqual([row["result"] for row in self.invoke("sample", path, "--n", "5")[0]["rows"]],
                         [10, None, None])
        self.assertNotIn('"#DIV/0!"', run.stdout)

    def test_xlsx_sheet_selection_and_query(self):
        shared = "".join("<si><t>%s</t></si>" % item for item in ("张三", "London"))
        people = "".join((
            '<row r="1"><c r="A1" t="inlineStr"><is><t>name</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>city</t></is></c></row>',
            '<row r="2"><c r="A2" t="s"><v>0</v></c>'
            '<c r="B2" t="inlineStr"><is><t>Beijing</t></is></c></row>',
            '<row r="3"><c r="A3" t="inlineStr"><is><t>Bob</t></is></c>'
            '<c r="B3" t="s"><v>1</v></c></row>',
        ))
        orders = "".join((
            '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>amount</t></is></c></row>',
            '<row r="2"><c r="A2"><v>1</v></c><c r="B2"><v>10.5</v></c></row>',
            '<row r="3"><c r="A3"><v>2</v></c><c r="B3"><v>20</v></c></row>',
        ))
        path = self.write("commands.xlsx", xlsx_bytes((("Orders", orders), ("People", people)), shared))
        sample, _ = self.invoke("sample", path, "--sheet", "People", "--n", "10")
        self.assertEqual(sample["sheet"], "People")
        self.assertEqual(sample["rows"], [{"name": "张三", "city": "Beijing"},
                                          {"name": "Bob", "city": "London"}])
        query, _ = self.invoke("query", path, "--sql", "SELECT count(*) AS n, sum(amount) AS total FROM data")
        self.assertEqual(query["sheet"], "Orders")
        self.assertEqual(query["rows"], [{"n": 2, "total": 30.5}])
        query, _ = self.invoke("query", path, "--sheet", "People", "--select", "name", "--limit", "1")
        self.assertEqual(query["rows"], [{"name": "张三"}])

    def test_xlsx_diff_with_sheet_flags_and_unknown_sheet(self):
        shared = "".join("<si>%s</si>" % item for item in (
            "<t>id</t>", "<t>value</t>", "<t>a</t>", "<t>b</t>",
        ))
        header = ('<row r="1"><c r="A1" t="s"><v>0</v></c>'
                  '<c r="B1" t="s"><v>1</v></c></row>')
        left_orders = header + "".join((
            '<row r="2"><c r="A2"><v>1</v></c><c r="B2" t="s"><v>2</v></c></row>',
            '<row r="3"><c r="A3"><v>2</v></c><c r="B3" t="s"><v>3</v></c></row>',
        ))
        right_orders = header + "".join((
            '<row r="2"><c r="A2"><v>2</v></c><c r="B2" t="s"><v>3</v></c></row>',
            '<row r="3"><c r="A3"><v>3</v></c><c r="B3" t="inlineStr"><is><t>c</t></is></c></row>',
        ))
        other = ('<row r="1"><c r="A1" t="inlineStr"><is><t>other</t></is></c></row>'
                 '<row r="2"><c r="A2" t="inlineStr"><is><t>x</t></is></c></row>')
        left = self.write("left.xlsx", xlsx_bytes((("Orders", left_orders), ("Other", other)), shared))
        right = self.write("right.xlsx", xlsx_bytes((("Orders", right_orders), ("Other", other)), shared))
        result, _ = self.invoke("diff", left, right, "--sheet-left", "Orders", "--sheet-right", "Orders", "--key", "id")
        self.assertEqual(result["left"]["sheet"], "Orders")
        self.assertEqual(result["right"]["sheet"], "Orders")
        self.assertEqual(result["left_rows"], 2)
        self.assertEqual(result["right_rows"], 2)
        self.assertEqual(result["keys_added"], [3])
        self.assertEqual(result["keys_removed"], [1])
        self.assertEqual(result["rows_changed_count"], 0)
        result, _ = self.invoke("profile", left, "--sheet", "Missing", ok=False)
        self.assertEqual(result["error"]["code"], "unknown_sheet")
        result, _ = self.invoke("profile", self.write("broken.xlsx", b"not a zip"), ok=False)
        self.assertEqual(result["error"]["code"], "invalid_xlsx")
        corrupt = bytearray(xlsx_bytes((("Orders", left_orders),), shared))
        for index in range(60, 90):
            corrupt[index] ^= 0xFF
        result, _ = self.invoke("profile", self.write("corrupt.xlsx", bytes(corrupt)), ok=False)
        self.assertEqual(result["error"]["code"], "invalid_xlsx")

    def test_stdin_csv_and_jsonl_with_format(self):
        result, _ = self.invoke("profile", "-", "--format", "csv", stdin="id,name\n1,中文\n2,other\n")
        self.assertEqual(result["format"], "csv")
        self.assertEqual(result["column_names"], ["id", "name"])
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(result["path"], "-")
        result, _ = self.invoke("query", "-", "--format", "jsonl", "--sql", "SELECT count(*) AS n FROM data",
                                stdin='{"id":1}\n{"id":2}\n{"id":3}\n')
        self.assertEqual(result["rows"], [{"n": 3}])
        result, _ = self.invoke("sample", "-", "--format", "json", "--n", "2", stdin='[{"id":1},{"id":2}]')
        self.assertEqual(result["rows"], [{"id": 1}, {"id": 2}])

    def test_stdin_missing_format_and_size_limit(self):
        from lib.common import DataError
        from lib.source import DataSource
        result, _ = self.invoke("profile", "-", stdin="id\n1\n", ok=False)
        self.assertEqual(result["error"]["code"], "invalid_arguments")
        with self.assertRaises(DataError) as error:
            DataSource("-", fmt="csv", stdin_bytes=b"x" * (64 * 1024 * 1024 + 1))
        self.assertEqual(error.exception.code, "resource_limit")
        source = DataSource("-", fmt="csv", stdin_bytes=b"id\n1\n")
        self.assertEqual(list(source.rows()), [{"id": "1"}])
        self.assertEqual(source.path, Path("-"))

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

    def test_compressed_sqlite_early_abort_releases_the_snapshot(self):
        compressed = self.gz(self.database())
        result, _ = self.invoke("profile", compressed, "--table", "users", "--max-scan-rows", "2")
        self.assertEqual(result["table_profile"]["scanned_rows"], 2)
        self.assertTrue(result["table_profile"]["truncated"])
        self.assertEqual(list(self.directory.glob("easy-datacheck-*")), [])
        result, _ = self.invoke("check", compressed, "--table", "users", "--rule", "not_null:id",
                                "--max-scan-rows", "1")
        self.assertEqual(result["scanned_rows"], 1)
        self.assertEqual(list(self.directory.glob("easy-datacheck-*")), [])
        self.invoke("pii", compressed, "--table", "users", "--max-scan-rows", "1")
        self.assertEqual(list(self.directory.glob("easy-datacheck-*")), [])
        self.invoke("query", compressed, "--sql", "SELECT * FROM users LIMIT 1")
        self.assertEqual(list(self.directory.glob("easy-datacheck-*")), [])

    def test_compressed_sqlite_and_parquet_snapshot_limit(self):
        from lib.common import DataError
        from lib.source import SNAPSHOT_LIMIT, parquet_path, sqlite_snapshot_path

        database = self.gz(self.database())
        parquet = self.gz(self.write("big.parquet", "x" * 100))
        with patch("lib.source.SNAPSHOT_LIMIT", 10):
            with self.assertRaises(DataError) as error:
                with sqlite_snapshot_path(database):
                    pass
            self.assertEqual(error.exception.code, "resource_limit")
            self.assertIn("Compressed SQLite exceeds the 512 MiB snapshot limit.", str(error.exception))
            with self.assertRaises(DataError) as error:
                with parquet_path(parquet):
                    pass
            self.assertEqual(error.exception.code, "resource_limit")
            self.assertIn("Compressed Parquet exceeds the 512 MiB snapshot limit.", str(error.exception))
        self.assertEqual(SNAPSHOT_LIMIT, 512 * 1024 * 1024)

    def test_parquet_gz_extracts_a_bounded_snapshot_and_cleans_up(self):
        from lib.source import DataSource
        path = self.gz(self.write("data.parquet", "fake-parquet-bytes"))
        seen = {}

        class Cursor:
            description = [("id", None)]

            def __init__(self):
                self.batches = [[(1,), (2,)], []]

            def fetchmany(self, n):
                return self.batches.pop(0) if self.batches else []

            def close(self):
                pass

        class Connection:
            def execute(self, sql, parameters=None):
                match = re.search(r"read_parquet\('([^']*)'\)", sql)
                if match:
                    seen["path"] = Path(match.group(1))
                    seen["exists_during"] = seen["path"].exists()
                return Cursor()

            def close(self):
                seen["exists_at_close"] = seen["path"].exists()

        fake = SimpleNamespace(connect=lambda path: Connection())
        with patch("lib.source.importlib.import_module", return_value=fake):
            rows = list(DataSource(path).rows())
        self.assertEqual(rows, [{"id": 1}, {"id": 2}])
        self.assertTrue(seen["path"].name.endswith(".parquet"))
        self.assertNotEqual(seen["path"], path.resolve())
        self.assertTrue(seen["exists_during"])
        self.assertTrue(seen["exists_at_close"])
        self.assertFalse(seen["path"].exists())

    def test_parquet_read_errors_are_structured_input_errors(self):
        from lib.common import DataError
        from lib.source import DataSource
        path = self.write("bad.parquet", "not parquet")

        class Connection:
            def execute(self, sql, parameters=None):
                raise RuntimeError("Invalid Input Error: no magic bytes found")

            def close(self):
                pass

        fake = SimpleNamespace(connect=lambda path: Connection())
        with patch("lib.source.importlib.import_module", return_value=fake):
            with self.assertRaises(DataError) as error:
                list(DataSource(path).rows())
        self.assertEqual(error.exception.code, "input_error")
        self.assertIn("no magic bytes found", str(error.exception))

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

    def test_delimiter_override_semicolon_pipe_and_tab_alias(self):
        semi = self.write("semi.csv", "id;name;amount\n1;a;10\n2;b;20\n")
        result, _ = self.invoke("profile", semi, "--delimiter", ";")
        self.assertEqual(result["column_names"], ["id", "name", "amount"])
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(result["columns"][2]["numeric"]["max"], 20)
        sample, _ = self.invoke("sample", semi, "--delimiter", ";", "--n", "1")
        self.assertEqual(sample["rows"], [{"id": "1", "name": "a", "amount": "10"}])
        check, _ = self.invoke("check", semi, "--delimiter", ";", "--rule", "not_null:id")
        self.assertTrue(check["passed"])

        pipe = self.write("pipe.csv", "id|name|amount\n1|a|10\n2|b|20\n")
        result, _ = self.invoke("query", pipe, "--delimiter", "|", "--select", "name,amount", "--order-by", "id:asc")
        self.assertEqual(result["rows"], [{"name": "a", "amount": 10}, {"name": "b", "amount": 20}])

        tabs = self.write("tabs.tsv", "id\tname\n1\ta\n")
        result, _ = self.invoke("sample", tabs, "--delimiter", "tab", "--n", "10")
        self.assertEqual(result["rows"], [{"id": "1", "name": "a"}])
        result, _ = self.invoke("sample", tabs, "--delimiter", "\\t", "--n", "10")
        self.assertEqual(result["rows"], [{"id": "1", "name": "a"}])

        left = self.write("left-delim.csv", "id;value\n1;a\n")
        right = self.write("right-delim.csv", "id|value\n1|a\n")
        result, _ = self.invoke("diff", left, right, "--delimiter-left", ";", "--delimiter-right", "|", "--key", "id")
        self.assertEqual(result["left_rows"], 1)
        self.assertEqual(result["right_rows"], 1)
        self.assertEqual(result["rows_changed_count"], 0)

    def test_invalid_delimiter_is_structured(self):
        path = self.write("semi.csv", "id;name\n1;a\n")
        for value in (";;", "ab", ""):
            with self.subTest(value=value):
                result, _ = self.invoke("profile", path, "--delimiter", value, ok=False)
                self.assertEqual(result["error"]["code"], "invalid_arguments")
                self.assertIn("single character", result["error"]["message"])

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

    def test_parquet_value_converts_nested_dates_durations_and_bytes(self):
        from lib.source import _parquet_value
        value = {"day": datetime.date(2024, 1, 2), "items": [1, (b"\x00\xff",)],
                 "elapsed": datetime.timedelta(seconds=90)}
        self.assertEqual(_parquet_value(value),
                         {"day": "2024-01-02", "items": [1, ["00ff"]], "elapsed": "0:01:30"})
        self.assertEqual(_parquet_value(b"\x01\xff"), "01ff")
        self.assertEqual(_parquet_value(None), None)

    def test_encoding_error_for_bytes_outside_utf8_utf16_and_gb18030(self):
        path = self.write("binary.csv", b"id\n\xff\xff\n")
        result, _ = self.invoke("profile", path, ok=False)
        self.assertEqual(result["error"]["code"], "encoding_error")
        self.assertIn("GB18030", result["error"]["message"])

    def test_table_names_rejects_more_than_10000_tables(self):
        from lib.common import DataError
        from lib.source import table_names

        class HugeSchema:
            def execute(self, sql):
                return self

            def fetchmany(self, limit):
                return [("t%d" % index, "table") for index in range(limit)]

        with self.assertRaises(DataError) as error:
            table_names(HugeSchema())
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("10000-table", str(error.exception))

    def test_json_values_oversized_record_is_resource_limit(self):
        from lib.common import DataError, MAX_RECORD
        from lib.source import json_values

        class Oversized:
            def __init__(self):
                self.chunks = ['["', "a" * (MAX_RECORD + 32768 + 1)]

            def read(self, size=-1):
                return self.chunks.pop(0) if self.chunks else ""

        with self.assertRaises(DataError) as error:
            list(json_values(Oversized()))
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("4 MiB", str(error.exception))

    def test_invalid_json_array_trailing_content_and_missing_comma(self):
        for content, message in (("[] trailing", "Unexpected content after JSON array"),
                                 ("[1 2]", "Expected comma or closing bracket")):
            with self.subTest(content=content):
                result, _ = self.invoke("profile", self.write("syntax.json", content), ok=False)
                self.assertEqual(result["error"]["code"], "invalid_json")
                self.assertIn(message, result["error"]["message"])

    def test_xlsx_missing_and_malformed_parts_are_structured(self):
        valid_workbook = {"xl/workbook.xml": xlsx_workbook('<sheet name="S" sheetId="1" r:id="rId1"/>'),
                          "xl/_rels/workbook.xml.rels": xlsx_relationships((("rId1", "worksheets/sheet1.xml"),))}
        cases = (
            ("missing.xlsx", {"xl/worksheets/sheet1.xml": xlsx_sheet("")}, "invalid_xlsx",
             "Missing XLSX archive part: xl/workbook.xml"),
            ("bad-workbook.xlsx", {"xl/workbook.xml": "<workbook"}, "invalid_xlsx",
             "Malformed XLSX XML in xl/workbook.xml"),
            ("bad-sheet.xlsx", dict(valid_workbook, **{"xl/worksheets/sheet1.xml": "<worksheet><sheetData>"}),
             "invalid_xlsx", "Malformed XLSX worksheet XML in xl/worksheets/sheet1.xml"),
            ("empty-workbook.xlsx", {"xl/workbook.xml": xlsx_workbook("")}, "empty_input",
             "Workbook has no worksheets."),
        )
        for name, parts, code, message in cases:
            with self.subTest(name=name):
                result, _ = self.invoke("profile", self.write(name, xlsx_from_parts(parts)), ok=False)
                self.assertEqual(result["error"]["code"], code)
                self.assertIn(message, result["error"]["message"])

    def test_xlsx_target_normalization_nameless_and_default_sheets(self):
        parts = {
            "xl/workbook.xml": xlsx_workbook(
                '<sheet sheetId="0"/>'
                '<sheet name="Rooted" sheetId="1" r:id="rId1"/>'
                '<sheet name="Relative" sheetId="2" r:id="rId2"/>'
                '<sheet name="Defaulted" sheetId="3"/>'),
            "xl/_rels/workbook.xml.rels": xlsx_relationships((
                ("rId1", "/xl/worksheets/sheet1.xml"),
                ("rId2", "../xl/./worksheets/sheet2.xml"),
            )),
            "xl/worksheets/sheet1.xml": xlsx_sheet(
                '<row r="1"><c r="A1" t="inlineStr"><is><t>h</t></is></c></row>'
                '<row r="2"><c r="A2"><v>1</v></c></row>'),
            "xl/worksheets/sheet2.xml": xlsx_sheet(
                '<row r="1"><c r="A1" t="inlineStr"><is><t>h</t></is></c></row>'
                '<row r="2"><c r="A2"><v>2</v></c></row>'),
            "xl/worksheets/sheet3.xml": xlsx_sheet(
                '<row r="1"><c r="A1" t="inlineStr"><is><t>h</t></is></c></row>'
                '<row r="2"><c r="A2"><v>3</v></c></row>'),
        }
        path = self.write("targets.xlsx", xlsx_from_parts(parts))
        result, _ = self.invoke("profile", path)
        self.assertEqual(result["sheets"], ["Rooted", "Relative", "Defaulted"])
        self.assertEqual(result["sheet"], "Rooted")
        self.assertEqual(result["columns"][0]["top_values"][0]["value"], "1")
        for name, expected in (("Rooted", 1), ("Relative", 2), ("Defaulted", 3)):
            with self.subTest(sheet=name):
                sample, _ = self.invoke("sample", path, "--sheet", name, "--n", "5")
                self.assertEqual(sample["rows"], [{"h": expected}])

    def test_xlsx_cell_variant_values(self):
        variants = xlsx_sheet(
            '<row r="1">'
            '<c r="A1" t="inlineStr"><is><t>a</t></is></c><c r="B1" t="inlineStr"><is><t>b</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>c</t></is></c><c r="D1" t="inlineStr"><is><t>d</t></is></c>'
            '<c r="E1" t="inlineStr"><is><t>e</t></is></c><c r="F1" t="inlineStr"><is><t>f</t></is></c>'
            '<c r="G1" t="inlineStr"><is><t>g</t></is></c><c r="H1" t="inlineStr"><is><t>h</t></is></c>'
            '<c r="I1" t="inlineStr"><is><t>i</t></is></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"/><c r="B2"><v/></c><c r="C2"><v>abc</v></c>'
            '<c r="D2"><v>12abc</v></c><c r="E2" t="s"/><c r="F2" t="s"><v>x</v></c>'
            '<c r="G2" t="b"><v>maybe</v></c><c r="H2" t="d"><v>2024-01-02</v></c>'
            '<other/><c r="J2"><v>5</v></c></row>'
            '<row r="3"><c><v>7</v></c><c t="inlineStr"><is><t>z</t></is></c></row>')
        parts = {
            "xl/workbook.xml": xlsx_workbook('<sheet name="S" sheetId="1" r:id="rId1"/>'),
            "xl/_rels/workbook.xml.rels": xlsx_relationships((("rId1", "worksheets/sheet1.xml"),)),
            "xl/worksheets/sheet1.xml": variants,
        }
        path = self.write("variants.xlsx", xlsx_from_parts(parts))
        sample, _ = self.invoke("sample", path, "--n", "10", "--cell-chars", "8192")
        self.assertEqual(sample["rows"], [
            {"a": "", "b": None, "c": "abc", "d": "12abc", "e": None, "f": None,
             "g": None, "h": "2024-01-02", "i": None},
            {"a": 7, "b": "z", "c": None, "d": None, "e": None, "f": None,
             "g": None, "h": None, "i": None},
        ])
        self.assertEqual(sample["cells_truncated"], 1)

    def test_xlsx_number_falls_back_to_text(self):
        from lib.source import _xlsx_number
        self.assertEqual(_xlsx_number("42"), 42)
        self.assertEqual(_xlsx_number("12abc"), "12abc")
        self.assertEqual(_xlsx_number("1e999"), "1e999")
        self.assertIsNone(_xlsx_number("  "))
        digits = "1" * 5000
        if hasattr(sys, "set_int_max_str_digits"):
            previous = sys.get_int_max_str_digits()
            sys.set_int_max_str_digits(640)
            try:
                self.assertEqual(_xlsx_number(digits), digits)
            finally:
                sys.set_int_max_str_digits(previous)

    def test_xlsx_column_reference_beyond_256_columns_is_resource_limit(self):
        parts = {
            "xl/workbook.xml": xlsx_workbook('<sheet name="S" sheetId="1" r:id="rId1"/>'),
            "xl/_rels/workbook.xml.rels": xlsx_relationships((("rId1", "worksheets/sheet1.xml"),)),
            "xl/worksheets/sheet1.xml": xlsx_sheet(
                '<row r="1"><c r="A1" t="inlineStr"><is><t>a</t></is></c></row>'
                '<row r="2"><c r="IW2"><v>9</v></c></row>'),
        }
        path = self.write("wide-sheet.xlsx", xlsx_from_parts(parts))
        result, _ = self.invoke("profile", path, ok=False)
        self.assertEqual(result["error"]["code"], "resource_limit")
        self.assertIn("256-column", result["error"]["message"])

    def test_xlsx_local_header_mismatch_reports_unreadable_workbook(self):
        parts = {
            "xl/workbook.xml": xlsx_workbook('<sheet name="S" sheetId="1" r:id="rId1"/>'),
            "xl/_rels/workbook.xml.rels": xlsx_relationships((("rId1", "worksheets/sheet1.xml"),)),
            "xl/worksheets/sheet1.xml": xlsx_sheet(
                '<row r="1"><c r="A1"><v>1</v></c></row>'),
        }
        data = bytearray(xlsx_from_parts(parts))
        # Corrupt only the first local file header name; the central directory keeps the real name.
        data[data.index(b"xl/workbook.xml")] = ord("X")
        result, _ = self.invoke("profile", self.write("mismatch.xlsx", bytes(data)), ok=False)
        self.assertEqual(result["error"]["code"], "invalid_xlsx")
        self.assertTrue(result["error"]["message"].startswith("Cannot read XLSX workbook:"))

    def test_xlsx_invalid_utf8_entry_names_are_structured_invalid_xlsx(self):
        data = xlsx_bytes((("S", '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c></row>'),))
        cases = (
            # The worksheet local header is decoded lazily while rows stream: the outer
            # fallback still reports a structured invalid_xlsx error.
            ("local-sheet.xlsx", "xl/worksheets/sheet1.xml", False, "Malformed XLSX XML:"),
            ("local-workbook.xlsx", "xl/workbook.xml", False, "Malformed XLSX XML in xl/workbook.xml:"),
            ("central-workbook.xlsx", "xl/workbook.xml", True, "Invalid XLSX ZIP archive:"),
        )
        for name, part, central, prefix in cases:
            with self.subTest(name=name):
                path = self.write(name, xlsx_with_invalid_utf8_name(data, part, central))
                result, _ = self.invoke("profile", path, ok=False)
                self.assertEqual(result["error"]["code"], "invalid_xlsx")
                self.assertTrue(result["error"]["message"].startswith(prefix), result["error"]["message"])

    def test_xlsx_gz_corrupt_deflate_stream_is_structured_invalid_xlsx(self):
        data = xlsx_bytes((("S", '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c></row>'),))
        path = self.write("broken-stream.xlsx.gz", corrupt_gzip_deflate(data))
        result, _ = self.invoke("profile", path, ok=False)
        self.assertEqual(result["error"]["code"], "invalid_xlsx")
        self.assertTrue(result["error"]["message"].startswith("Invalid XLSX ZIP archive:"), result["error"]["message"])
        self.assertIn("invalid block type", result["error"]["message"])

    def test_xlsx_entry_size_limits_are_enforced(self):
        from lib.common import DataError
        from lib.source import _XlsxReader, _xlsx_info

        class OversizedInfo:
            file_size = 64 * 1024 * 1024 + 1

        class Archive:
            def getinfo(self, name):
                return OversizedInfo()

        with self.assertRaises(DataError) as error:
            _xlsx_info(Archive(), "xl/workbook.xml")
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("64 MiB", str(error.exception))

        class HugeChunk:
            def __len__(self):
                return 64 * 1024 * 1024 + 1

        class HugeStream:
            def read(self, size=-1):
                return HugeChunk()

        reader = _XlsxReader(HugeStream(), "xl/worksheets/sheet1.xml")
        with self.assertRaises(DataError) as error:
            reader.read(1024 * 1024)
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("decompressed", str(error.exception))

        class MemoryErrorStream:
            def read(self, size=-1):
                raise MemoryError("out of memory")

        reader = _XlsxReader(MemoryErrorStream(), "xl/worksheets/sheet1.xml")
        with self.assertRaises(MemoryError):
            reader.read(1024 * 1024)

    def test_stdin_xlsx_bytes_are_read_from_memory(self):
        from lib.source import DataSource
        payload = xlsx_bytes((("Sheet1",
                               '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c></row>'
                               '<row r="2"><c r="A2"><v>1</v></c></row>'),))
        source = DataSource("-", fmt="xlsx", stdin_bytes=payload)
        self.assertIsNone(source.encoding)
        self.assertEqual(list(source.rows()), [{"id": 1}])
        self.assertEqual(source.sheets, ["Sheet1"])

    def test_csv_column_count_and_name_limits(self):
        wide = self.write("wide.csv", ",".join("c%d" % index for index in range(257)) + "\n"
                          + ",".join("1" for _ in range(257)) + "\n")
        result, _ = self.invoke("profile", wide, ok=False)
        self.assertEqual(result["error"]["code"], "resource_limit")
        self.assertIn("256-column", result["error"]["message"])
        long_name = self.write("long-name.csv", "k" * 1025 + "\n1\n")
        result, _ = self.invoke("profile", long_name, ok=False)
        self.assertEqual(result["error"]["code"], "resource_limit")
        self.assertIn("1024 characters", result["error"]["message"])

    def test_csv_physical_line_over_4_mib_is_resource_limit(self):
        from lib.common import MAX_RECORD
        path = self.write("long-line.csv", "a" * (MAX_RECORD + 10) + "\n1\n")
        result, _ = self.invoke("profile", path, ok=False, timeout=120)
        self.assertEqual(result["error"]["code"], "resource_limit")
        self.assertIn("4 MiB", result["error"]["message"])
        from lib.common import DataError
        from lib.source import DataSource
        with self.assertRaises(DataError) as error:
            DataSource(path).read_csv_headers()
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("4 MiB", str(error.exception))

    def test_read_csv_headers_empty_non_csv_and_malformed(self):
        from lib.common import DataError
        from lib.source import DataSource
        self.assertEqual(DataSource(self.write("empty.csv", "")).read_csv_headers(), [])
        self.assertEqual(DataSource(self.write("ok.csv", "a,a,\n1,2,3\n")).read_csv_headers(),
                         ["a", "a_2", "column_3"])
        self.assertIsNone(DataSource(self.write("records.jsonl", '{"a":1}\n')).read_csv_headers())
        with self.assertRaises(DataError) as error:
            DataSource(self.write("broken-header.csv", '"unclosed\n')).read_csv_headers()
        self.assertEqual(error.exception.code, "input_error")
        self.assertIn("Cannot read CSV header", str(error.exception))

    def test_csv_unterminated_quote_row_is_skipped_as_malformed(self):
        path = self.write("unterminated.csv", 'a,b\n1,"unterminated\n')
        result, _ = self.invoke("profile", path, timeout=60)
        self.assertEqual(result["row_count"], 0)
        self.assertEqual(result["malformed_rows"], 1)
        self.assertIn("Malformed CSV records were skipped.", result["warnings"])

    def test_csv_blank_lines_are_skipped(self):
        path = self.write("blank-lines.csv", "a\n1\n\n2\n")
        result, _ = self.invoke("profile", path)
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(result["malformed_rows"], 0)
        self.assertEqual(self.invoke("sample", path, "--n", "5")[0]["rows"], [{"a": "1"}, {"a": "2"}])

    def test_jsonl_blank_lines_are_skipped(self):
        path = self.write("blank-lines.jsonl", '{"a":1}\n\n{"a":2}\n')
        result, _ = self.invoke("profile", path)
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(result["malformed_rows"], 0)

    def test_json_column_name_exceeding_1024_characters_is_resource_limit(self):
        path = self.write("long-key.jsonl", '{"' + "k" * 1025 + '":1}\n')
        result, _ = self.invoke("profile", path, ok=False)
        self.assertEqual(result["error"]["code"], "resource_limit")
        self.assertIn("1024 characters", result["error"]["message"])

    def test_log_format_rows_are_unsupported(self):
        path = self.write("app.log", "2026-01-01 INFO ready\n")
        result, _ = self.invoke("sample", path, "--n", "1", ok=False)
        self.assertEqual(result["error"]["code"], "unsupported_operation")
        self.assertIn("profile or logs", result["error"]["message"])

    def test_parquet_column_count_limit(self):
        from lib.common import DataError
        from lib.source import DataSource
        path = self.write("wide.parquet", "fake")
        description = [("c%d" % index, None) for index in range(257)]
        with patch("lib.source.importlib.import_module", return_value=FakeDuckDB(description, [])):
            with self.assertRaises(DataError) as error:
                list(DataSource(path).rows())
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("256-column", str(error.exception))

    def test_sqlite_wide_table_rows_are_rejected(self):
        from lib.common import DataError
        from lib.source import DataSource
        path = self.directory / "wide.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE wide (%s)" % ",".join("c%d" % index for index in range(257)))
        with self.assertRaises(DataError) as error:
            list(DataSource(path, table="wide").rows())
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("256-column", str(error.exception))
