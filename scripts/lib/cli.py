"""Public CLI and structured errors; no non-standard-library imports."""
from __future__ import annotations

import argparse
import csv
import errno
import importlib.util
import json
import math
import os
import platform
import sqlite3
import sys

from .check import check_source, propose_rules
from .common import DEFAULT_CELL, DEFAULT_CHARS, DataError, incomplete_input_reasons, redact, render
from .diff import diff_sources
from .logs import analyze_logs
from .pii import scan_pii
from .profile import sqlite_profile, tabular_profile
from .query import query
from .sample import sample
from .source import DataSource

__version__ = "0.2.4"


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


def non_negative_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("Expected a non-negative finite number.") from exc
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("Must be a non-negative finite number.")
    return number


def output_flags(parser, root=False):
    default = None if root else argparse.SUPPRESS
    parser.add_argument("--json", action="store_true", default=default, help="Emit clean UTF-8 JSON (also the default output format)")
    parser.add_argument("--max-chars", type=integer_between(256, 1000000), default=default,
                        help="Total output character budget, including newline (default: 20000; range: 256-1000000)")
    parser.add_argument("--cell-chars", type=integer_between(16, 8192), default=default,
                        help="Maximum string/cell characters in output (default: 200)")
    parser.add_argument("--limit", type=integer_between(1, 1000), default=default,
                        help="Maximum query rows, log groups or SQLite schema entries (default: 50)")


def add_format_flag(parser):
    parser.add_argument("--format", choices=("csv", "tsv", "jsonl", "json", "log"), default=None,
                        help="Explicit input format; required for stdin '-' except for logs, which defaults to log")


def add_delimiter_flag(parser, dest="delimiter", flag="--delimiter"):
    parser.add_argument(flag, dest=dest, default=None,
                        help="Single-character field delimiter for CSV/TSV input; also accepts 'tab' or '\\t'")


def require_complete_flag(parser):
    parser.add_argument("--require-complete", action="store_true",
                        help="Exit 1 if input coverage or comparison is incomplete; see coverage_issues")


