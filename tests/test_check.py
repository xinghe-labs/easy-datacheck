import io
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing, redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from support import CLI, CliCase
from lib.cli import main

XLSX_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
XLSX_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XLSX_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def xlsx_bytes(sheets):
    """Build a minimal multi-sheet XLSX archive using inline strings."""
    workbook = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                '<workbook xmlns="%s" xmlns:r="%s"><sheets>' % (XLSX_MAIN, XLSX_REL)]
    relationships = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                     '<Relationships xmlns="%s">' % XLSX_PKG_REL]
    for index, (name, _) in enumerate(sheets, 1):
        workbook.append('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (name, index, index))
        relationships.append('<Relationship Id="rId%d" Type="%s/worksheet" Target="worksheets/sheet%d.xml"/>'
                             % (index, XLSX_REL, index))
    workbook.append("</sheets></workbook>")
    relationships.append("</Relationships>")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", "".join(workbook))
        archive.writestr("xl/_rels/workbook.xml.rels", "".join(relationships))
        for index, (_, rows) in enumerate(sheets, 1):
            archive.writestr(
                "xl/worksheets/sheet%d.xml" % index,
                '<?xml version="1.0"?><worksheet xmlns="%s"><sheetData>%s</sheetData></worksheet>'
                % (XLSX_MAIN, rows))
    return buffer.getvalue()


def inline_row(number, values):
    cells = []
    for index, value in enumerate(values):
        column = chr(65 + index)
        reference = "%s%d" % (column, number)
        if value is None:
            continue
        if isinstance(value, bool):
            cells.append('<c r="%s" t="b"><v>%s</v></c>' % (reference, "1" if value else "0"))
        elif isinstance(value, (int, float)):
            cells.append('<c r="%s"><v>%s</v></c>' % (reference, value))
        else:
            cells.append('<c r="%s" t="inlineStr"><is><t>%s</t></is></c>' % (reference, value))
    return '<row r="%d">%s</row>' % (number, "".join(cells))


class TestCheck(CliCase):
    def run_check(self, *arguments, expected=0):
        env = dict(os.environ, PYTHONIOENCODING="ascii", TMPDIR=str(self.directory),
                   TEMP=str(self.directory), TMP=str(self.directory))
        run = subprocess.run([sys.executable, "-B", str(CLI), "check", *map(str, arguments)],
                             cwd=self.directory, capture_output=True, encoding="utf-8",
                             env=env, timeout=20)
        self.assertEqual(run.returncode, expected, run.stderr + "\n" + run.stdout)
        payload = json.loads(run.stdout)
        self.assertEqual(payload["ok"], expected in (0, 1))
        if expected in (0, 1):
            self.assertEqual(run.stderr, "")
        return payload, run

    def rule_results(self, payload):
        return {item["check"]: item for item in payload["results"]}

    def test_rules_file_list_and_object_forms(self):
        path = self.write("orders.csv", "id,name,amount,code\n1,alice,10,A12\n2,bob,20,B34\n")
        rules = self.write("rules.json", json.dumps([
            {"check": "not_null", "column": "id"},
            {"check": "unique", "column": "id"},
            {"check": "type", "column": "amount", "value": "number"},
            {"check": "min", "column": "amount", "value": 0},
            {"check": "max", "column": "amount", "value": 100},
            {"check": "allowed", "column": "name", "values": ["alice", "bob"]},
            {"check": "regex", "column": "code", "pattern": "^[A-Z]\\d+$"},
            {"check": "required_columns", "columns": ["id", "name", "amount", "code"]},
            {"check": "min_rows", "value": 2},
            {"check": "max_rows", "value": 2},
        ]))
        payload, _ = self.run_check(path, "--rules", rules)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["total_rules"], 10)
        self.assertEqual(payload["passed_rules"], 10)
        self.assertEqual(payload["failed_rules"], 0)
        self.assertEqual(payload["scanned_rows"], 2)
        self.assertFalse(payload["truncated"])
        self.assertFalse(payload["strict_privacy"])
        self.assertTrue(all(item["passed"] for item in payload["results"]))
        self.assertEqual(payload["results"][0]["examples"], [])

        wrapped = self.write("wrapped.json", json.dumps({"rules": [{"check": "not_null", "column": "id"}]}))
        payload, _ = self.run_check(path, "--rules", wrapped)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["total_rules"], 1)

    def test_rule_shorthands_and_json_strings(self):
        path = self.write(
            "types.csv",
            "integer,decimal,flag,date,text\n1,1.5,true,2026-01-01,abc\n2,2.5,false,2026-01-02,def\n",
        )
        arguments = (
            "--rule", "not_null:integer",
            "--rule", "unique:integer",
            "--rule", "max_null_rate:integer:0",
            "--rule", "type:integer:int",
            "--rule", "type:decimal:number",
            "--rule", "type:integer:float",
            "--rule", "type:flag:bool",
            "--rule", "type:date:datetime",
            "--rule", "type:text:string",
            "--rule", "min:decimal:1.5",
            "--rule", "max:decimal:2.5",
            "--rule", "regex:text:^[a-z]+$",
            "--rule", "regex:date:\\d{4}-01",
            "--rule", "allowed:text:abc,def",
            "--rule", "required_columns:integer,decimal,flag",
            "--rule", '{"check":"min_rows","value":"1"}',
            "--rule", '{"check":"max_rows","value":2}',
        )
        payload, _ = self.run_check(path, *arguments)
        self.assertTrue(payload["passed"], payload)
        self.assertEqual(payload["total_rules"], 17)
        self.assertEqual(payload["failed_rules"], 0)

    def test_violations_exit_one_with_bounded_examples(self):
        path = self.write(
            "bad.csv",
            "id,name,amount\n1,alice,10\n2,bob,-5\n2,carol,-4\n3,dave,-3\n4,erin,-2\n5,frank,-1\n",
        )
        payload, run = self.run_check(
            path,
            "--rule", "unique:id",
            "--rule", "min:amount:0",
            "--rule", "allowed:amount:10",
            "--max-examples", "2",
            expected=1,
        )
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["total_rules"], 3)
        self.assertEqual(payload["passed_rules"], 0)
        self.assertEqual(payload["failed_rules"], 3)
        self.assertEqual(payload["scanned_rows"], 6)
        self.assertFalse(payload["truncated"])
        self.assertEqual(run.stderr, "")
        self.assertIn('"ok":true', run.stdout)
        results = self.rule_results(payload)
        self.assertEqual(results["unique"]["failed_rows"], 1)
        self.assertEqual(len(results["unique"]["examples"]), 1)
        self.assertEqual(results["unique"]["examples"][0]["row"], 3)
        self.assertEqual(results["unique"]["examples"][0]["value"], "2")
        self.assertEqual(results["min"]["failed_rows"], 5)
        self.assertEqual(len(results["min"]["examples"]), 2)
        self.assertEqual(results["allowed"]["failed_rows"], 5)
        self.assertEqual(len(results["allowed"]["examples"]), 2)
        self.assertFalse(results["allowed"]["examples_suppressed"])
        for item in results.values():
            self.assertLessEqual(len(item["examples"]), 2)

    def test_secret_column_examples_are_redacted(self):
        path = self.write("secrets.csv", "id,password\n1,sk-live-abcdefghijklmnop\n2,ok\n")
        payload, run = self.run_check(path, "--rule", "allowed:password:ok", expected=1)
        self.assertEqual(payload["failed_rules"], 1)
        item = payload["results"][0]
        self.assertEqual(item["failed_rows"], 1)
        self.assertEqual(item["examples"], [{"row": 1, "value": "[REDACTED]"}])
        self.assertNotIn("sk-live-abcdefghijklmnop", run.stdout)

    def test_strict_privacy_and_zero_examples_suppress_values(self):
        path = self.write("privacy.csv", "amount\n-5\n-9\n")
        for arguments in (("--strict-privacy",), ("--max-examples", "0")):
            with self.subTest(arguments=arguments):
                payload, run = self.run_check(path, "--rule", "min:amount:0", *arguments, expected=1)
                item = payload["results"][0]
                self.assertEqual(item["examples"], [])
                self.assertTrue(item["examples_suppressed"])
                self.assertEqual(item["failed_rows"], 2)
                rendered = json.dumps(payload["results"], ensure_ascii=False)
                self.assertNotIn("-5", rendered)
                self.assertNotIn("-9", rendered)
        payload, run = self.run_check(path, "--rule", "min:amount:0", "--max-examples", "1", expected=1)
        self.assertEqual(payload["results"][0]["examples"], [{"row": 1, "value": "-5"}])
        self.assertFalse(payload["results"][0]["examples_suppressed"])

    def test_propose_rules_feed_back_into_check(self):
        path = self.write(
            "propose.csv",
            "id,name,amount,flag,date\n"
            "1,alice,10.5,true,2026-01-01\n"
            "2,bob,20.5,false,2026-01-02\n"
            "3,alice,,true,2026-01-03\n",
        )
        payload, _ = self.run_check(path, "--propose")
        self.assertEqual(payload["mode"], "propose")
        self.assertEqual(payload["scanned_rows"], 3)
        self.assertFalse(payload["truncated"])
        self.assertFalse(payload["strict_privacy"])
        self.assertEqual(payload["rule_count"], len(payload["rules"]))
        checks = [rule["check"] for rule in payload["rules"]]
        self.assertIn("required_columns", checks)
        self.assertIn("min_rows", checks)
        self.assertIn("unique", checks)
        self.assertIn("min", checks)
        self.assertIn("max", checks)
        self.assertIn("max_null_rate", checks)
        self.assertIn("allowed", checks)
        rules_file = self.write("proposed-rules.json", json.dumps(payload["rules"]))
        checked, _ = self.run_check(path, "--rules", rules_file)
        self.assertTrue(checked["passed"])
        self.assertEqual(checked["total_rules"], payload["rule_count"])
        self.assertEqual(checked["failed_rules"], 0)

    def test_propose_rules_strict_privacy(self):
        path = self.write(
            "propose-privacy.csv",
            "id,amount,secret\n1,10.5,x\n2,20.5,y\n",
        )
        payload, _ = self.run_check(path, "--propose", "--strict-privacy")
        self.assertTrue(payload["strict_privacy"])
        self.assertEqual(payload["mode"], "propose")
        checks = [rule["check"] for rule in payload["rules"]]
        self.assertNotIn("min", checks)
        self.assertNotIn("max", checks)
        self.assertNotIn("allowed", checks)
        self.assertNotIn("10.5", json.dumps(payload["rules"]))
        self.assertNotIn("20.5", json.dumps(payload["rules"]))
        rules_file = self.write("proposed-privacy-rules.json", json.dumps(payload["rules"]))
        checked, _ = self.run_check(path, "--rules", rules_file, "--strict-privacy")
        self.assertTrue(checked["passed"])

    def test_propose_rules_skip_inferences_the_sample_cannot_support(self):
        path = self.write(
            "propose-sampled.csv",
            "id,label,amount\n1,alpha,10\n2,beta,20\n3,gamma,30\n",
        )
        payload, _ = self.run_check(path, "--propose")
        self.assertFalse(payload["truncated"])
        self.assertTrue(payload["inference"]["sample_complete"])
        checks = [rule["check"] for rule in payload["rules"]]
        self.assertIn("unique", checks)  # id is a key-shaped name
        self.assertEqual([rule["column"] for rule in payload["rules"] if rule["check"] == "unique"], ["id"])
        self.assertTrue(any("unique was not proposed" in warning and "label" in warning
                            for warning in payload["warnings"]))
        sampled, _ = self.run_check(path, "--propose", "--max-scan-rows", "2")
        self.assertTrue(sampled["truncated"])
        self.assertFalse(sampled["inference"]["sample_complete"])
        self.assertFalse(sampled["inference"]["bounds_from_sample"])
        checks = [rule["check"] for rule in sampled["rules"]]
        for skipped in ("min", "max", "allowed"):
            self.assertNotIn(skipped, checks)
        self.assertTrue(any("min, max and allowed rules were omitted" in warning
                            for warning in sampled["warnings"]))

    def test_propose_rules_round_trip_for_large_integers_and_long_dimensions(self):
        long_value = "x" * 260
        path = self.write(
            "propose-large.csv",
            "id,amount,label\n"
            "1,99999999999999999999," + long_value + "\n"
            "2,9223372036854775809,short\n"
            "3,10," + long_value + "\n",
        )
        payload, _ = self.run_check(path, "--propose")
        rules = payload["rules"]
        bounds = {rule["column"]: rule["value"] for rule in rules if rule["check"] in ("min", "max")}
        self.assertEqual(bounds["amount"], 99999999999999999999)
        self.assertEqual(bounds["id"], 3)
        self.assertNotIn("allowed", [rule["check"] for rule in rules])
        self.assertTrue(any("allowed was not proposed for label" in warning for warning in payload["warnings"]))
        rules_file = self.write("proposed-large.json", json.dumps(rules))
        checked, _ = self.run_check(path, "--rules", rules_file)
        self.assertTrue(checked["passed"])
        self.assertEqual(checked["failed_rules"], 0)
        wide, _ = self.run_check(path, "--propose", "--cell-chars", "512")
        allowed = [rule for rule in wide["rules"] if rule["check"] == "allowed"]
        self.assertEqual(len(allowed), 1)
        self.assertIn(long_value, allowed[0]["values"])
        wide_file = self.write("proposed-wide.json", json.dumps(wide["rules"]))
        checked, _ = self.run_check(path, "--rules", wide_file, "--cell-chars", "512")
        self.assertTrue(checked["passed"])

    def test_propose_skips_columns_with_names_longer_than_cell_chars(self):
        long_name = "customer_" + "x" * 30
        path = self.write("propose-long-name.csv", long_name + ",id\nvalue,1\nother,2\n")
        payload, _ = self.run_check(path, "--propose", "--cell-chars", "16")
        rules = payload["rules"]
        self.assertEqual(rules[0], {"check": "required_columns", "columns": ["id"]})
        self.assertNotIn(long_name, json.dumps(rules))
        self.assertTrue(any(warning.startswith("Rules for 1 col") for warning in payload["warnings"]))
        wide, _ = self.run_check(path, "--propose")
        self.assertIn(long_name, json.dumps(wide["rules"]))
        wide_file = self.write("proposed-long-name.json", json.dumps(wide["rules"]))
        checked, _ = self.run_check(path, "--rules", wide_file)
        self.assertTrue(checked["passed"])
        self.assertEqual(checked["failed_rules"], 0)

    def test_propose_omits_redacted_allowed_values(self):
        path = self.write(
            "propose-redact.csv",
            "id,label\n1,alpha\n2,alpha\n3,beta\n4,beta\n5,Bearer abcdef123\n6,Bearer abcdef123\n",
        )
        payload, _ = self.run_check(path, "--propose")
        rules = payload["rules"]
        self.assertNotIn("allowed", [rule["check"] for rule in rules])
        self.assertTrue(any("would be redacted" in warning for warning in payload["warnings"]))
        self.assertNotIn("Bearer [REDACTED]", json.dumps(rules))

    def test_unknown_column_message_keeps_available_columns_with_long_names(self):
        columns = "id," + ",".join("column_with_a_fairly_long_name_%02d" % index for index in range(30))
        path = self.write("wide.csv", columns + "\n" + ",".join("1" for _ in range(31)) + "\n")
        payload, _ = self.run_check(path, "--rule", "not_null:" + "z" * 80, "--rule", "unique:" + "q" * 80,
                                    expected=2)
        message = payload["error"]["message"]
        self.assertIn("Available columns: id", message)
        self.assertLessEqual(len(message), 200)

    def test_propose_conflicts_with_rule_options(self):
        path = self.write("data.csv", "id\n1\n")
        payload, run = self.run_check(path, "--propose", "--rule", "not_null:id", expected=2)
        self.assertEqual(payload["error"]["code"], "conflicting_options")
        self.assertIn("conflicting_options", run.stderr)
        payload, _ = self.run_check(path, "--propose", "--rules", self.directory / "missing.json", expected=2)
        self.assertEqual(payload["error"]["code"], "conflicting_options")

    def test_invalid_rules_exit_two(self):
        path = self.write("data.csv", "id\n1\n")
        cases = {
            "bogus:id": "invalid_rule",
            "regex:id:(": "invalid_rule",
            "max_null_rate:id:2": "invalid_rule",
            "type:id:weird": "invalid_rule",
            "min:id:abc": "invalid_rule",
            "allowed:id:": "invalid_rule",
            "required_columns:": "invalid_rule",
            "min_rows:abc": "invalid_rule",
            '{"check":': "invalid_rule",
            '{"check":"not_null"}': "invalid_rule",
            '["not_null"]': "invalid_rule",
        }
        for spec, code in cases.items():
            with self.subTest(spec=spec):
                payload, run = self.run_check(path, "--rule", spec, expected=2)
                self.assertEqual(payload["error"]["code"], code)
                self.assertIn("invalid_rule", run.stderr)
        broken = self.write("broken.json", "{not json")
        payload, _ = self.run_check(path, "--rules", broken, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        no_rules = self.write("no-rules.json", '{"other": []}')
        payload, _ = self.run_check(path, "--rules", no_rules, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        empty = self.write("empty-rules.json", '{"rules": []}')
        payload, _ = self.run_check(path, "--rules", empty, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")

    def test_missing_rules_and_bad_paths_exit_two(self):
        path = self.write("data.csv", "id\n1\n")
        payload, _ = self.run_check(path, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_arguments")
        self.assertIn("Specify --rules or at least one --rule.", payload["error"]["message"])
        payload, _ = self.run_check(path, "--rules", self.directory / "missing.json", expected=2)
        self.assertEqual(payload["error"]["code"], "file_not_found")
        payload, _ = self.run_check(self.directory / "missing.csv", "--rule", "not_null:id", expected=2)
        self.assertEqual(payload["error"]["code"], "file_not_found")
        payload, _ = self.run_check(path, "--rule", "not_null:id", "--max-examples", "6", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_arguments")

    def test_unknown_rule_columns_exit_two(self):
        path = self.write("unknown.csv", "id,email,age\n1,a@x.com,30\n2,b@y.com,-5\n")
        cases = {
            "not_null:nope": "not_null",
            "unique:nope": "unique",
            "max_null_rate:nope:0.5": "max_null_rate",
            "type:nope:int": "type",
            "min:nope:0": "min",
            "max:nope:0": "max",
            "regex:nope:^a": "regex",
            "allowed:nope:a,b": "allowed",
            '{"check":"not_null","column":"nope"}': "not_null",
            '{"name":"unique","column":"nope"}': "unique",
        }
        for spec, check in cases.items():
            with self.subTest(spec=spec):
                payload, run = self.run_check(path, "--rule", spec, expected=2)
                self.assertEqual(payload["error"]["code"], "invalid_rule")
                message = payload["error"]["message"]
                self.assertIn(check, message)
                self.assertIn('"nope"', message)
                self.assertIn("Available columns: id, email, age", message)
                self.assertNotIn("results", payload)
                self.assertNotIn("passed", payload)
                self.assertIn("invalid_rule", run.stderr)

    def test_unknown_column_in_rules_file_exit_two(self):
        path = self.write("rules-unknown.csv", "id,email\n1,a@x.com\n")
        rules = self.write("unknown-rules.json", json.dumps([
            {"check": "not_null", "column": "id"},
            {"check": "unique", "column": "missing_id"},
        ]))
        payload, run = self.run_check(path, "--rules", rules, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        message = payload["error"]["message"]
        self.assertIn("Rule 2 (unique)", message)
        self.assertIn('"missing_id"', message)
        self.assertIn("Available columns: id, email", message)
        self.assertIn("invalid_rule", run.stderr)
        payload, _ = self.run_check(path, "--rules", rules, "--rule", "not_null:id", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        wrapped = self.write("wrapped-unknown.json", json.dumps(
            {"rules": [{"check": "type", "column": "nope", "value": "int"}]}))
        payload, _ = self.run_check(path, "--rules", wrapped, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn('"nope"', payload["error"]["message"])

    def test_known_columns_keep_rule_failure_exit_one(self):
        path = self.write("emails.csv", "id,email,age\n1,a@x.com,30\n2,b@y.com,-5\n3,,200\n")
        payload, run = self.run_check(path, "--rule", "not_null:email", expected=1)
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["total_rules"], 1)
        self.assertEqual(payload["failed_rules"], 1)
        self.assertEqual(payload["results"][0]["column"], "email")
        self.assertEqual(payload["results"][0]["failed_rows"], 1)
        self.assertEqual(run.stderr, "")
        self.assertIn('"ok":true', run.stdout)
        payload, run = self.run_check(
            path,
            "--rule", "not_null:id",
            "--rule", "type:age:int",
            "--rule", "max:age:1000",
            "--rule", "required_columns:id,email,age",
        )
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["failed_rules"], 0)
        self.assertEqual(run.stderr, "")

    def test_unknown_column_message_is_bounded(self):
        names = ["c" + str(index) for index in range(1, 26)]
        wide = self.write("wide.csv", ",".join(names) + "\n" + ",".join(["1"] * len(names)) + "\n")
        payload, _ = self.run_check(wide, "--rule", "not_null:nope", expected=2)
        message = payload["error"]["message"]
        self.assertIn("Available columns: c1, c2,", message)
        self.assertIn("(and 5 more columns)", message)
        self.assertLessEqual(len(message), 190)
        self.assertNotIn("c21", message)
        self.assertNotIn("c25", message)
        narrow = self.write("narrow.csv", "id,email\n1,a@x.com\n")
        payload, _ = self.run_check(narrow, "--rule", "not_null:nope", expected=2)
        self.assertIn("Available columns: id, email", payload["error"]["message"])
        self.assertNotIn("more column", payload["error"]["message"])
        header_only = self.write("header-only.csv", "id,email\n")
        payload, _ = self.run_check(header_only, "--rule", "not_null:email")
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["scanned_rows"], 0)
        # An input with no columns at all cannot satisfy a column rule.
        empty = self.write("empty.jsonl", "")
        payload, _ = self.run_check(empty, "--rule", "not_null:id", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("Available columns: (none)", payload["error"]["message"])
        payload, _ = self.run_check(empty, "--rule", "min_rows:0")
        self.assertTrue(payload["passed"])

    def test_multiple_unknown_columns_are_summarized(self):
        path = self.write("multi.csv", "id\n1\n")
        arguments = []
        for index in range(1, 8):
            arguments.extend(("--rule", "not_null:nope" + str(index)))
        payload, _ = self.run_check(path, *arguments, expected=2)
        message = payload["error"]["message"]
        self.assertIn('Rule 1 (not_null): unknown column "nope1"', message)
        self.assertIn('Rule 2 (not_null): unknown column "nope2"', message)
        self.assertNotIn("nope3", message)
        self.assertIn("5 more rule(s) reference unknown columns", message)
        self.assertNotIn("nope6", message)
        self.assertNotIn("nope7", message)
        self.assertIn("Available columns: id", message)
        self.assertLessEqual(len(message), 190)

    def test_unknown_column_across_input_formats(self):
        jsonl = self.write("rows.jsonl", '{"id":1,"email":"a@x.com"}\n{"id":2,"email":"b@y.com"}\n')
        payload, _ = self.run_check(jsonl, "--rule", "not_null:nope", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("Available columns: id, email", payload["error"]["message"])
        payload, _ = self.run_check(jsonl, "--rule", "not_null:email")
        self.assertTrue(payload["passed"])
        tsv = self.write("rows.tsv", "id\temail\n1\ta@x.com\n")
        payload, _ = self.run_check(tsv, "--rule", "unique:nope", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        database = self.database()
        payload, _ = self.run_check(database, "--table", "users", "--rule", "not_null:nope", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("Available columns: id, name, score", payload["error"]["message"])
        payload, _ = self.run_check(database, "--table", "users", "--rule", "not_null:name", expected=1)
        self.assertEqual(payload["failed_rules"], 1)
        orders = "".join((inline_row(1, ["id", "amount"]), inline_row(2, [1, 10.5])))
        book = self.write("book.xlsx", xlsx_bytes((("Orders", orders),)))
        payload, _ = self.run_check(book, "--sheet", "Orders", "--rule", "type:nope:number", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("Available columns: id, amount", payload["error"]["message"])
        payload, _ = self.run_check(book, "--sheet", "Orders", "--rule", "type:amount:number")
        self.assertTrue(payload["passed"])

    def test_jsonl_late_column_is_not_a_rule_error(self):
        path = self.write("sparse.jsonl", '{"id":1}\n{"id":2,"email":"b@y.com"}\n')
        payload, _ = self.run_check(path, "--rule", "not_null:id")
        self.assertTrue(payload["passed"])
        payload, _ = self.run_check(path, "--rule", "not_null:email", expected=1)
        item = payload["results"][0]
        self.assertEqual(item["column"], "email")
        self.assertEqual(item["failed_rows"], 1)
        self.assertEqual(payload["scanned_rows"], 2)
        self.assertFalse(payload["passed"])
        array = self.write("rows.json", '[{"id":1},{"id":2,"email":"b@y.com"}]')
        payload, _ = self.run_check(array, "--rule", "not_null:email", expected=1)
        self.assertEqual(payload["results"][0]["column"], "email")
        payload, _ = self.run_check(array, "--rule", "not_null:nope", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("Available columns: id, email", payload["error"]["message"])

    def test_unknown_column_is_unverified_when_scan_is_truncated(self):
        path = self.write("truncated.jsonl", '{"id":1}\n{"id":2}\n{"id":3}\n')
        payload, _ = self.run_check(
            path, "--rule", "not_null:nope", "--max-scan-rows", "1", expected=1)
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["unverified_columns"], ["nope"])
        self.assertEqual(len(payload["warnings"]), 1)
        self.assertIn("not observed before the scan stopped at 1 rows: nope", payload["warnings"][0])
        self.assertIn("raise --max-scan-rows to verify", payload["warnings"][0])
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["results"][0]["column"], "nope")
        self.assertNotIn("error", payload)
        payload, _ = self.run_check(path, "--rule", "not_null:nope", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("Available columns: id", payload["error"]["message"])
        payload, _ = self.run_check(
            path, "--rule", "not_null:id", "--max-scan-rows", "1", expected=0)
        self.assertEqual(payload["unverified_columns"], [])
        self.assertEqual(payload["warnings"], [])
        self.assertTrue(payload["passed"])

    def test_unverified_value_rules_fail_even_when_a_lookahead_row_has_the_column(self):
        rows = ['{"id":1}', '{"id":2}', '{"id":3,"amount":12}']
        inputs = (("rows.jsonl", "\n".join(rows) + "\n"), ("rows.json", "[" + ",".join(rows) + "]"))
        rules = ("not_null:id", "unique:amount", "unique_raw:amount", "type:amount:number",
                 "min:amount:0", "required_columns:amount")
        rule_args = [argument for rule in rules for argument in ("--rule", rule)]
        for name, content in inputs:
            path = self.write(name, content)
            for cap in ("1", "2"):
                with self.subTest(name=name, cap=cap):
                    payload, _ = self.run_check(path, *rule_args, "--max-scan-rows", cap, expected=1)
                    self.assertFalse(payload["passed"])
                    self.assertEqual(set(payload["unverified_columns"]), {"amount"})
                    self.assertEqual(payload["failed_rules"], 5)
                    self.assertEqual(
                        [result["passed"] for result in payload["results"]],
                        [True, False, False, False, False, False],
                    )
                    self.assertEqual(payload["results"][-1]["missing_columns"], ["amount"])
                    self.assertEqual(payload["results"][1]["failed_rows"], 0)
            payload, _ = self.run_check(path, *rule_args)
            self.assertTrue(payload["passed"])
            self.assertEqual(payload["unverified_columns"], [])

    def test_unknown_column_does_not_change_aggregate_rules(self):
        path = self.write("agg.csv", "id\n1\n2\n")
        payload, _ = self.run_check(
            path,
            "--rule", "required_columns:id,nope",
            "--rule", "min_rows:1",
            "--rule", "max_rows:5",
            expected=1,
        )
        self.assertFalse(payload["results"][0]["passed"])
        self.assertEqual(payload["results"][0]["missing_columns"], ["nope"])
        self.assertTrue(payload["results"][1]["passed"])
        self.assertTrue(payload["results"][2]["passed"])
        self.assertEqual(payload["failed_rules"], 1)
        self.assertEqual(payload["total_rules"], 3)

    def test_rules_file_size_limit(self):
        path = self.write("data.csv", "id\n1\n")
        oversized = self.write("oversized-rules.json", "[" + " " * (1024 * 1024) + "]")
        payload, _ = self.run_check(path, "--rules", oversized, expected=2)
        self.assertEqual(payload["error"]["code"], "resource_limit")

    def test_rules_file_size_is_checked_before_reading(self):
        path = self.write("data.csv", "id\n1\n")
        oversized = self.write("oversized-pre-read.json", "[" + " " * (1024 * 1024) + "]")
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("lib.check.Path.read_bytes", side_effect=AssertionError("rules file was read")), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["check", str(path), "--rules", str(oversized), "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["code"], "resource_limit")

    def test_required_columns_row_bounds_and_truncation(self):
        path = self.write("five.csv", "id\n1\n2\n3\n4\n5\n")
        payload, _ = self.run_check(
            path,
            "--max-scan-rows", "2",
            "--rule", "required_columns:id,missing",
            "--rule", "min_rows:4",
            "--rule", "max_rows:2",
            "--rule", "max_rows:10",
            expected=1,
        )
        self.assertEqual(payload["scanned_rows"], 2)
        self.assertTrue(payload["truncated"])
        results = payload["results"]
        required = results[0]
        self.assertFalse(required["passed"])
        self.assertEqual(required["missing_columns"], ["missing"])
        self.assertEqual(required["failed_rows"], 1)
        minimum = results[1]
        self.assertFalse(minimum["passed"])
        self.assertEqual(minimum["failed_rows"], 2)
        capped = results[2]
        self.assertFalse(capped["passed"])
        self.assertTrue(capped["scan_truncated"])
        self.assertIn("exceeds max_rows", capped["note"])
        uncapped = results[3]
        self.assertTrue(uncapped["passed"])
        self.assertIn("may exceed max_rows", uncapped["note"])
        payload, _ = self.run_check(path, "--rule", "max_rows:4", expected=1)
        self.assertFalse(payload["results"][0]["passed"])
        self.assertEqual(payload["results"][0]["failed_rows"], 1)
        payload, _ = self.run_check(path, "--rule", "max_rows:5")
        self.assertTrue(payload["results"][0]["passed"])

    def test_max_null_rate_and_empty_dataset(self):
        path = self.write("nulls.csv", "id,value\n1,null\n2,n/a\n3,x\n")
        payload, _ = self.run_check(path, "--rule", "max_null_rate:value:0.5", expected=1)
        item = payload["results"][0]
        self.assertEqual(item["null_count"], 2)
        self.assertAlmostEqual(item["null_rate"], 2 / 3)
        self.assertFalse(item["passed"])
        self.assertEqual(item["failed_rows"], 2)
        payload, _ = self.run_check(path, "--rule", "max_null_rate:value:0.7")
        self.assertTrue(payload["results"][0]["passed"])
        empty = self.write("empty.csv", "value\n")
        payload, _ = self.run_check(empty, "--rule", "max_null_rate:value:0", "--rule", "min_rows:1", expected=1)
        self.assertEqual(payload["scanned_rows"], 0)
        rate, minimum = payload["results"]
        self.assertTrue(rate["passed"])
        self.assertEqual(rate["null_rate"], 0.0)
        self.assertFalse(minimum["passed"])
        self.assertEqual(minimum["failed_rows"], 1)

    def test_allowed_typed_matching(self):
        path = self.write("allowed.csv", "amount,flag\n1,true\n1.0,false\n2.5,true\n")
        payload, _ = self.run_check(
            path,
            "--rule", "allowed:amount:1,2.5",
            "--rule", "allowed:flag:true",
            expected=1,
        )
        amount, flag = payload["results"]
        self.assertTrue(amount["passed"])
        self.assertFalse(flag["passed"])
        self.assertEqual(flag["failed_rows"], 1)

    def test_allowed_strings_match_trimmed_and_case_insensitively(self):
        path = self.write("status.csv", "status,code\nOPEN,1\nopen,1.0\n Closed ,2\nOther,2\n")
        payload, _ = self.run_check(
            path,
            "--rule", "allowed:status:OPEN,closed",
            "--rule", "allowed:code:1,2",
            expected=1,
        )
        status, code = payload["results"]
        self.assertFalse(status["passed"])
        self.assertEqual(status["failed_rows"], 1)
        self.assertEqual(status["examples"], [{"row": 4, "value": "Other"}])
        self.assertTrue(code["passed"])

    def test_sqlite_table_and_xlsx_sheet(self):
        database = self.database()
        payload, _ = self.run_check(database, "--table", "users", "--rule", "not_null:name", expected=1)
        self.assertEqual(payload["table"], "users")
        self.assertEqual(payload["failed_rules"], 1)
        payload, _ = self.run_check(database, "--table", "users", "--rule", "not_null:id")
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["scanned_rows"], 3)

        orders = "".join((
            inline_row(1, ["id", "amount"]),
            inline_row(2, [1, 10.5]),
            inline_row(3, [2, 20]),
        ))
        people = "".join((
            inline_row(1, ["name", "city"]),
            inline_row(2, ["张三", "Beijing"]),
            inline_row(3, ["Bob", "London"]),
        ))
        book = self.write("book.xlsx", xlsx_bytes((("Orders", orders), ("People", people))))
        payload, _ = self.run_check(
            book, "--sheet", "Orders",
            "--rule", "type:amount:number",
            "--rule", "unique:id",
            "--rule", "max_rows:2",
        )
        self.assertEqual(payload["sheet"], "Orders")
        self.assertEqual(payload["sheets"], ["Orders", "People"])
        self.assertEqual(payload["scanned_rows"], 2)
        self.assertTrue(payload["passed"])
        payload, _ = self.run_check(book, "--sheet", "People", "--rule", "required_columns:name,city")
        self.assertTrue(payload["passed"])
        payload, _ = self.run_check(book, "--sheet", "Missing", "--rule", "not_null:name", expected=2)
        self.assertEqual(payload["error"]["code"], "unknown_sheet")

    def test_release_raw_unique_preserves_literal_ids_without_changing_typed_unique(self):
        csv_path = self.write('key-identities.csv', 'id\n001\n1\n')
        typed, _ = self.run_check(csv_path, '--rule', 'unique:id', expected=1)
        self.assertEqual(typed['results'][0]['failed_rows'], 1)
        raw, _ = self.run_check(csv_path, '--rule', 'unique_raw:id', '--require-complete')
        self.assertTrue(raw['passed'])
        compared, _ = self.invoke('diff', csv_path, csv_path, '--key', 'id', '--require-complete')
        self.assertTrue(compared['key_comparison_complete'])

        json_path = self.write('key-identities.jsonl', '{"id":"1"}\n{"id":1}\n{"id":true}\n{"id":" 1 "}\n')
        rules = self.write('raw-rules.json', '[{"check":"unique_raw","column":"id"}]')
        raw, _ = self.run_check(json_path, '--rules', rules)
        self.assertTrue(raw['passed'])
        compared, _ = self.invoke('diff', json_path, json_path, '--key', 'id', '--require-complete')
        self.assertTrue(compared['key_comparison_complete'])

    def test_release_raw_unique_skips_missing_but_not_literal_null_text(self):
        path = self.write('raw-duplicates.jsonl',
                          '{"id":null}\n{"id":"  "}\n{}\n{"id":"null"}\n{"id":"null"}\n{"id":1}\n{"id":1}\n')
        raw, _ = self.run_check(path, '--rule', 'unique_raw:id', expected=1)
        result = raw['results'][0]
        self.assertEqual(result['failed_rows'], 2)
        self.assertEqual(result['examples'], [{'row': 5, 'value': 'null'}, {'row': 7, 'value': 1}])
        compared, _ = self.invoke('diff', path, path, '--key', 'id')
        self.assertEqual(compared['missing_key_rows_left'], 3)
        self.assertEqual(compared['duplicate_key_rows_left'], result['failed_rows'])

    def test_unique_memory_budget(self):
        from lib.check import check_source
        from lib.common import DataError
        from lib.source import DataSource

        path = self.write("many.csv", "id\n" + "".join(str(index) + "\n" for index in range(20)))
        args = SimpleNamespace(rules=None, rule=["unique:id"], max_scan_rows=100,
                               max_examples=3, cell_chars=200, strict_privacy=False)
        with patch("lib.check.UNIQUE_BYTES", 256):
            with self.assertRaises(DataError) as error:
                check_source(DataSource(path), args)
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("32 MiB", str(error.exception))

    def test_cell_chars_limit_example_values(self):
        path = self.write("long.csv", "text\n" + "x" * 500 + "\n")
        payload, _ = self.run_check(path, "--rule", "allowed:text:ok", "--cell-chars", "16", expected=1)
        value = payload["results"][0]["examples"][0]["value"]
        self.assertLessEqual(len(value), 16)

    def test_data_integrity_reports_skipped_rows(self):
        path = self.write("ragged.csv", "id,name\n1,alice\n2,bob,extra\n3,carol\n")
        payload, _ = self.run_check(path, "--rule", "not_null:id")
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["malformed_rows"], 1)
        self.assertEqual(payload["data_integrity"]["malformed_rows"], 1)
        self.assertFalse(payload["data_integrity"]["complete"])
        self.assertTrue(payload["data_integrity"]["passed"])
        self.assertFalse(payload["data_integrity"]["strict"])
        self.assertFalse(payload["data_integrity"]["truncated"])
        self.assertEqual(payload["total_rules"], 1)

    def test_strict_malformed_fails_the_run(self):
        path = self.write("ragged.csv", "id,name\n1,alice\n2,bob,extra\n3,carol\n")
        payload, _ = self.run_check(path, "--rule", "not_null:id", "--strict-malformed", expected=1)
        self.assertFalse(payload["passed"])
        self.assertTrue(payload["data_integrity"]["strict"])
        self.assertFalse(payload["data_integrity"]["passed"])
        # The rule itself still passed; the failure belongs to data integrity.
        self.assertEqual(payload["passed_rules"], 1)
        self.assertEqual(payload["failed_rules"], 0)
        self.assertEqual(payload["results"][0]["check"], "not_null")
        self.assertTrue(payload["results"][0]["passed"])

    def test_strict_malformed_jsonl(self):
        path = self.write("broken.jsonl", '{"id": 1}\nnot-json\n{"id": 2}\n')
        payload, _ = self.run_check(path, "--rule", "not_null:id")
        self.assertEqual(payload["data_integrity"]["malformed_rows"], 1)
        payload, _ = self.run_check(path, "--rule", "not_null:id", "--strict-malformed", expected=1)
        self.assertFalse(payload["passed"])

    def test_readiness_xlsx_error_only_rows_are_validated_and_reported(self):
        rows = (inline_row(1, ["amount"])
                + '<row r="2"><c r="A2" t="e"><v>#DIV/0!</v></c></row>'
                + inline_row(3, [None]) + inline_row(4, [25]))
        book = self.write("xlsx-errors.xlsx", xlsx_bytes((("Orders", rows),)))
        payload, _ = self.run_check(book, "--rule", "not_null:amount", expected=1)
        self.assertEqual(payload["scanned_rows"], 2)
        self.assertEqual(payload["error_cells"], 1)
        self.assertEqual(payload["results"][0]["failed_rows"], 1)
        self.assertEqual(payload["results"][0]["examples"], [{"row": 1, "value": None}])
        self.assertTrue(any("error_cells" in warning for warning in payload["warnings"]))

        payload, _ = self.run_check(book, "--rule", "min_rows:1", "--strict-malformed", expected=1)
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["passed_rules"], 1)
        self.assertEqual(payload["data_integrity"]["error_cells"], 1)
        self.assertFalse(payload["data_integrity"]["complete"])

        payload, _ = self.run_check(book, "--rule", "min_rows:1", "--require-complete", expected=1)
        self.assertEqual(payload["coverage_issues"], ["error_cells"])
        payload, _ = self.run_check(book, "--propose")
        self.assertTrue(any("error_cells" in warning for warning in payload["warnings"]))

    def test_readiness_check_gate_rejects_a_partial_pass(self):
        path = self.write("limited.csv", "id,note\n1,ok\n,missing\n")
        payload, _ = self.run_check(path, "--rule", "not_null:id", "--max-scan-rows", "1")
        self.assertTrue(payload["passed"])
        self.assertTrue(payload["truncated"])
        payload, _ = self.run_check(path, "--rule", "not_null:id", "--max-scan-rows", "1",
                                    "--require-complete", expected=1)
        self.assertFalse(payload["passed"])
        self.assertFalse(payload["coverage_complete"])
        self.assertEqual(payload["coverage_issues"], ["scan_truncated"])
        self.assertEqual(payload["failed_rules"], 0)
        payload, run = self.run_check(path, "--rule", "not_null:id", "--max-scan-rows", "1",
                                      "--require-complete", "--max-chars", "256", expected=1)
        self.assertLessEqual(len(run.stdout), 256)
        self.assertTrue(payload["output_truncated"])
        self.assertFalse(payload["passed"])
        self.assertFalse(payload["coverage_complete"])
        self.assertEqual(payload["coverage_issues"], ["scan_truncated"])


    def test_shorthand_rule_structure_errors(self):
        from lib.check import _parse_rule_spec
        from lib.common import DataError

        cases = {
            ":id": "Rule spec is missing a check name.",
            " :id": "Rule spec is missing a check name.",
            "min_rows": "min_rows needs a numeric value.",
            "max_rows:  ": "max_rows needs a numeric value.",
            "not_null": "not_null needs a column name.",
            "unique:": "unique needs a column name.",
            "min:id": "min needs a value, e.g. min:column:value",
            "max_null_rate:id": "max_null_rate needs a value, e.g. max_null_rate:column:value",
            "": "Each --rule must be a non-empty JSON object or shorthand.",
            "   ": "Each --rule must be a non-empty JSON object or shorthand.",
        }
        for spec, fragment in cases.items():
            with self.subTest(spec=spec):
                with self.assertRaises(DataError) as error:
                    _parse_rule_spec(spec)
                self.assertEqual(error.exception.code, "invalid_rule")
                self.assertIn(fragment, error.exception.args[0])
        # The CLI reports the same message with exit code 2.
        path = self.write("data.csv", "id\n1\n")
        payload, run = self.run_check(path, "--rule", "min:id", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("min needs a value, e.g. min:column:value", payload["error"]["message"])
        self.assertIn("invalid_rule", run.stderr)

    def test_numeric_rule_values_must_be_finite_and_integral(self):
        from lib.check import _normalize_rule, _parse_rule_spec
        from lib.common import DataError

        cases = {
            "min:amount:inf": "min bound must be a finite number.",
            "max:amount:nan": "max bound must be a finite number.",
            '{"check":"max_null_rate","column":"amount","value":true}':
                "max_null_rate must be a finite number.",
            '{"check":"min","column":"amount","value":[]}': "min bound must be a finite number.",
            "min_rows:1.5": "min_rows value must be an integer.",
            "max_rows:0.5": "max_rows value must be an integer.",
            "min_rows:-1": "min_rows value must be >= 0.",
            '{"check":"max_rows","value":-2}': "max_rows value must be >= 0.",
        }
        for spec, fragment in cases.items():
            with self.subTest(spec=spec):
                with self.assertRaises(DataError) as error:
                    _normalize_rule(_parse_rule_spec(spec), 1)
                self.assertEqual(error.exception.code, "invalid_rule")
                self.assertIn("Rule 1: ", error.exception.args[0])
                self.assertIn(fragment, error.exception.args[0])
        path = self.write("amounts.csv", "amount\n1\n2\n")
        payload, _ = self.run_check(path, "--rule", "min:amount:inf", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("min bound must be a finite number.", payload["error"]["message"])
        # Integral floats are accepted and normalized to ints.
        payload, _ = self.run_check(path, "--rule", "min_rows:2.0", "--rule", "max_rows:2.0")
        self.assertTrue(payload["passed"])
        self.assertEqual([item["parameters"] for item in payload["results"]],
                         [{"min_rows": 2}, {"max_rows": 2}])

    def test_rules_file_invalid_utf8_scalar_and_entry_errors(self):
        path = self.write("data.csv", "id\n1\n")
        binary = self.write("binary-rules.json", b"\xff\xfe\x00[")
        payload, _ = self.run_check(path, "--rules", binary, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("not valid UTF-8 JSON", payload["error"]["message"])
        scalar = self.write("scalar-rules.json", "42")
        payload, _ = self.run_check(path, "--rules", scalar, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("must contain a list of rules or a rules object", payload["error"]["message"])
        text = self.write("text-rules.json", '"not_null:id"')
        payload, _ = self.run_check(path, "--rules", text, expected=2)
        self.assertIn("must contain a list of rules", payload["error"]["message"])
        entries = self.write("entry-rules.json", '["not_null:id", 7]')
        payload, run = self.run_check(path, "--rules", entries, expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        self.assertIn("Rule 1: A rule must be a JSON object.", payload["error"]["message"])
        self.assertIn("invalid_rule", run.stderr)

    def test_rules_file_read_error_is_reported(self):
        path = self.write("data.csv", "id\n1\n")
        rules = self.write("rules.json", '[{"check":"not_null","column":"id"}]')
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("lib.check.Path.read_bytes", side_effect=OSError("access denied")), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["check", str(path), "--rules", str(rules), "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["code"], "file_not_found")
        self.assertIn("Cannot read rules file: access denied", payload["error"]["message"])

    def test_rules_file_growth_between_stat_and_read_is_rejected(self):
        path = self.write("data.csv", "id\n1\n")
        rules = self.write("rules.json", '[{"check":"not_null","column":"id"}]')
        oversized = b"[" + b" " * (1024 * 1024) + b"]"
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("lib.check.Path.read_bytes", return_value=oversized), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["check", str(path), "--rules", str(rules), "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["code"], "resource_limit")
        self.assertIn("exceeds the 1 MiB limit", payload["error"]["message"])

    def test_json_rule_object_validation_errors(self):
        from lib.check import _normalize_rule, _parse_rule_spec
        from lib.common import DataError

        cases = {
            "{}": "Rule is missing a check name.",
            '{"check":"   "}': "Rule is missing a check name.",
            '{"name":3}': "Rule is missing a check name.",
            '{"check":"bogus","column":"id"}': "Unknown check: bogus",
            '{"check":"required_columns"}': "required_columns needs a non-empty columns list.",
            '{"check":"required_columns","columns":[]}': "required_columns needs a non-empty columns list.",
            '{"check":"required_columns","columns":["id",""]}':
                "required_columns entries must be non-empty strings.",
            '{"check":"required_columns","columns":["id",5]}':
                "required_columns entries must be non-empty strings.",
            '{"check":"min_rows"}': "min_rows needs a value.",
            '{"check":"max_rows"}': "max_rows needs a value.",
            '{"check":"min_rows","value":-1}': "min_rows value must be >= 0.",
            '{"check":"max_null_rate","column":"id"}': "max_null_rate needs a threshold.",
            '{"check":"min","column":"amount"}': "min needs a numeric bound.",
            '{"check":"max","column":"amount"}': "max needs a numeric bound.",
            '{"check":"regex","column":"id"}': "regex needs a non-empty pattern.",
            '{"check":"regex","column":"id","pattern":""}': "regex needs a non-empty pattern.",
            '{"check":"allowed","column":"id"}': "allowed needs a non-empty values list.",
            '{"check":"allowed","column":"id","values":[]}': "allowed needs a non-empty values list.",
            '{"check":"allowed","column":"id","values":["a",["b"]]}': "allowed values must be scalars.",
            '{"check":"allowed","column":"id","values":[null]}': "allowed values must be scalars.",
        }
        for spec, fragment in cases.items():
            with self.subTest(spec=spec):
                with self.assertRaises(DataError) as error:
                    _normalize_rule(_parse_rule_spec(spec), 1)
                self.assertEqual(error.exception.code, "invalid_rule")
                self.assertIn("Rule 1: ", error.exception.args[0])
                self.assertIn(fragment, error.exception.args[0])
        path = self.write("data.csv", "id,amount\n1,5\n")
        for spec, fragment in (('{"check":"bogus","column":"id"}', "Rule 1: Unknown check: bogus"),
                               ("[1]", "A JSON --rule must be an object.")):
            with self.subTest(spec=spec):
                payload, run = self.run_check(path, "--rule", spec, expected=2)
                self.assertEqual(payload["error"]["code"], "invalid_rule")
                self.assertIn(fragment, payload["error"]["message"])
                self.assertIn("invalid_rule", run.stderr)

    def test_json_required_columns_accepts_comma_separated_string(self):
        path = self.write("data.csv", "id,name\n1,alice\n")
        payload, _ = self.run_check(path, "--rule", '{"check":"required_columns","columns":"id, name"}')
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["results"][0]["parameters"], {"columns": ["id", "name"]})
        payload, _ = self.run_check(path, "--rule", '{"check":"required_columns","value":"id"}')
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["results"][0]["parameters"], {"columns": ["id"]})

    def test_unknown_column_preview_handles_all_names_over_budget(self):
        first = "a" * 300
        second = "b" * 300
        path = self.write("long-names.csv", first + "," + second + "\n1,2\n")
        payload, _ = self.run_check(path, "--rule", "not_null:nope", expected=2)
        self.assertEqual(payload["error"]["code"], "invalid_rule")
        message = payload["error"]["message"]
        self.assertIn("(2 columns, names too long to list)", message)
        self.assertNotIn(first, message)
        self.assertNotIn(second, message)
        self.assertLessEqual(len(message), 200)

    def test_allowed_json_numeric_values_match_numeric_cells(self):
        path = self.write("numeric-allowed.csv", "amount\n1\n2.5\n3\n")
        rule = json.dumps({"check": "allowed", "column": "amount", "values": [1.0, 2.5]})
        payload, _ = self.run_check(path, "--rule", rule, expected=1)
        item = payload["results"][0]
        self.assertFalse(item["passed"])
        self.assertEqual(item["failed_rows"], 1)
        self.assertEqual(item["examples"], [{"row": 3, "value": "3"}])

    def test_allowed_matches_hex_encoded_blob_values(self):
        database = self.directory / "blobs.db"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE blobs(id INTEGER PRIMARY KEY, payload BLOB)")
            connection.executemany("INSERT INTO blobs(id, payload) VALUES (?, ?)",
                                   [(1, b"\x01\x02"), (2, b"\x03")])
        payload, _ = self.run_check(
            database, "--table", "blobs", "--rule", "allowed:payload:0102", expected=1)
        item = payload["results"][0]
        self.assertFalse(item["passed"])
        self.assertEqual(item["failed_rows"], 1)
        self.assertEqual(item["examples"], [{"row": 2, "value": "03"}])

    def test_type_min_max_and_regex_failures_are_recorded(self):
        path = self.write("violations.csv", "code,amount\nabc,not-a-number\n")
        payload, _ = self.run_check(
            path,
            "--rule", "type:code:int",
            "--rule", "min:amount:0",
            "--rule", "max:amount:0",
            "--rule", "regex:code:^[0-9]+$",
            "--rule", "type:code:bool",
            expected=1,
        )
        self.assertEqual(payload["failed_rules"], 5)
        for item in payload["results"]:
            with self.subTest(check=item["check"]):
                self.assertFalse(item["passed"])
                self.assertEqual(item["failed_rows"], 1)
                self.assertEqual(len(item["examples"]), 1)
                self.assertEqual(item["examples"][0]["row"], 1)

    def test_propose_warns_when_frequent_values_exceed_proposal_limit(self):
        value = "x" * 1030
        rows = "".join("%d,%s\n" % (index, value) for index in range(1, 6))
        path = self.write("propose-long-values.csv", "id,label\n" + rows)
        payload, _ = self.run_check(path, "--propose")
        rules = payload["rules"]
        self.assertNotIn("allowed", [rule["check"] for rule in rules])
        warnings = [text for text in payload["warnings"]
                    if "frequent values exceed the 1 KiB proposal limit" in text]
        self.assertEqual(len(warnings), 1)
        self.assertIn("allowed was not proposed for label", warnings[0])
        self.assertEqual(payload["rule_count"], len(rules))

    def test_load_rules_requires_a_rule_source(self):
        from lib.check import load_rules
        from lib.common import DataError

        for arguments in (SimpleNamespace(rules=None, rule=None), SimpleNamespace(rules=None, rule=[])):
            with self.subTest(arguments=arguments):
                with self.assertRaises(DataError) as error:
                    load_rules(arguments)
                self.assertEqual(error.exception.code, "invalid_arguments")
                self.assertIn("Specify --rules or at least one --rule.", str(error.exception))


if __name__ == "__main__":
    import unittest
    unittest.main()
