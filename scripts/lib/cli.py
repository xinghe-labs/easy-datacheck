"""Public CLI and structured errors; no non-standard-library imports."""
from __future__ import annotations

import argparse
import csv
import importlib.util
import platform
import sqlite3
import sys

from .common import DEFAULT_CELL, DEFAULT_CHARS, DataError, redact, render
from .diff import diff_sources
from .logs import analyze_logs
from .profile import sqlite_profile, tabular_profile
from .query import query
from .sample import sample
from .source import DataSource


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message):
        raise DataError("invalid_arguments", message)


def integer_between(low, high):
    def parse(value):
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("Expected an integer.") from exc
        if not low <= number <= high:
            raise argparse.ArgumentTypeError("Must be between %s and %s." % (low, high))
        return number
    return parse


def output_flags(parser, root=False):
    default = None if root else argparse.SUPPRESS
    parser.add_argument("--json", action="store_true", default=default, help="Emit clean UTF-8 JSON (also the default output format)")
    parser.add_argument("--max-chars", type=integer_between(256, 1000000), default=default,
                        help="Total output character budget, including newline (default: 20000; minimum: 256)")
    parser.add_argument("--cell-chars", type=integer_between(16, 8192), default=default,
                        help="Maximum string/cell characters in output (default: 200)")
    parser.add_argument("--limit", type=integer_between(1, 1000), default=default,
                        help="Maximum query rows, log groups or SQLite schema entries (default: 50)")