def parser_for_cli():
    parser = Parser(prog="easy-datacheck", description="Offline, read-only data profiling, rule checks, SQLite queries, streaming samples and log triage. Python >= 3.9; stdlib only.")
    parser.add_argument("--version", action="version", version="easy-datacheck " + __version__)
    output_flags(parser, root=True)
    sub = parser.add_subparsers(dest="command")
    doctor = sub.add_parser("doctor", help="Check Python runtime health")
    output_flags(doctor)
    profile = sub.add_parser("profile", help="Profile a table, SQLite schema or text log")
    profile.add_argument("path", help="Local CSV/TSV/JSONL/JSON/SQLite/DB/LOG/TXT/XLSX path; .gz is supported")
    profile.add_argument("--max-scan-rows", type=integer_between(1, 10000000), default=100000,
                         help="Maximum valid rows or log lines to scan (default: 100000)")
    profile.add_argument("--top-k", type=integer_between(1, 100), default=5, help="Frequent values/error signatures per result (default: 5)")
    profile.add_argument("--table", help="SQLite table/view to profile in addition to schema")
    profile.add_argument("--sheet", help="XLSX worksheet name (default: first worksheet)")
    profile.add_argument("--strict-privacy", action="store_true", default=False,
                         help="Hide frequent values and numeric min/max/mean/percentiles in column profiles")
    add_format_flag(profile)
    add_delimiter_flag(profile)
    output_flags(profile)
    query_parser = sub.add_parser("query", help="Run read-only SELECT SQL or convenience filters/aggregates")
    query_parser.add_argument("path", help="Tabular file or SQLite database path")
    query_parser.add_argument("--sql", help="SELECT, WITH ... SELECT or EXPLAIN QUERY PLAN")
    query_parser.add_argument("--table", help="SQLite table/view; file inputs always use data")
    query_parser.add_argument("--where", action="append", help="Column=value; repeat to AND filters; also !=, >, >=, <, <=, ~ (contains), !~ (excludes)")
    query_parser.add_argument("--select", help="Comma-separated column names; supports !col exclusions and * / ? glob patterns")
    query_parser.add_argument("--group-by", help="Comma-separated grouping columns")
    query_parser.add_argument("--agg", help="count,sum:col,avg:col,min:col,max:col,count:col,count_distinct:col")
    query_parser.add_argument("--order-by", help="Comma-separated column:asc or column:desc")
    query_parser.add_argument("--also", action="append", default=[],
                              help="Additional local dataset mounted as data_2, data_3, ... for SQL JOINs")
    query_parser.add_argument("--max-load-rows", type=integer_between(1, 1000000), default=100000,
                              help="File import row safety cap; exceeding it fails without partial aggregates (default: 100000)")
    query_parser.add_argument("--engine", choices=("auto", "sqlite", "duckdb"), default="auto",
                              help="Execution engine (default: auto; .parquet needs duckdb)")
    query_parser.add_argument("--sheet", help="XLSX worksheet name (default: first worksheet)")
    add_format_flag(query_parser)
    add_delimiter_flag(query_parser)
    output_flags(query_parser)
    sample_parser = sub.add_parser("sample", help="Stream head, tail, reservoir random or equal-strata samples")
    sample_parser.add_argument("path", help="Tabular file or SQLite database path")
    sample_parser.add_argument("--n", type=integer_between(1, 1000), default=20, help="Total sample size (default: 20)")
    sample_parser.add_argument("--mode", choices=("head", "tail", "random", "stratified"), default="head")
    sample_parser.add_argument("--seed", type=int, default=42, help="Deterministic random seed (default: 42)")
    sample_parser.add_argument("--col", help="Stratum column for stratified sampling")
    sample_parser.add_argument("--table", help="SQLite table/view to sample")
    sample_parser.add_argument("--sheet", help="XLSX worksheet name (default: first worksheet)")
    add_format_flag(sample_parser)
    add_delimiter_flag(sample_parser)
    output_flags(sample_parser)
    diff = sub.add_parser("diff", help="Compare two local datasets and summarize schema/value drift")
    diff.add_argument("left", help="Left dataset path")
    diff.add_argument("right", help="Right dataset path")
    diff.add_argument("--table-left", help="SQLite table/view for left input")
    diff.add_argument("--table-right", help="SQLite table/view for right input")
    diff.add_argument("--sheet-left", help="XLSX worksheet name for left input")
    diff.add_argument("--sheet-right", help="XLSX worksheet name for right input")
    add_delimiter_flag(diff, dest="delimiter_left", flag="--delimiter-left")
    add_delimiter_flag(diff, dest="delimiter_right", flag="--delimiter-right")
    diff.add_argument("--key", help="Key column used to count added/removed/changed rows")
    diff.add_argument("--max-scan-rows", type=integer_between(1, 10000000), default=100000,
                      help="Maximum valid rows to scan per side (default: 100000)")
    diff.add_argument("--trim", action="store_true", default=False,
                      help="Ignore leading/trailing whitespace when comparing values")
    diff.add_argument("--ignore-case", action="store_true", default=False,
                      help="Compare string values case-insensitively")
    diff.add_argument("--float-tol", type=non_negative_float, default=None,
                      help="Treat numeric values within this absolute tolerance as unchanged")
    diff.add_argument("--strict-privacy", action="store_true",
                      help="Suppress row, key and category values; incompatible with --float-tol")
    diff.add_argument("--ignore-columns",
                      help="Comma-separated column names or fnmatch glob patterns to exclude from keyed comparisons and drift")
    diff.add_argument("--drift", action="store_true", default=False,
                      help="Compute PSI/category drift across common columns")
    diff.add_argument("--fail-on-drift", choices=("any", "moderate", "major"), default=None,
                      help="Exit 1 when overall drift severity meets the threshold; implies --drift")
    require_complete_flag(diff)
    output_flags(diff)
    check = sub.add_parser("check", help="Validate rows against rule objects or shorthand specs")
    check.add_argument("path", help="Tabular or SQLite/XLSX path; .parquet needs optional duckdb")
    check.add_argument("--propose", action="store_true", default=False,
                       help="Infer a starter JSON rule list from the dataset instead of checking rules")
    check.add_argument("--rules", help="JSON rules file (max 1 MiB) holding a rule list or {\"rules\": [...]}")
    check.add_argument("--rule", action="append", default=[],
                       help="JSON rule object or shorthand, e.g. not_null:id, unique_raw:id, type:amount:number; repeatable")
    check.add_argument("--table", help="SQLite table/view to validate")
    check.add_argument("--sheet", help="XLSX worksheet name (default: first worksheet)")
    check.add_argument("--max-scan-rows", type=integer_between(1, 10000000), default=100000,
                       help="Maximum valid rows to scan (default: 100000)")
    check.add_argument("--max-examples", type=integer_between(0, 5), default=3,
                       help="Failing examples per rule (default: 3; 0 suppresses values)")
    check.add_argument("--strict-privacy", action="store_true", default=False,
                       help="Suppress all failing example values")
    check.add_argument("--strict-malformed", action="store_true", default=False,
                        help="Exit 1 on skipped malformed rows or XLSX error cells (default: report them)")
    require_complete_flag(check)
    add_format_flag(check)
    add_delimiter_flag(check)
    output_flags(check)
    pii = sub.add_parser("pii", help="Detect and mask PII in tabular data or plain text logs")
    pii.add_argument("path", help="Tabular file, SQLite/XLSX/Parquet path, .log/.txt(.gz) or '-' for stdin")
    pii.add_argument("--table", help="SQLite table/view to scan")
    pii.add_argument("--sheet", help="XLSX worksheet name (default: first worksheet)")
    pii.add_argument("--max-scan-rows", type=integer_between(1, 10000000), default=100000,
                     help="Maximum valid rows or log lines to scan (default: 100000)")
    pii.add_argument("--max-examples", type=integer_between(0, 5), default=3,
                     help="Masked examples per PII type/column (default: 3; 0 suppresses values)")
    pii.add_argument("--strict-privacy", action="store_true", default=False,
                     help="Suppress all masked example values")
    pii.add_argument("--fail-on-pii", action="store_true", default=False,
                     help="Exit 1 when any PII is detected")
    require_complete_flag(pii)
    add_format_flag(pii)
    add_delimiter_flag(pii)
    output_flags(pii)
    logs = sub.add_parser("logs", help="Group multiline Python/JS/Java/Go errors with default secret redaction")
    logs.add_argument("path", help="Local .log/.txt path, optionally .gz, or '-' for bounded stdin")
    logs.add_argument("--also", action="append", default=[],
                      help="Additional .log/.txt(.gz) shard path to scan together")
    logs.add_argument("--level", default=None, help="Comma-separated severities (default: ERROR,FATAL; all when --trace is used)")
    logs.add_argument("--trace", default=None, help="Correlation ID; capture the full cross-severity lifecycle")
    logs.add_argument("--grep", help="Python regular expression searched within each event")
    logs.add_argument("--since", help="Inclusive ISO date/datetime; timezone-less values mean UTC")
    logs.add_argument("--until", help="Inclusive ISO date/datetime; timezone-less values mean UTC")
    logs.add_argument("--top", type=integer_between(1, 1000), default=20, help="Top clusters (default: 20)")
    logs.add_argument("--max-scan-rows", type=integer_between(1, 10000000), default=1000000,
                      help="Maximum physical log lines (default: 1000000)")
    logs.add_argument("--format", choices=("log",), default=None,
                      help="Input format for stdin '-'; logs always reads plain text (default: log)")
    redaction = logs.add_mutually_exclusive_group()
    redaction.add_argument("--redact", dest="redact", action="store_true", default=True, help="Redact credentials (default)")
    redaction.add_argument("--no-redact", dest="redact", action="store_false", help="Include original secrets in log samples; use only when authorized")
    output_flags(logs)
    return parser


