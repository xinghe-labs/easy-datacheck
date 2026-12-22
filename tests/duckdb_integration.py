"""Compatibility runner for the real DuckDB checks.

The tests live in ``test_duckdb_integration.py`` so ``unittest discover`` picks
them up (and skips them when duckdb is not installed). Run them directly with::

    python -B tests/duckdb_integration.py
"""
import unittest

from test_duckdb_integration import TestDuckDbIntegration  # noqa: F401  (registers tests on __main__)


if __name__ == "__main__":
    unittest.main(verbosity=2)
