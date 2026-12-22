import errno
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from support import CLI
from lib.cli import __version__, main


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

    def test_version_agrees_with_pyproject_and_changelog(self) -> None:
        root = CLI.parent.parent
        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        version = re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)
        changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        heading = re.search(r"^## v(\S+) ", changelog, re.M).group(1)
        run = subprocess.run([sys.executable, "-B", str(CLI), "--version"], capture_output=True, text=True)
        self.assertEqual(__version__, version)
        self.assertEqual(heading, version)
        self.assertEqual(run.stdout.strip(), "easy-datacheck " + version)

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

    def test_invalid_numeric_arguments_report_type_errors(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["doctor", "--json", "--max-chars=abc"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["code"], "invalid_arguments")
        self.assertIn("Expected an integer.", payload["error"]["message"])

        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["diff", "left.csv", "right.csv", "--float-tol", "abc", "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["code"], "invalid_arguments")
        self.assertIn("Expected a non-negative finite number.", payload["error"]["message"])

    def test_equals_max_chars_budget_bounds_output_even_on_argument_errors(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["doctor", "--json", "--max-chars=300", "--bogus=" + "x" * 400])
        self.assertEqual(code, 2)
        self.assertLessEqual(len(stdout.getvalue()), 300)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["code"], "invalid_arguments")
        self.assertIn("unrecognized arguments", payload["error"]["message"])
        self.assertTrue(payload["output_truncated"])
        self.assertNotIn("x" * 400, stdout.getvalue())

    def test_stream_reconfigure_errors_are_ignored(self) -> None:
        class FlakyStream(io.StringIO):
            def __init__(self, error):
                super().__init__()
                self.error = error

            def reconfigure(self, **kwargs):
                raise self.error

        for error in (OSError("stream is locked"), ValueError("stream is closed")):
            with self.subTest(error=type(error).__name__):
                stdout, stderr = FlakyStream(error), FlakyStream(error)
                with patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
                    code = main(["doctor", "--json"])
                self.assertEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")
                payload = json.loads(stdout.getvalue())
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["command"], "doctor")

    def test_empty_argv_prints_help_and_exits_cleanly(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([])
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("usage: easy-datacheck", stdout.getvalue())
        self.assertIn("doctor", stdout.getvalue())

    def test_broken_pipe_while_writing_output_returns_zero(self) -> None:
        class BrokenPipeStream(io.StringIO):
            def write(self, value):
                raise BrokenPipeError("pipe closed")

        class ClosedPipeStream(io.StringIO):
            def write(self, value):
                raise OSError(errno.EINVAL, "Invalid argument")

        class FlushFailsStream(io.StringIO):
            def flush(self):
                raise BrokenPipeError("pipe closed")

        for stream_type in (BrokenPipeStream, ClosedPipeStream, FlushFailsStream):
            with self.subTest(stream=stream_type.__name__):
                stdout, stderr = stream_type(), io.StringIO()
                with patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
                    code = main(["doctor", "--json"])
                self.assertEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")

    def test_unrelated_output_oserror_is_not_swallowed(self) -> None:
        class DiskFullStream(io.StringIO):
            def write(self, value):
                raise OSError(errno.ENOSPC, "No space left on device")

        stdout, stderr = DiskFullStream(), io.StringIO()
        with patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
            with self.assertRaises(OSError) as error:
                main(["doctor", "--json"])
        self.assertEqual(error.exception.errno, errno.ENOSPC)

    def test_silence_broken_pipe_points_stdout_at_the_null_device(self) -> None:
        from lib.cli import _silence_broken_pipe
        with tempfile.TemporaryFile() as stream:
            self.assertTrue(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
            with patch.object(sys, "stdout", stream):
                _silence_broken_pipe()
            self.assertTrue(stat.S_ISCHR(os.fstat(stream.fileno()).st_mode))

    def test_silence_broken_pipe_ignores_dup2_failures(self) -> None:
        from lib.cli import _silence_broken_pipe
        with tempfile.TemporaryFile() as stream:
            with patch.object(sys, "stdout", stream), \
                    patch("lib.cli.os.dup2", side_effect=OSError("bad file descriptor")):
                _silence_broken_pipe()


if __name__ == "__main__":
    unittest.main()