def parser_for_cli():
    parser = Parser(prog="easy-datacheck", description="Offline, read-only data profiling, SQLite queries, streaming samples and log triage. Python >= 3.9; stdlib only.")
    output_flags(parser, root=True)
    sub = parser.add_subparsers(dest="command")
    doctor = sub.add_parser("doctor", help="Check Python runtime health")
    output_flags(doctor)
    profile = sub.add_parser("profile", help="Profile a table, SQLite schema or text log")
    profile.add_argument("path", help="Local CSV/TSV/JSONL/JSON/SQLite/DB/LOG/TXT path; .gz is supported")
    profile.add_argument("--max-scan-rows", type=integer_between(1, 10000000), default=100000,
                         help="Maximum valid rows or log lines to scan (default: 100000)")
    profile.add_argument("--top-k", type=integer_between(1, 100), default=5, help="Frequent values/error signatures per result (default: 5)")
    profile.add_argument("--table", help="SQLite table/view to profile in addition to schema")
    output_flags(profile)
    query_parser = sub.add_parser("query", help="Run read-only SELECT SQL or convenience filters/aggregates")
    query_parser.add_argument("path", help="Tabular file or SQLite database path")
    query_parser.add_argument("--sql", help="SELECT, WITH ... SELECT or EXPLAIN QUERY PLAN")
    query_parser.add_argument("--table", help="SQLite table/view; file inputs always use data")
    query_parser.add_argument("--where", action="append", help="Column=value; repeat to AND filters; also !=, >, >=, <, <=, ~ (contains), !~ (excludes)")
    query_parser.add_argument("--select", help="Comma-separated column names")
    query_parser.add_argument("--group-by", help="Comma-separated grouping columns")
    query_parser.add_argument("--agg", help="count,sum:col,avg:col,min:col,max:col,count:col,count_distinct:col")
    query_parser.add_argument("--order-by", help="Comma-separated column:asc or column:desc")
    query_parser.add_argument("--max-load-rows", type=integer_between(1, 1000000), default=100000,
                              help="File import row safety cap; exceeding it fails without partial aggregates (default: 100000)")
    query_parser.add_argument("--engine", choices=("auto", "sqlite", "duckdb"), default="auto",
                              help="Execution engine (default: auto; .parquet needs duckdb)")
    output_flags(query_parser)
    sample_parser = sub.add_parser("sample", help="Stream head, tail, reservoir random or equal-strata samples")
    sample_parser.add_argument("path", help="Tabular file or SQLite database path")
    sample_parser.add_argument("--n", type=integer_between(1, 1000), default=20, help="Total sample size (default: 20)")
    sample_parser.add_argument("--mode", choices=("head", "tail", "random", "stratified"), default="head")
    sample_parser.add_argument("--seed", type=int, default=42, help="Deterministic random seed (default: 42)")
    sample_parser.add_argument("--col", help="Stratum column for stratified sampling")
    sample_parser.add_argument("--table", help="SQLite table/view to sample")
    output_flags(sample_parser)
    diff = sub.add_parser("diff", help="Compare two local datasets and summarize schema/value drift")
    diff.add_argument("left", help="Left dataset path")
    diff.add_argument("right", help="Right dataset path")
    diff.add_argument("--table-left", help="SQLite table/view for left input")
    diff.add_argument("--table-right", help="SQLite table/view for right input")
    diff.add_argument("--key", help="Key column used to count added/removed/changed rows")
    diff.add_argument("--max-scan-rows", type=integer_between(1, 10000000), default=100000,
                      help="Maximum valid rows to scan per side (default: 100000)")
    output_flags(diff)
    logs = sub.add_parser("logs", help="Group multiline Python/JS/Java/Go errors with default secret redaction")
    logs.add_argument("path", help="Local .log/.txt path, optionally .gz")
    logs.add_argument("--also", action="append", default=[],
                      help="Additional .log/.txt(.gz) shard path to scan together")
    logs.add_argument("--level", default="ERROR,FATAL", help="Comma-separated severities (default: ERROR,FATAL)")
    logs.add_argument("--grep", help="Python regular expression searched within each event")
    logs.add_argument("--since", help="Inclusive ISO date/datetime; timezone-less values mean UTC")
    logs.add_argument("--until", help="Inclusive ISO date/datetime; timezone-less values mean UTC")
    logs.add_argument("--top", type=integer_between(1, 1000), default=20, help="Top clusters (default: 20)")
    logs.add_argument("--max-scan-rows", type=integer_between(1, 10000000), default=1000000,
                      help="Maximum physical log lines (default: 1000000)")
    redaction = logs.add_mutually_exclusive_group()
    redaction.add_argument("--redact", dest="redact", action="store_true", default=True, help="Redact credentials (default)")
    redaction.add_argument("--no-redact", dest="redact", action="store_false", help="Include original secrets in log samples; use only when authorized")
    output_flags(logs)
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = parser_for_cli()
    args = None
    code = 0
    # Honor a valid budget even if another argument prevents full parsing.
    fallback_budget = DEFAULT_CHARS
    for index, value in enumerate(argv):
        candidate = None
        if value.startswith("--max-chars="):
            candidate = value.partition("=")[2]
        elif value == "--max-chars" and index + 1 < len(argv):
            candidate = argv[index + 1]
        if candidate is not None:
            try:
                number = int(candidate)
                if 256 <= number <= 1000000:
                    fallback_budget = number
            except ValueError:
                pass
    try:
        args = parser.parse_args(argv)
        args.max_chars = args.max_chars or DEFAULT_CHARS
        args.cell_chars = args.cell_chars or DEFAULT_CELL
        args.limit = args.limit or 50
        if not args.command:
            parser.print_help()
            return 0
        if args.command == "doctor":
            try:
                duckdb_available = importlib.util.find_spec("duckdb") is not None
            except (ImportError, OSError, ValueError):
                duckdb_available = False
            result = {"runtime": "python " + platform.python_version(), "platform": sys.platform,
                      "optional_accelerators": {"duckdb": {"available": duckdb_available}}}
        elif args.command == "diff":
            left = DataSource(args.left, getattr(args, "table_left", None))
            right = DataSource(args.right, getattr(args, "table_right", None))
            result = diff_sources(left, right, args)
        else:
            source = DataSource(args.path, getattr(args, "table", None))
            if args.command == "profile":
                if source.format == "sqlite":
                    result = sqlite_profile(source, args)
                elif source.format == "log":
                    result = analyze_logs(source, args, profile=True)
                else:
                    result = tabular_profile(source, args.max_scan_rows, args.top_k)
            elif args.command == "query":
                result = query(source, args)
            elif args.command == "sample":
                result = sample(source, args)
            else:
                result = analyze_logs(source, args)
        payload = {"ok": True, "skill": "easy-datacheck", "command": args.command, **result}
    except (DataError, OSError, UnicodeError, sqlite3.Error, csv.Error, ValueError, RecursionError, OverflowError, EOFError) as exc:
        code = 2
        error_code = exc.code if isinstance(exc, DataError) else "encoding_error" if isinstance(exc, UnicodeError) else "input_error"
        payload = {"ok": False, "skill": "easy-datacheck", "command": getattr(args, "command", None),
                   "error": {"code": error_code, "message": redact(str(exc))}}
        sys.stderr.write(redact(error_code + ": " + str(exc))[:1000] + "\n")
    except KeyboardInterrupt:
        code = 130
        payload = {"ok": False, "command": getattr(args, "command", None),
                   "error": {"code": "interrupted", "message": "Interrupted by the operator."}}
    try:
        sys.stdout.write(render(payload, getattr(args, "max_chars", None) or fallback_budget,
                                getattr(args, "cell_chars", None) or DEFAULT_CELL,
                                secrets=getattr(args, "redact", True) or code != 0))
    except BrokenPipeError:
        return 0
    return code
