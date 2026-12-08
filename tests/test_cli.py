import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "scripts" / "easy-datakit.py"


class TestCli(unittest.TestCase):
    def test_help_and_doctor_json(self) -> None:
        help_run = subprocess.run([sys.executable, "-B", str(CLI), "--help"], capture_output=True, text=True)
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        self.assertIn("easy-datakit", help_run.stdout)

        doc_run = subprocess.run([sys.executable, "-B", str(CLI), "doctor", "--json"], capture_output=True, text=True)
        self.assertEqual(doc_run.returncode, 0, doc_run.stderr)
        payload = json.loads(doc_run.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["skill"], "easy-datakit")


if __name__ == "__main__":
    unittest.main()
