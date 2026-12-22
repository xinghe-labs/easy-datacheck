import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from support import CLI
from lib.cli import main


class TestCli(unittest.TestCase):
    def test_help_and_doctor_json(self) -> None:
        help_run = subprocess.run([sys.executable, "-B", str(CLI), "--help"], capture_output=True, text=True)
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        self.assertIn("easy-datacheck", help_run.stdout)

        doc_run = subprocess.run([sys.executable, "-B", str(CLI), "doctor", "--json"], capture_output=True, text=True)
        self.assertEqual(doc_run.returncode, 0, doc_run.stderr)
        payload = json.loads(doc_run.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["skill"], "easy-datacheck")
        self.assertEqual(payload["command"], "doctor")
        self.assertTrue(payload["runtime"].startswith("python "))
        self.assertEqual(payload["platform"], sys.platform)
        self.assertFalse(payload["output_truncated"])
        self.assertIsInstance(payload["optional_accelerators"]["duckdb"]["available"], bool)

    def test_version_flag(self) -> None:
        run = subprocess.run([sys.executable, "-B", str(CLI), "--version"], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr, "")
        self.assertRegex(run.stdout.strip(), r"^easy-datacheck \d+\.\d+\.\d+$")

    def test_doctor_optional_accelerator_probe(self) -> None:
        for spec, available in ((None, False), (object(), True)):
            with self.subTest(available=available):
                stdout, stderr = io.StringIO(), io.StringIO()
                with patch("lib.cli.importlib.util.find_spec", return_value=spec) as find_spec, \
                        redirect_stdout(stdout), redirect_stderr(stderr):
                    code = main(["doctor", "--json"])
                self.assertEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")
                find_spec.assert_called_once_with("duckdb")
                payload = json.loads(stdout.getvalue())
                self.assertEqual(payload["optional_accelerators"], {"duckdb": {"available": available}})

    def test_doctor_handles_optional_accelerator_probe_errors(self) -> None:
        for error in (ImportError("probe failed"), OSError("probe failed"), ValueError("duckdb.__spec__ is None")):
            with self.subTest(error=type(error).__name__):
                stdout, stderr = io.StringIO(), io.StringIO()
                with patch("lib.cli.importlib.util.find_spec", side_effect=error), \
                        redirect_stdout(stdout), redirect_stderr(stderr):
                    code = main(["doctor", "--json"])
                self.assertEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")
                payload = json.loads(stdout.getvalue())
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["optional_accelerators"], {"duckdb": {"available": False}})


    def test_unexpected_exception_is_reported_as_structured_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.csv"
            path.write_text("id\n1\n", encoding="utf-8")
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch("lib.cli.query", side_effect=TypeError("boom")), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["query", str(path), "--agg", "count", "--json"])
            self.assertEqual(code, 2)
            payload = json.loads(stdout.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "internal_error")
            self.assertIn("boom", payload["error"]["message"])
            self.assertIn("internal_error", stderr.getvalue())

    def test_keyboard_interrupt_returns_130_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.csv"
            path.write_text("id\n1\n", encoding="utf-8")
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch("lib.cli.query", side_effect=KeyboardInterrupt), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["query", str(path), "--agg", "count", "--json"])
            self.assertEqual(code, 130)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["skill"], "easy-datacheck")
            self.assertEqual(payload["command"], "query")
            self.assertEqual(payload["error"]["code"], "interrupted")
            self.assertIn("interrupted", stderr.getvalue())

    def test_render_failure_still_emits_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.csv"
            path.write_text("id\n1\n", encoding="utf-8")
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch("lib.cli.render", side_effect=TypeError("cannot encode")), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["profile", str(path), "--json"])
            self.assertEqual(code, 2)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["error"]["code"], "output_error")
            self.assertIn("output_error", stderr.getvalue())

    def test_doctor_rejects_unused_limit(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["doctor", "--limit", "5", "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["code"], "invalid_arguments")


if __name__ == "__main__":
    unittest.main()
