#!/usr/bin/env python3
"""easy-datakit — zero-dependency CLI script (Python >= 3.9 stdlib)."""
from __future__ import annotations

import argparse
import json
import platform
import sys


def run_doctor() -> dict[str, object]:
    return {
        "ok": True,
        "skill": "easy-datakit",
        "runtime": f"python {platform.python_version()}",
        "platform": sys.platform,
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        prog="easy-datakit",
        description="Zero-dependency profiler, SQL/filter query runner, sampler, and error-log stack triager for CSV, TSV, JSONL, SQLite, and large logs.",
    )
    sub = parser.add_subparsers(dest="cmd")
    doc = sub.add_parser("doctor", help="Check runtime health")
    doc.add_argument("--json", action="store_true", help="Emit JSON output")

    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0
    if args.cmd == "doctor":
        res = run_doctor()
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"{res['skill']}: ok ({res['runtime']})")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
