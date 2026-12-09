"""Offline test fixtures isolated in the OS temporary directory."""
import gzip
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "scripts" / "easy-datacheck.py"
sys.path.insert(0, str(ROOT / "scripts"))


class CliCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="datacheck-test-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def write(self, name, content, encoding="utf-8"):
        path = self.directory / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_bytes(content.encode(encoding))
        return path

    def gz(self, path):
        target = path.with_name(path.name + ".gz")
        with gzip.open(target, "wb") as stream:
            stream.write(path.read_bytes())
        return target

    def invoke(self, *arguments, ok=True):
        env = dict(os.environ, PYTHONIOENCODING="ascii", TMPDIR=str(self.directory),
                   TEMP=str(self.directory), TMP=str(self.directory))
        run = subprocess.run([sys.executable, "-B", str(CLI), *map(str, arguments)],
                             cwd=self.directory, capture_output=True, encoding="utf-8",
                             env=env, timeout=15)
        self.assertEqual(run.returncode, 0 if ok else 2, run.stderr + "\n" + run.stdout)
        try:
            payload = json.loads(run.stdout)
        except ValueError:
            self.fail("Expected clean JSON, got: " + repr(run.stdout))
        self.assertEqual(payload["ok"], ok)
        if ok:
            self.assertEqual(run.stderr, "")
        return payload, run

    def database(self, name="fixture.db"):
        path = self.directory / name
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.executescript('''
                CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT, score REAL);
                CREATE INDEX users_score ON users(score);
                INSERT INTO users VALUES (1, '张三', 10.0), (2, '李四', 20.5), (3, NULL, 30.0);
                CREATE VIEW named_users AS SELECT * FROM users WHERE name IS NOT NULL;
            ''')
        return path
