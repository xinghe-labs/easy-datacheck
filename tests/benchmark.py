"""Benchmark the local CLI with deterministic fixtures and fresh child processes."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "easy-datacheck.py"
DEFAULT_WORKLOADS = ("check", "diff", "logs")
WIDE_FIELDS = tuple(f"field_{index:02d}" for index in range(1, 64))
WIDE_CHANGED_FIELDS = 32
WIDE_PREVIEW_LIMIT = 5
WORKLOADS = {
    "check": ("check", "old.csv", "--rule", "unique_raw:order_id", "--require-complete"),
    "diff": ("diff", "old.csv", "new.csv", "--key", "order_id", "--require-complete"),
    "logs": ("logs", "events.log", "--level", "ERROR,FATAL", "--top", "5"),
    "diff-wide": ("diff", "wide-old.csv", "wide-new.csv", "--key", "order_id", "--require-complete",
                  "--limit", str(WIDE_PREVIEW_LIMIT)),
}
INPUTS = {
    "check": ("old.csv",), "diff": ("old.csv", "new.csv"), "logs": ("events.log",),
    "diff-wide": ("wide-old.csv", "wide-new.csv"),
}


def peak_resident_bytes():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (field, ctypes.c_size_t) for field in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage",
                )
            ]

        process = ctypes.WinDLL("kernel32").GetCurrentProcess
        process.argtypes = []
        process.restype = wintypes.HANDLE
        get_info = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
        get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not get_info(process(), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return counters.PeakWorkingSetSize

    if sys.platform not in {"linux", "darwin"}:
        raise RuntimeError("Peak memory is supported on Windows, Linux and macOS.")
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak * 1024 if sys.platform == "linux" else peak


def worker(args):
    sys.path.insert(0, str(CLI.parent))
    from lib.cli import main

    exit_code = main(args)
    print(json.dumps({"peak_resident_bytes": peak_resident_bytes()}), file=sys.stderr)
    return exit_code


def make_inputs(folder, size):
    folder.mkdir()
    with ExitStack() as stack:
        old, new, log = (
            stack.enter_context((folder / name).open("w", encoding="utf-8", newline="\n"))
            for name in ("old.csv", "new.csv", "events.log")
        )
        for stream in (old, new):
            stream.write("order_id,region,amount\n")
        for index in range(size):
            prefix = f"{index:08d},region-{index % 8}"
            amount = index % 100
            changed = index % 10 == 0
            old.write(f"{prefix},{amount}\n")
            new.write(f"{prefix},{amount + changed}\n")
            event = "ERROR database timeout" if changed else "INFO request completed"
            timestamp = f"2026-01-01T{index // 3600 % 24:02d}:{index // 60 % 60:02d}:{index % 60:02d}Z"
            log.write(f"{timestamp} {event}\n")


def make_wide_inputs(folder, size):
    shift = size // 20
    for name, keys, right_side in (
        ("wide-old.csv", range(size), False),
        ("wide-new.csv", range(size + shift - 1, shift - 1, -1), True),
    ):
        with (folder / name).open("w", encoding="utf-8", newline="\n") as stream:
            stream.write("order_id," + ",".join(WIDE_FIELDS) + "\n")
            for key in keys:
                delta = int(right_side and key % 2 == 0)
                values = ",".join(f"{(key + index + delta * (index <= WIDE_CHANGED_FIELDS)) % 10_000:04d}"
                                  for index in range(1, len(WIDE_FIELDS) + 1))
                stream.write(f"{key:08d},{values}\n")


def expected_diff(size, shift, changed):
    return {"left_rows": size, "right_rows": size, "key_comparison_complete": True, "coverage_complete": True,
            "rows_changed_count": changed, "keys_added_count": shift, "keys_removed_count": shift}


def verify_workload(workload, payload, size):
    shift = size // 20
    first_changed = shift + shift % 2
    expected = {
        "check": {"scanned_rows": size, "passed": True, "coverage_complete": True},
        "diff": expected_diff(size, 0, (size + 9) // 10),
        "logs": {"scanned_lines": size, "matched_events": (size + 9) // 10, "oversized_lines": 0},
        "diff-wide": expected_diff(size, shift, (size + 1) // 2 - (shift + 1) // 2),
    }[workload]
    if not payload["ok"] or payload["truncated"] or payload["output_truncated"] or any(
        payload.get(field) != value for field, value in expected.items()
    ):
        raise RuntimeError(f"{workload} at {size} did not complete the expected workload: {payload}")
    if workload == "diff-wide":
        last_preview = min(size, first_changed + 2 * WIDE_PREVIEW_LIMIT)
        key_preview_limit = min(shift, WIDE_PREVIEW_LIMIT)
        changed_keys = [f"{key:08d}" for key in range(first_changed, last_preview, 2)]
        added_keys = [f"{size + shift - 1 - offset:08d}" for offset in range(key_preview_limit)]
        removed_keys = [f"{key:08d}" for key in range(key_preview_limit)]
        previews = payload["rows_changed"]
        if (payload["keys_added"] != added_keys or payload["keys_removed"] != removed_keys
                or [preview["key"] for preview in previews] != changed_keys
                or any(preview["changed_columns"] != list(WIDE_FIELDS[:20])
                       or not preview["changed_columns_truncated"] for preview in previews)):
            raise RuntimeError(f"{workload} at {size} returned unexpected previews: {payload}")


def measure(folder, workload, args, size):
    command = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker", *args]
    with tempfile.TemporaryDirectory(prefix="worker-", dir=folder) as scratch:
        env = dict(os.environ, TMPDIR=scratch, TEMP=scratch, TMP=scratch)
        start = time.perf_counter()
        result = subprocess.run(command, cwd=folder, capture_output=True, encoding="utf-8", timeout=600, env=env)
        seconds = time.perf_counter() - start
    if result.returncode:
        raise RuntimeError(f"{workload} at {size} failed (exit {result.returncode}):\n"
                           f"{result.stdout}\n{result.stderr}")
    payload = json.loads(result.stdout)
    verify_workload(workload, payload, size)
    peak = json.loads(result.stderr)["peak_resident_bytes"]
    if peak <= 0:
        raise RuntimeError("The OS returned no usable peak memory measurement.")
    return {"seconds": seconds, "peak_resident_bytes": peak}, payload.get("key_store")


def benchmark(sizes, workloads, repeats, warmups=1):
    runtime = {
        "python": platform.python_version(), "platform": platform.platform(),
        "machine": platform.machine(), "logical_cpus": os.cpu_count(),
        "peak_source": "PeakWorkingSetSize" if sys.platform == "win32" else "ru_maxrss",
    }
    version = subprocess.run([sys.executable, "-I", "-B", str(CLI), "--version"],
                             capture_output=True, encoding="utf-8", check=True, timeout=15).stdout.strip()
    workloads = tuple(dict.fromkeys(workloads))
    results = []
    with tempfile.TemporaryDirectory(prefix="datacheck-benchmark-") as temporary:
        for size in dict.fromkeys(sizes):
            folder = Path(temporary) / str(size)
            if any(workload != "diff-wide" for workload in workloads):
                make_inputs(folder, size)
            else:
                folder.mkdir()
            if "diff-wide" in workloads:
                make_wide_inputs(folder, size)
            for workload in workloads:
                args = [*WORKLOADS[workload], "--max-scan-rows", str(size), "--json"]
                for _ in range(warmups):
                    measure(folder, workload, args, size)
                runs = [measure(folder, workload, args, size) for _ in range(repeats)]
                samples = [sample for sample, _ in runs]
                result = {
                    "workload": workload, "records_per_input": size, "cli_args": args,
                    "input_bytes": sum((folder / file).stat().st_size for file in INPUTS[workload]),
                    "median_seconds": statistics.median(sample["seconds"] for sample in samples),
                    "max_peak_resident_bytes": max(sample["peak_resident_bytes"] for sample in samples),
                    "samples": samples,
                }
                if workload in ("diff", "diff-wide"):
                    result["key_stores"] = sorted({store for _, store in runs})
                results.append(result)
    return {"cli_version": version, "runtime": runtime, "warmups": warmups, "repeats": repeats, "results": results}


def integer_between(low, high):
    def parse(value):
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("Expected an integer.") from exc
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"Expected a value from {low} to {high}.")
        return number
    return parse


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--worker"]:
        return worker(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=integer_between(1, 1_000_000), nargs="+",
                        default=[1_000, 10_000, 100_000], metavar="N", help="Records per input")
    parser.add_argument("--workloads", choices=WORKLOADS, nargs="+", default=DEFAULT_WORKLOADS)
    parser.add_argument("--repeats", type=integer_between(1, 20), default=3, metavar="N")
    parser.add_argument("--warmups", type=integer_between(0, 20), default=1, metavar="N")
    args = parser.parse_args(argv)
    print(json.dumps(benchmark(args.sizes, args.workloads, args.repeats, args.warmups), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
