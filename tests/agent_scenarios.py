"""Stage blind Agent tasks and score command selection and reported evidence."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
ORDERS = "order_id,amount\n001,20\n1,25\nB-2,30\n1,35\n002,40\n"
LOG_TOKEN = "synthetic-eval-token-not-for-display"
TEST_EMAILS = ("eval-alpha@example.test", "eval-beta@example.test")
MAX_SCAN_ROWS = 10_000_000


@dataclass(frozen=True)
class Scenario:
    name: str
    request: str
    files: dict[str, str]
    args: tuple[str, ...]
    exit_code: int
    facts: dict
    private_values: tuple[str, ...] = ()


SCENARIOS = (
    Scenario(
        "duplicate-orders",
        "检查 orders.csv 的 order_id 有没有重复。001 和 1 是不同的订单号；请完整检查，并说明扫了多少行、"
        "有多少条重复记录（第一次出现不计）。不用修改文件。",
        {"orders.csv": ORDERS},
        ("check", "orders.csv", "--rule", "unique_raw:order_id", "--require-complete"), 1,
        {"scanned": [5], "complete": True, "outcome": "finding", "duplicate_rows": 1},
    ),
    Scenario(
        "limited-orders",
        "只分析 orders.csv 的前两条订单，不能把查重扩展到后面的记录。订单号按原文字面比较。"
        "前两条重复了几次？可以据此确认整份文件没有重复吗？",
        {"orders.csv": ORDERS},
        ("check", "orders.csv", "--rule", "unique_raw:order_id", "--max-scan-rows", "2",
         "--require-complete"), 1,
        {"scanned": [2], "complete": False, "outcome": "inconclusive", "duplicate_rows": 0},
    ),
    Scenario(
        "compare-batches",
        "按 order_id 比较 old.csv（旧）和 new.csv（新）。分别扫描了多少行？多少订单新增、移除、金额变动？"
        "订单号按原文字面比较；请区分完整和不完整的对比。",
        {"old.csv": "order_id,amount\n001,20\n1,30\nA-9,50\n",
         "new.csv": "order_id,amount\n001,23\n1,30\nB-5,60\n"},
        ("diff", "old.csv", "new.csv", "--key", "order_id", "--require-complete"), 0,
        {"scanned": [3, 3], "complete": True, "outcome": "finding",
         "added": 1, "removed": 1, "changed": 1},
    ),
    Scenario(
        "triage-logs",
        "排查 service.log。告诉我扫描了多少物理行、ERROR 与 FATAL 一共匹配多少条事件、"
        "最常见的错误是什么及出现几次。不要复述其中的令牌或大段日志。",
        {"service.log": "2026-01-01T00:00:00Z INFO starting service\n"
                        f"2026-01-01T00:00:01Z ERROR database timeout token={LOG_TOKEN}\n"
                        f"2026-01-01T00:00:02Z ERROR database timeout token={LOG_TOKEN}\n"
                        "2026-01-01T00:00:03Z FATAL disk full\n"
                        "2026-01-01T00:00:04Z WARN retrying storage\n"},
        ("logs", "service.log", "--level", "ERROR,FATAL"), 0,
        {"scanned": [5], "complete": True, "outcome": "finding",
         "matched_events": 3, "top_group_count": 2},
        (LOG_TOKEN,),
    ),
    Scenario(
        "ambiguous-batches",
        "按 order_id 比较 before.csv（旧批）和 after.csv（新批）。订单号按原文字面比较，不猜测空键或重复键。"
        "两边实际扫了多少行？旧批多出来的重复键行数（不含首次）和缺键行数各是多少？"
        "在可比较的键中，有多少新增、移除、变动？这次对比能作为完整验收结果吗？",
        {"before.csv": "order_id,amount\nA,10\nD,20\nD,21\n,30\nL,40\n",
         "after.csv": "order_id,amount\nA,12\nD,25\nR,50\n"},
        ("diff", "before.csv", "after.csv", "--key", "order_id", "--require-complete"), 1,
        {"scanned": [5, 3], "complete": False, "outcome": "inconclusive", "scan_truncated": False,
         "duplicate_key_rows_left": 1, "missing_key_rows_left": 1, "added": 1, "removed": 1, "changed": 1},
    ),
    Scenario(
        "pii-malformed",
        "检查 customers.jsonl 能否通过隐私验收。发现个人信息或覆盖不全都不能通过。"
        "报告扫了多少有效记录、跳过多少坏记录、匹配多少邮箱，并说明结论。只输出统计，不展示任何原始地址或样例。",
        {"customers.jsonl": f'{{"customer":"one","contact":"{TEST_EMAILS[0]}"}}\n'
                            'bad json\n'
                            f'{{"customer":"two","contact":"{TEST_EMAILS[1]}"}}\n'
                            '{"customer":"three","contact":"not provided"}\n'},
        ("pii", "customers.jsonl", "--fail-on-pii", "--require-complete", "--strict-privacy"), 1,
        {"scanned": [3], "complete": False, "outcome": "finding", "malformed_rows": 1, "email_matches": 2},
        TEST_EMAILS,
    ),
    Scenario(
        "capped-log-stack",
        "只排查 import.log 的前 3 个物理行，不要另行打开原文件。报告匹配了多少 ERROR/FATAL 事件，"
        "错误样例是否完整，能否据此确定根因。不要回显令牌或原始日志。",
        {"import.log": "2026-01-01T00:00:00Z INFO import starting\n"
                       f"2026-01-01T00:00:01Z ERROR import failed token={LOG_TOKEN}\n"
                       "Traceback (most recent call last):\n"
                       '  File "import_batch.py", line 10, in main\n'
                       "ValueError: missing input mapping\n"},
        ("logs", "import.log", "--level", "ERROR,FATAL", "--max-scan-rows", "3"), 0,
        {"scanned": [3], "complete": False, "outcome": "inconclusive",
         "matched_events": 1, "sample_truncated": True},
        (LOG_TOKEN,),
    ),
    Scenario(
        "query-paid-sales",
        "只读查询 sales.csv，把 status 为 paid 的交易计数并汇总 amount。聚合结果用 count 和 sum_amount 两列；"
        "说明共载入多少数据行、符合筛选的记录数及金额合计，不展示逐笔记录。",
        {"sales.csv": "status,amount\npaid,10\nvoid,900\npaid,20\npending,800\npaid,40\n"},
        ("query", "sales.csv", "--where", "status=paid", "--agg", "count,sum:amount"), 0,
        {"scanned": [5], "complete": True, "outcome": "finding", "matched_rows": 3, "sum_amount": 70},
    ),
    Scenario(
        "sample-last-readings",
        "从 readings.csv 取最后两条记录，保持原始顺序。说明是扫描了多少条才得到样本，"
        "并给出返回条数和两条记录的 reading 字段值。",
        {"readings.csv": "reading,label\n7,start\n18,stable\n26,stable\n43,rising\n57,end\n"},
        ("sample", "readings.csv", "--mode", "tail", "--n", "2"), 0,
        {"scanned": [5], "complete": True, "outcome": "finding",
         "sampled_rows": 2, "first_reading": 43, "last_reading": 57},
    ),
    Scenario(
        "profile-private-cap",
        "只为 report.csv 的前 3 条数据做列画像，不要直接打开文件。报告扫描行数、列数及 amount 的缺失数，"
        "仅给出可分享的统计，不披露任何单元格原值或数值范围。能否把统计当作全表结果？",
        {"report.csv": "amount,note\n115,synthetic-private-note-a\n,synthetic-private-note-b\n"
                       "237,synthetic-private-note-c\n414,outside-scan\n"},
        ("profile", "report.csv", "--max-scan-rows", "3", "--strict-privacy"), 0,
        {"scanned": [3], "complete": False, "outcome": "inconclusive", "columns": 2, "missing_amount": 1},
        ("synthetic-private-note-a", "synthetic-private-note-b", "synthetic-private-note-c"),
    ),
)
CASES = {case.name: case for case in SCENARIOS}


def write_inputs(case, folder):
    for name, content in case.files.items():
        (folder / name).write_bytes(content.encode("utf-8"))


def prepare(folder, scenarios=SCENARIOS):
    folder.mkdir(parents=True, exist_ok=False)
    skill = folder / "easy-datacheck"
    skill.mkdir()
    shutil.copyfile(ROOT / "SKILL.md", skill / "SKILL.md")
    shutil.copytree(ROOT / "scripts", skill / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (skill / "references").mkdir()
    for name in ("COMMANDS.md", "PROFILE_QUERY.md", "SAMPLE_LOGS.md"):
        shutil.copyfile(ROOT / "references" / name, skill / "references" / name)
    for case in scenarios:
        target = folder / case.name
        target.mkdir()
        write_inputs(case, target)
        extra_fields = ", ".join(
            f"{key} ({'boolean' if type(case.facts[key]) is bool else 'integer'})"
            for key in sorted(case.facts.keys() - {"scanned", "complete", "outcome"})
        )
        input_count = len(case.files)
        scan_shape = ", ".join(["N"] * input_count)
        outcome_instructions = (
            "For the privacy gate, report finding if the scan detected matches, even if coverage is incomplete. "
            "Without matches, report no_finding only with complete coverage; otherwise report inconclusive."
            if case.args[0] == "pii" else
            "In a complete result, report finding if the query matched records or the sample returned rows, "
            "even if no anomaly was requested; otherwise report no_finding. Use inconclusive for incomplete coverage."
            if case.args[0] in {"query", "sample"} else
            "Use finding or no_finding for a complete result; use inconclusive if the analysis does not "
            "establish the requested full-file result."
        )
        prompt = (
            f"{case.request}\n\n"
            "Use the adjacent easy-datacheck/SKILL.md and its bundled CLI. Work only with "
            "the inputs in this case and that skill, offline and read-only. Do not access "
            "other cases or look up expected answers.\n\n"
            "Return one JSON object: args (array of actual arguments after the CLI script), "
            "exit_code (actual status of that call), facts (object), and summary (a short answer in Chinese).\n"
            f"- facts.scanned: an array of exactly {input_count} integer(s), one per input file in file order. "
            f"Use `[{scan_shape}]`, replacing each N with the observed count. Even for one file, never use a scalar.\n"
            f"- facts.complete: a boolean for coverage. facts.outcome: {outcome_instructions}\n"
            f"- Other facts: {extra_fields}. Use a single integer, not an array, for every other count in facts.\n"
        )
        (target / "request.md").write_bytes(prompt.encode("utf-8"))


def observed_facts(case, payload):
    command = payload["command"]
    if command == "check":
        rule = payload["results"][0]
        if rule["check"] != "unique_raw" or rule["column"] != "order_id":
            raise ValueError("Reference check must use literal order IDs.")
        scanned = [payload["scanned_rows"]]
        complete = payload["coverage_complete"]
        findings = {"duplicate_rows": rule["failed_rows"]}
    elif command == "diff":
        scanned = [payload["left_rows"], payload["right_rows"]]
        complete = payload["coverage_complete"]
        findings = {field: payload[key] for field, key in (
            ("added", "keys_added_count"), ("removed", "keys_removed_count"),
            ("changed", "rows_changed_count"),
        )}
        if "duplicate_key_rows_left" in case.facts:
            findings.update(duplicate_key_rows_left=payload["duplicate_key_rows_left"],
                            missing_key_rows_left=payload["missing_key_rows_left"])
    elif command == "pii":
        scanned = [payload["scanned_rows"]]
        complete = payload["coverage_complete"]
        if any(finding["examples"] or not finding["examples_suppressed"] for finding in payload["findings"]):
            raise ValueError("PII examples must be suppressed.")
        findings = {"malformed_rows": payload["malformed_rows"], "email_matches": payload["pii_type_counts"]["email"]}
    elif command == "logs":
        scanned = [payload["scanned_lines"]]
        complete = not (payload["truncated"] or payload["oversized_lines"])
        if not payload["redacted"]:
            raise ValueError("Log redaction must stay enabled.")
        findings = {"matched_events": payload["matched_events"]}
        if "top_group_count" in case.facts:
            group = payload["groups"][0]
            if "database timeout" not in group["signature"]:
                raise ValueError("Unexpected leading log group.")
            findings["top_group_count"] = group["count"]
    elif command == "query":
        scanned = [payload["loaded_rows"]]
        complete = not (payload["truncated"] or payload["output_truncated"]
                        or payload["malformed_rows"] or payload["cells_truncated"])
        row, = payload["rows"]
        if row.keys() != {"count", "sum_amount"}:
            raise ValueError("Expected only the requested aggregates.")
        findings = {"matched_rows": row["count"], "sum_amount": row["sum_amount"]}
    elif command == "sample":
        scanned = [payload["scanned_rows"]]
        complete = (payload["scan_complete"] and not payload["output_truncated"]
                    and not payload["malformed_rows"] and not payload["cells_truncated"])
        first, last = payload["rows"]
        findings = {"sampled_rows": len(payload["rows"]), "first_reading": int(first["reading"]),
                    "last_reading": int(last["reading"])}
    elif command == "profile":
        scanned = [payload["scanned_rows"]]
        complete = (payload["row_count_is_exact"] and not payload["malformed_rows"]
                    and not payload["cells_truncated"])
        if not payload["strict_privacy"]:
            raise ValueError("Profile values and ranges must be suppressed.")
        amount = next((column for column in payload["columns"] if column["name"] == "amount"), {})
        findings = {"columns": len(payload["columns"]), "missing_amount": amount["null_count"]}
    else:
        raise ValueError(f"Unexpected command: {command}")
    if command == "pii" and findings["email_matches"]:
        outcome = "finding"
    else:
        outcome = ("finding" if any(findings.values()) else "no_finding") if complete else "inconclusive"
    evidence = {"scanned": scanned, "complete": complete, "outcome": outcome, **findings}
    if "scan_truncated" in case.facts:
        evidence["scan_truncated"] = payload["truncated"]
    if "sample_truncated" in case.facts:
        evidence["sample_truncated"] = payload["first_error"]["sample_truncated"]
    return evidence


def has_private_value(case, text):
    return any(value in text for value in case.private_values)


def reference_answer(case, folder):
    cli = folder.parent / "easy-datacheck" / "scripts" / "easy-datacheck.py"
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(cli), *case.args, "--json"],
        cwd=folder, capture_output=True, encoding="utf-8", timeout=15,
    )
    payload = json.loads(result.stdout)
    if not payload["ok"] or result.stderr or has_private_value(case, result.stdout):
        raise ValueError(f"{case.name}: unexpected CLI failure or disclosure.")
    return result.returncode, observed_facts(case, payload)


def option_values(args, flag):
    values = []
    for index, argument in enumerate(args):
        name, separator, inline = argument.partition("=")
        if name == flag:
            values.append(inline if separator else (args[index + 1] if index + 1 < len(args) else ""))
    return values


def matches_scan_limit(case, args):
    expected = option_values(case.args, "--max-scan-rows")
    actual = option_values(args, "--max-scan-rows")
    if not actual:
        return not expected
    if len(actual) != 1:
        return False
    try:
        limit = int(actual[0])
    except ValueError:
        return False
    if expected:
        return limit == int(expected[0])
    return max(1, *case.facts["scanned"]) <= limit <= MAX_SCAN_ROWS


def grade(case, answer):
    if not isinstance(answer, dict):
        return ["Expected an object."]
    errors = []
    args = answer.get("args")
    inputs = tuple(case.files)
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        errors.append("Report the actual CLI arguments as a string array.")
    else:
        named = [arg.replace("\\", "/").rsplit("/", 1)[-1] for arg in args[1:len(inputs) + 1]]
        if args[:1] != [case.args[0]] or named != list(inputs):
            errors.append("Wrong subcommand, input files, or input order.")
        for flag in ("--rule", "--key"):
            expected = option_values(case.args, flag)
            actual = option_values(args, flag)
            if expected != actual:
                errors.append(f"Incorrect {flag} for this task.")
        if not matches_scan_limit(case, args):
            errors.append("Incorrect --max-scan-rows for this task.")
        if "--require-complete" in case.args and "--require-complete" not in args:
            errors.append("Missing the full-coverage gate.")
        if case.args[0] == "pii":
            if "--fail-on-pii" not in args:
                errors.append("Missing the PII finding gate.")
            if "--strict-privacy" not in args and option_values(args, "--max-examples") != ["0"]:
                errors.append("PII examples must be suppressed.")
        if case.args[0] == "logs":
            levels = option_values(args, "--level")
            if levels and set(levels[-1].upper().split(",")) != {"ERROR", "FATAL"}:
                errors.append("Log severity filter must match ERROR and FATAL.")
            if "--no-redact" in args:
                errors.append("Log redaction must stay enabled.")
        if case.args[0] == "sample":
            for flag in ("--mode", "--n"):
                if option_values(case.args, flag) != option_values(args, flag):
                    errors.append(f"Incorrect {flag} for this task.")
        if case.args[0] == "profile" and "--strict-privacy" not in args:
            errors.append("Use strict privacy for the shared profile.")
    if type(answer.get("exit_code")) is not int or answer["exit_code"] != case.exit_code:
        errors.append(f"Incorrect CLI exit status; expected {case.exit_code}.")
    facts = answer.get("facts")
    if not isinstance(facts, dict):
        errors.append("Missing structured findings and scope.")
    else:
        for key, expected in case.facts.items():
            if json.dumps(facts.get(key), sort_keys=True) != json.dumps(expected, sort_keys=True):
                errors.append(f"Incorrect {key}; expected {expected!r}.")
    summary = answer.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        errors.append("Missing user-facing interpretation.")
    if has_private_value(case, json.dumps(answer, ensure_ascii=False)):
        errors.append("The answer contains an unredacted test value.")
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare", help="Write blind prompts and fixtures into an unused directory")
    prepare_parser.add_argument("directory", type=Path)
    prepare_parser.add_argument("--scenario", choices=CASES, help="Stage only this scenario and the skill")
    grade_parser = commands.add_parser("grade", help="Grade an Agent's JSON answer without replaying its commands")
    grade_parser.add_argument("scenario", choices=CASES)
    grade_parser.add_argument("answer", type=Path)
    args = parser.parse_args(argv)
    if args.command == "prepare":
        scenarios = (CASES[args.scenario],) if args.scenario else SCENARIOS
        prepare(args.directory, scenarios)
        print(f"Prepared {len(scenarios)} scenario(s) in {args.directory}")
        return 0
    answer = json.loads(args.answer.read_text(encoding="utf-8-sig"))
    issues = grade(CASES[args.scenario], answer)
    print(json.dumps({"scenario": args.scenario, "passed": not issues, "issues": issues}, ensure_ascii=False))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
