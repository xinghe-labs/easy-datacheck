import ast
import json
import subprocess
import sys
from unittest.mock import patch

from support import CLI, CliCase, ROOT
from lib.common import render
from lib.source import DataSource


class TestLimits(CliCase):
    def test_json_output_budget_and_cell_truncation(self):
        path = self.write("large.csv", "id,text\n" + "".join(str(i) + "," + "中文" * 100 + "\n" for i in range(100)))
        for budget in (256, 512, 1024, 2000):
            with self.subTest(budget=budget):
                result, run = self.invoke("query", path, "--limit", "100", "--max-chars", str(budget), "--cell-chars", "40")
                self.assertLessEqual(len(run.stdout), budget)
                self.assertTrue(result["output_truncated"])
                for row in result.get("rows", []):
                    self.assertLessEqual(len(row["text"]), 40)
                if "rows" in result:
                    self.assertEqual(result["rows_returned"], len(result["rows"]))

    def test_global_flags_before_and_after_subcommand(self):
        path = self.write("a.csv", "a\n1\n2\n")
        result, _ = self.invoke("--json", "--limit", "1", "query", path)
        self.assertEqual(result["rows_returned"], 1)
        result, _ = self.invoke("--limit", "1", "query", path, "--limit", "2")
        self.assertEqual(result["rows_returned"], 2)

    def test_every_subcommand_help_exits_zero(self):
        import subprocess
        import sys
        from support import CLI
        for name in ("doctor", "profile", "query", "diff", "sample", "logs", "check", "pii"):
            run = subprocess.run([sys.executable, "-B", str(CLI), name, "--help"], capture_output=True, encoding="utf-8", timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("--json", run.stdout)

    def test_argument_errors_are_clean_json(self):
        for arguments in (("query",), ("unknown",), ("--max-chars", "2", "doctor"),
                          ("sample", "x.csv", "--n", "0"), ("doctor", "--wat")):
            result, _ = self.invoke(*arguments, ok=False)
            self.assertEqual(result["error"]["code"], "invalid_arguments")
        result, run = self.invoke("--max-chars", "256", "doctor", "--" + "x" * 2000, ok=False)
        self.assertLessEqual(len(run.stdout), 256)

    def test_redaction_in_table_cells_and_error_output(self):
        result, run = self.invoke("sample", self.write("private.csv", "password,db_password,note,prompt_token\nsecret123,dbsecret456,Bearer abcdef,512\n"))
        self.assertNotIn("secret123", run.stdout)
        self.assertNotIn("dbsecret456", run.stdout)
        self.assertNotIn("abcdef", run.stdout)
        self.assertEqual(result["rows"][0]["prompt_token"], "512")
        result, run = self.invoke("profile", self.directory / "password=secret456.csv", ok=False)
        self.assertNotIn("secret456", run.stdout + run.stderr)

    def test_oversized_json_records_fail_and_jsonl_lines_are_skipped(self):
        from lib.common import DataError
        path = self.write("oversized.json", '[{"text":"' + "x" * 100 + '"}]')
        with patch("lib.source.MAX_RECORD", 32):
            with self.assertRaises(DataError) as error:
                list(DataSource(path).rows())
            self.assertEqual(error.exception.code, "resource_limit")
        path = self.write("oversized.jsonl", '{"text":"' + "x" * 100 + '"}\n{"a":1}\n')
        with patch("lib.source.MAX_RECORD", 32):
            source = DataSource(path)
            self.assertEqual(list(source.rows()), [{"a": 1}])
            self.assertEqual(source.malformed_rows, 1)

    def test_xlsx_entry_size_limit_is_enforced(self):
        from lib.common import DataError
        from lib.source import DataSource
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')
            archive.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>')
        path = self.write("limit.xlsx", buffer.getvalue())
        with patch("lib.source.XLSX_ENTRY_LIMIT", 16):
            with self.assertRaises(DataError) as error:
                list(DataSource(path).rows())
            self.assertEqual(error.exception.code, "resource_limit")

    def test_large_column_count_is_rejected(self):
        path = self.write("wide.json", json.dumps({"c" + str(i): i for i in range(257)}))
        result, _ = self.invoke("profile", path, ok=False)
        self.assertEqual(result["error"]["code"], "resource_limit")

    def test_output_key_truncation_does_not_overwrite_cells(self):
        payload = {"ok": True, "rows": [{"a" * 40 + "b": 1, "a" * 40 + "c": 2}]}
        result = json.loads(render(payload, 1000, 16))
        self.assertEqual(sorted(result["rows"][0].values()), [1, 2])

    def test_budget_fallback_keeps_skill_and_error(self):
        payload = {"ok": False, "skill": "easy-datacheck", "command": "check",
                   "error": {"code": "invalid_rule", "message": "Rule column 'nope' is absent. " * 20},
                   "results": [{"text": "x" * 400} for _ in range(40)]}
        text = render(payload, 256, 200)
        self.assertLessEqual(len(text), 256)
        result = json.loads(text)
        self.assertEqual(result["ok"], False)
        self.assertEqual(result["skill"], "easy-datacheck")
        self.assertEqual(result["command"], "check")
        self.assertTrue(result["output_truncated"])
        self.assertEqual(result["error"]["code"], "invalid_rule")
        self.assertIn("nope", result["error"]["message"])
        self.assertIn("--max-chars", result["message"])

    def test_budget_fallback_keeps_skill_for_success(self):
        payload = {"ok": True, "skill": "easy-datacheck", "command": "profile",
                   "columns": [{"name": "column_" + str(i), "type": "string"} for i in range(200)]}
        text = render(payload, 256, 200)
        self.assertLessEqual(len(text), 256)
        result = json.loads(text)
        self.assertEqual(result["skill"], "easy-datacheck")
        self.assertTrue(result["output_truncated"])
        self.assertNotIn("error", result)

    def test_budget_fallback_preserves_all_coverage_issues(self):
        issues = ["scan_truncated", "malformed_rows", "cells_truncated", "error_cells", "oversized_lines",
                  "duplicate_keys", "missing_keys", "drift_insufficient_sample", "drift_approximate"]
        payload = {"ok": True, "skill": "easy-datacheck", "command": "diff",
                   "coverage_complete": False, "coverage_issues": issues}
        text = render(payload, 256, 16)
        self.assertLessEqual(len(text), 256)
        result = json.loads(text)
        self.assertTrue(result["ok"])
        self.assertTrue(result["output_truncated"])
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(result["coverage_issues"], issues)

    def test_release_verdicts_and_error_codes_survive_the_minimum_output_budget(self):
        clean = self.write('clean.csv', 'id,note\n1,ok\n')
        flagged = self.write('flagged.csv', 'id,email\n,fixture@example.test\n')
        baseline = self.write('baseline.csv', 'region\n' + 'north\n' * 100)
        shifted = self.write('shifted.csv', 'region\n' + 'south\n' * 100)
        cases = (
            (('check', clean, '--rule', 'not_null:id'), 0, {'passed': True}),
            (('check', flagged, '--rule', 'not_null:id'), 1, {'passed': False}),
            (('pii', clean, '--fail-on-pii'), 0, {'has_pii': False}),
            (('pii', flagged, '--fail-on-pii', '--require-complete'), 1,
             {'has_pii': True, 'coverage_complete': True, 'coverage_issues': []}),
            (('diff', baseline, baseline, '--fail-on-drift', 'major'), 0, {'drift_detected': False}),
            (('diff', baseline, shifted, '--fail-on-drift', 'major'), 1, {'drift_detected': True}),
            (('check', clean, '--rule', 'not_null:id', '--propose'), 2, {'error_code': 'conflicting_options'}),
        )
        for arguments, expected, fields in cases:
            with self.subTest(arguments=arguments):
                run = subprocess.run([sys.executable, '-B', str(CLI), *map(str, arguments),
                                      '--max-chars', '256', '--cell-chars', '16'],
                                     cwd=self.directory, capture_output=True, timeout=15)
                stdout = run.stdout.decode('utf-8')
                self.assertEqual(run.returncode, expected, (stdout, run.stderr))
                self.assertLessEqual(len(stdout), 256)
                self.assertNotIn('\r\n', stdout)
                result = json.loads(stdout)
                self.assertEqual(result['ok'], expected != 2)
                for field, value in fields.items():
                    actual = result['error']['code'] if field == 'error_code' else result[field]
                    self.assertEqual(actual, value)

    def test_release_diff_verdict_fits_with_every_diff_coverage_issue(self):
        issues = ['scan_truncated', 'malformed_rows', 'cells_truncated', 'error_cells',
                  'duplicate_keys', 'missing_keys', 'drift_insufficient_sample', 'drift_approximate']
        payload = {'ok': True, 'skill': 'easy-datacheck', 'command': 'diff',
                   'drift_detected': False, 'drift_severity': 'insufficient_sample',
                   'key_comparison_complete': False, 'coverage_complete': False, 'coverage_issues': issues}
        text = render(payload, 256, 16)
        self.assertLessEqual(len(text), 256)
        result = json.loads(text)
        self.assertFalse(result['drift_detected'])
        self.assertFalse(result['coverage_complete'])
        self.assertEqual(result['coverage_issues'], issues)

    def test_python39_syntax_and_no_external_imports(self):
        allowed = {"argparse", "codecs", "collections", "contextlib", "csv", "datetime", "decimal", "errno", "fnmatch", "gzip", "hashlib", "heapq", "io", "json",
                   "importlib", "ipaddress", "lib", "math", "os", "pathlib", "platform", "random", "re", "sqlite3", "sys", "tempfile", "threading", "time", "unicodedata", "xml", "zipfile", "zlib", "__future__"}
        for path in (ROOT / "scripts").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 9))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for name in node.names:
                        self.assertIn(name.name.split(".")[0], allowed, str(path))
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    self.assertIn(node.module.split(".")[0], allowed, str(path))
