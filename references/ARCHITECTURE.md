# Architecture

The skill is a standalone, zero-dependency Python package that can also be used directly from a checkout.

| Path | Role |
| --- | --- |
| [`SKILL.md`](../SKILL.md) | Agent entry point: workflow, command routing, safety rules. |
| [`scripts/easy-datacheck.py`](../scripts/easy-datacheck.py) | Executable entry point; adds `scripts/` to `sys.path` and calls `lib.cli.main`. |
| [`scripts/__init__.py`](../scripts/__init__.py) | Empty package marker for the scripts tree. |
| [`scripts/lib/__init__.py`](../scripts/lib/__init__.py) | Marks the standard-library-only implementation package (`easy_datacheck` when installed). |
| [`scripts/lib/cli.py`](../scripts/lib/cli.py) | Argument parser, dispatch, exit codes and the JSON error envelope. |
| [`scripts/lib/common.py`](../scripts/lib/common.py) | Limits, typing, redaction, serialization and bounded output rendering. |
| [`scripts/lib/source.py`](../scripts/lib/source.py) | Streaming CSV/TSV/JSONL/JSON/XLSX/Parquet readers, SQLite snapshots and deadlines. |
| [`scripts/lib/profile.py`](../scripts/lib/profile.py) | Column statistics and SQLite schema inspection. |
| [`scripts/lib/query.py`](../scripts/lib/query.py) | In-memory SQLite loading, convenience SQL, SQLite authorizer and DuckDB guard. |
| [`scripts/lib/check.py`](../scripts/lib/check.py) | Rule validation and `--propose`. |
| [`scripts/lib/diff.py`](../scripts/lib/diff.py) | Schema/keyed comparison, PSI drift and the spill-to-SQLite key store. |
| [`scripts/lib/pii.py`](../scripts/lib/pii.py) | PII detectors and masking. |
| [`scripts/lib/sample.py`](../scripts/lib/sample.py) | Head/tail/reservoir/stratified sampling. |
| [`scripts/lib/logs.py`](../scripts/lib/logs.py) | Log event grouping, clustering and redaction. |
| `tests/` | Standard-library unittest suite (`python -B -m unittest discover -s tests`). |

Packaging (`pyproject.toml`) maps `scripts/lib` to the `easy_datacheck` package and installs the `easy-datacheck` console script (`easy_datacheck.cli:main`). The source distribution also contains `SKILL.md`, `references/` and the standalone `scripts/` tree so it can be extracted as a skill directory. See [COMMANDS.md](COMMANDS.md) for the interface and [ERRORS.md](ERRORS.md) for exit codes.
