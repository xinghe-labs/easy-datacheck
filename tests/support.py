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
from types import SimpleNamespace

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

    def invoke(self, *arguments, ok=True, stdin=None, timeout=None):
        env = dict(os.environ, PYTHONIOENCODING="ascii", TMPDIR=str(self.directory),
                   TEMP=str(self.directory), TMP=str(self.directory))
        command = [sys.executable, "-B", str(CLI), *map(str, arguments)]
        if timeout is None:
            timeout = 30 if isinstance(stdin, bytes) else 15
        if isinstance(stdin, bytes):
            run = subprocess.run(command, cwd=self.directory, capture_output=True,
                                 input=stdin, env=env, timeout=timeout)
            stdout = run.stdout.decode("utf-8", "replace")
            stderr = run.stderr.decode("utf-8", "replace")
        else:
            run = subprocess.run(command, cwd=self.directory, capture_output=True, encoding="utf-8",
                                 input=stdin, env=env, timeout=timeout)
            stdout, stderr = run.stdout, run.stderr
        self.assertEqual(run.returncode, 0 if ok else 2, stderr + "\n" + stdout)
        try:
            payload = json.loads(stdout)
        except ValueError:
            self.fail("Expected clean JSON, got: " + repr(stdout))
        self.assertEqual(payload["ok"], ok)
        if ok:
            self.assertEqual(stderr, "")
        return payload, SimpleNamespace(stdout=stdout, stderr=stderr, returncode=run.returncode)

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