def _validate_source_options(source, table=None, sheet=None, allow_data_table=False):
    """Reject table/sheet options that do not apply to the detected input format."""
    if table is not None and source.format != "sqlite" and not (allow_data_table and table == "data"):
        raise DataError("invalid_arguments", "--table applies only to SQLite inputs; this input is " + source.format + ".")
    if sheet is not None and source.format != "xlsx":
        raise DataError("invalid_arguments", "--sheet applies only to XLSX inputs; this input is " + source.format + ".")


def _coverage_issues(command, result):
    sources = (result["left"], result["right"]) if command == "diff" else (result,)
    issues = incomplete_input_reasons(sources, result.get("truncated"))
    if command == "diff":
        if result.get("duplicate_key_rows_left") or result.get("duplicate_key_rows_right"):
            issues.append("duplicate_keys")
        if result.get("missing_key_rows_left") or result.get("missing_key_rows_right"):
            issues.append("missing_keys")
        if result.get("drift_sample_insufficient"):
            issues.append("drift_insufficient_sample")
        if result.get("drift_approximate"):
            issues.append("drift_approximate")
    return issues


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")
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
        explicit_limit = getattr(args, "limit", None) is not None
        args.max_chars = args.max_chars or DEFAULT_CHARS
        args.cell_chars = args.cell_chars or DEFAULT_CELL
        args.limit = args.limit or 50
        if not args.command:
            parser.print_help()
            return 0
        if explicit_limit and args.command in ("doctor", "check", "pii", "sample"):
            raise DataError("invalid_arguments", "--limit is not used by " + args.command
                            + "; it applies to query, profile, diff and logs.")
        if args.command == "doctor":
            try:
                duckdb_available = importlib.util.find_spec("duckdb") is not None
            except (ImportError, OSError, ValueError):
                duckdb_available = False
            result = {"runtime": "python " + platform.python_version(), "platform": sys.platform,
                      "optional_accelerators": {"duckdb": {"available": duckdb_available}}}
        elif args.command == "diff":
            left = DataSource(args.left, getattr(args, "table_left", None), getattr(args, "sheet_left", None),
                              delimiter=getattr(args, "delimiter_left", None))
            right = DataSource(args.right, getattr(args, "table_right", None), getattr(args, "sheet_right", None),
                               delimiter=getattr(args, "delimiter_right", None))
            _validate_source_options(left, getattr(args, "table_left", None), getattr(args, "sheet_left", None))
            _validate_source_options(right, getattr(args, "table_right", None), getattr(args, "sheet_right", None))
            result = diff_sources(left, right, args)
        elif args.command == "check":
            if args.propose and (args.rules or args.rule):
                raise DataError("conflicting_options", "Use either --propose or --rules/--rule.")
            if not args.propose and not args.rules and not args.rule:
                raise DataError("invalid_arguments", "Specify --rules or at least one --rule.")
            source = DataSource(args.path, getattr(args, "table", None), getattr(args, "sheet", None),
                                fmt=args.format, delimiter=getattr(args, "delimiter", None))
            _validate_source_options(source, getattr(args, "table", None), getattr(args, "sheet", None))
            result = propose_rules(source, args) if args.propose else check_source(source, args)
        else:
            fmt = args.format
            if fmt is None and args.command == "logs" and str(args.path) == "-":
                fmt = "log"
            source = DataSource(args.path, getattr(args, "table", None), getattr(args, "sheet", None), fmt=fmt,
                                delimiter=getattr(args, "delimiter", None))
            if args.command == "query":
                _validate_source_options(source, getattr(args, "table", None), getattr(args, "sheet", None),
                                         allow_data_table=True)
            elif args.command in ("profile", "sample", "pii"):
                _validate_source_options(source, getattr(args, "table", None), getattr(args, "sheet", None))
            if args.command == "profile":
                if source.format == "sqlite":
                    result = sqlite_profile(source, args, strict_privacy=args.strict_privacy)
                elif source.format == "log":
                    result = analyze_logs(source, args, profile=True)
                else:
                    result = tabular_profile(source, args.max_scan_rows, args.top_k, args.strict_privacy)
            elif args.command == "query":
                result = query(source, args)
            elif args.command == "sample":
                result = sample(source, args)
            elif args.command == "pii":
                result = scan_pii(source, args)
            else:
                result = analyze_logs(source, args)
        issues = _coverage_issues(args.command, result) if getattr(args, "require_complete", False) else None
        if issues is not None:
            result.update({"coverage_complete": not issues, "coverage_issues": issues})
            if args.command == "check" and "passed" in result:
                result["passed"] = result["passed"] and not issues
        payload = {"ok": True, "skill": "easy-datacheck", "command": args.command, **result}
        if issues or (args.command == "check" and not result.get("passed", True)):
            code = 1
        elif args.command == "pii" and args.fail_on_pii and result.get("has_pii"):
            code = 1
        elif args.command == "diff" and args.fail_on_drift:
            severity = result.get("drift_severity", "none")
            if severity == "major" or (severity == "moderate" and args.fail_on_drift in ("any", "moderate")):
                code = 1
    except (DataError, OSError, UnicodeError, sqlite3.Error, sqlite3.Warning, csv.Error, ValueError, RuntimeError, RecursionError, OverflowError, EOFError) as exc:
        code = 2
        error_code = exc.code if isinstance(exc, DataError) else "encoding_error" if isinstance(exc, UnicodeError) else "input_error"
        payload = {"ok": False, "skill": "easy-datacheck", "command": getattr(args, "command", None),
                   "error": {"code": error_code, "message": redact(str(exc))}}
        sys.stderr.write(redact(error_code + ": " + str(exc))[:1000] + "\n")
    except KeyboardInterrupt:
        code = 130
        payload = {"ok": False, "skill": "easy-datacheck", "command": getattr(args, "command", None),
                   "error": {"code": "interrupted", "message": "Interrupted by the operator."}}
        sys.stderr.write("interrupted: Interrupted by the operator.\n")
    except Exception as exc:
        # Last-resort envelope: --json output must stay JSON even for an
        # unexpected exception type.
        code = 2
        detail = redact(str(exc) or type(exc).__name__)
        payload = {"ok": False, "skill": "easy-datacheck", "command": getattr(args, "command", None),
                   "error": {"code": "internal_error", "message": detail}}
        sys.stderr.write(redact("internal_error: " + detail)[:1000] + "\n")
    budget = getattr(args, "max_chars", None) or fallback_budget
    cell_chars = getattr(args, "cell_chars", None) or DEFAULT_CELL
    try:
        encoded = render(payload, budget, cell_chars, secrets=getattr(args, "redact", True) or code != 0)
    except (TypeError, ValueError) as exc:
        code = 2
        detail = redact("Result cannot be serialized: " + str(exc))[:300]
        payload = {"ok": False, "skill": "easy-datacheck", "command": getattr(args, "command", None),
                   "error": {"code": "output_error", "message": detail}}
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        sys.stderr.write("output_error: " + detail + "\n")
    try:
        sys.stdout.write(encoded)
        sys.stdout.flush()
    except (BrokenPipeError, OSError) as exc:
        if not isinstance(exc, BrokenPipeError) and getattr(exc, "errno", None) not in (errno.EPIPE, errno.EINVAL):
            raise
        _silence_broken_pipe()
        return 0
    return code


def _silence_broken_pipe():
    """Point stdout at the null device so the interpreter's final flush succeeds."""
    try:
        fileno = sys.stdout.fileno()
    except (AttributeError, OSError, ValueError):
        return
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, fileno)
        finally:
            os.close(devnull)
    except OSError:
        pass
