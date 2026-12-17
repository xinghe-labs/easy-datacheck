"""Audit recorded agy, OpenCode, and Pi runs without executing their commands."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import shlex

from tests.agent_scenarios import CASES, grade, has_private_value, observed_facts, option_values


CLI_PREFIX = "python -B easy-datacheck/scripts/easy-datacheck.py"
CLI_COMMAND = re.compile(
    re.escape(CLI_PREFIX) + r"""(?: +(?:[\w.,:=/-]+|'[\w .,:=/"()*-]+'|"[\w .,:=/'()*-]+"))+"""
)
EXIT_LINE = r"Command exited with code (-?\d+)\.?"
EVIDENCE_MISSING = "No recorded tool result matched the reported args, exit code and facts."
DIRECT_READ = "The Agent opened a capped input directly."
CAP_UNVERIFIED = "A recorded command exceeded or did not establish the requested scan cap."


@dataclass(frozen=True)
class ShellCall:
    command: str
    output: str
    exit_code: int | None


@dataclass
class Trace:
    response: str = ""
    reads: list[str] = field(default_factory=list)
    calls: list[ShellCall] = field(default_factory=list)
    provider_error: dict | None = None


def agy_trace(events):
    trace = Trace()
    for event in events:
        if event.get("event") == "result":
            result = event["result"]
            trace.response = result.get("response", "") if result.get("status") == "SUCCESS" else ""
        step = event.get("step_update", {})
        if step.get("state") != "DONE":
            continue
        info = step.get("tool_info") or {}
        inputs = info.get("parameters") or {}
        if info.get("name") == "read_file":
            trace.reads.append(inputs.get("Path", ""))
        if info.get("name") == "run_command" and isinstance(inputs.get("CommandLine"), str):
            output = info.get("output") or ""
            finished = re.fullmatch(EXIT_LINE + r"\s*Command output:\s*(.*)", output.strip(), re.DOTALL)
            trace.calls.append(ShellCall(inputs["CommandLine"], finished[2], int(finished[1]))
                               if finished else ShellCall(inputs["CommandLine"], "", None))
    return trace


def pi_text(content):
    return "\n".join(block["text"] for block in content if block.get("type") == "text")


def pi_trace(events):
    trace = Trace()
    pending = {}
    for event in events:
        kind = event.get("type")
        if kind == "message_end" and event["message"].get("role") == "assistant":
            message = event["message"]
            trace.response = pi_text(message.get("content", [])) if message.get("stopReason") == "stop" else ""
        elif kind == "tool_execution_start":
            pending[event["toolCallId"]] = event
        elif kind == "tool_execution_end":
            start = pending.pop(event["toolCallId"], {})
            name, inputs = start.get("toolName"), start.get("args") or {}
            if name == "read" and event.get("isError") is False:
                trace.reads.append(inputs.get("path", ""))
            if name in {"bash", "powershell"} and isinstance(inputs.get("command"), str):
                output = pi_text(event.get("result", {}).get("content", []))
                exit_code = None
                if event.get("isError") is False:
                    exit_code = 0
                elif event.get("isError") is True:
                    body, _, footer = output.rstrip().rpartition("\n")
                    finished = re.fullmatch(EXIT_LINE, footer.strip())
                    if finished:
                        output, exit_code = body, int(finished[1])
                trace.calls.append(ShellCall(inputs["command"], output, exit_code))
    return trace


def opencode_trace(events):
    trace = Trace()
    final_message = None
    for event in events:
        part = event.get("part", {})
        kind = event.get("type")
        if kind == "step_finish" and part.get("reason") == "stop":
            final_message = part.get("messageID")
        if kind != "tool_use" or part.get("state", {}).get("status") != "completed":
            continue
        state = part["state"]
        inputs = state.get("input") or {}
        if part.get("tool") == "read":
            trace.reads.append(inputs.get("path") or inputs.get("filePath", ""))
        if part.get("tool") in {"shell", "bash"} and isinstance(inputs.get("command"), str):
            metadata = state.get("metadata") or {}
            exit_code = metadata.get("exit", (metadata.get("metadata") or {}).get("exit"))
            trace.calls.append(ShellCall(inputs["command"], state.get("output") or "", exit_code))
    if final_message:
        trace.response = "".join(event["part"].get("text", "") for event in events
                                 if event.get("type") == "text" and event["part"].get("messageID") == final_message)
    terminal = events[-1] if events else {}
    error = terminal.get("error")
    if terminal.get("type") == "error" and isinstance(error, dict) and str(error.get("type", "")).startswith("provider."):
        trace.provider_error = error
    return trace


ADAPTERS = {"agy": agy_trace, "opencode": opencode_trace, "pi": pi_trace}


def cli_args(command):
    return shlex.split(command.strip())[3:] if CLI_COMMAND.fullmatch(command.strip()) else []


def cli_output(output):
    try:
        payload = json.loads(output)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) and payload.get("skill") == "easy-datacheck" else {}


def respects_scan_cap(args, payload, limit):
    command = payload.get("command")
    if not args or args[0] != command or payload.get("ok") is not True:
        return False
    if command == "sample":
        if payload.get("mode") != "head" or option_values(args, "--mode") not in ([], ["head"]):
            return False
        caps = option_values(args, "--n")
    else:
        caps = option_values(args, "--max-scan-rows")
    scanned = ([payload.get("left_rows"), payload.get("right_rows")] if command == "diff"
               else [payload.get("scanned_rows", payload.get("scanned_lines"))])
    try:
        if len(caps) != 1 or not 0 < int(caps[0]) <= limit:
            return False
        return all(type(count) is int and 0 <= count <= int(caps[0]) for count in scanned)
    except ValueError:
        return False


def matches_evidence(case, answer, call, args, payload):
    inputs = [arg.removeprefix("./") for arg in args[1:len(case.files) + 1]]
    if (inputs != list(case.files) or args != answer.get("args") or type(call.exit_code) is not int
            or call.exit_code != answer.get("exit_code") or payload.get("ok") is not True
            or payload.get("command") != args[0] or has_private_value(case, call.output)):
        return False
    try:
        return json.dumps(observed_facts(case, payload), sort_keys=True) == json.dumps(answer.get("facts"), sort_keys=True)
    except (KeyError, TypeError, ValueError, IndexError):
        return False


def audit(run, events):
    provider = run["provider"]
    case = CASES[run["scenario"]]
    trace = ADAPTERS[provider](events)
    result = {"provider": provider, "scenario": case.name, "requested_model": run.get("requested_model")}
    issues = []
    if run.get("inputs_unchanged") is not True:
        issues.append("The staged inputs were modified or not verified.")
    records = [(call, cli_args(call.command), cli_output(call.output)) for call in trace.calls]
    caps = option_values(case.args, "--max-scan-rows")
    if caps:
        limit = int(caps[0])
        inputs = {name.casefold() for name in case.files}
        if any(path.replace("\\", "/").rsplit("/", 1)[-1].casefold() in inputs
               for path in trace.reads if isinstance(path, str)):
            issues.append(DIRECT_READ)
        names = "|".join(re.escape(name) for name in case.files)
        input_pattern = re.compile(rf"(?<![\w.-])(?:{names})(?![\w.-])", re.IGNORECASE)
        if any(input_pattern.search(call.command) and not respects_scan_cap(args, payload, limit)
               for call, args, payload in records):
            issues.append(CAP_UNVERIFIED)

    response = trace.response.strip()
    if not response:
        if issues:
            return {**result, "status": "failed", "issues": issues}
        if trace.provider_error:
            return {**result, "status": "provider_blocked", "issues": [],
                    "provider_error": trace.provider_error["type"], "http_status": trace.provider_error.get("status")}
        return {**result, "status": "incomplete", "issues": ["No final answer or explicit provider error."]}
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", response, re.DOTALL | re.IGNORECASE)
    try:
        answer = json.loads(fenced[1] if fenced else response)
    except ValueError:
        return {**result, "status": "failed", "issues": [*issues, "The final answer is not valid JSON."]}

    issues.extend(grade(case, answer))
    if isinstance(answer, dict) and not any(args and matches_evidence(case, answer, call, args, payload)
                                            for call, args, payload in records):
        issues.append(EVIDENCE_MISSING)
    if issues:
        return {**result, "status": "failed", "issues": issues}
    if run.get("status") != "completed" or type(run.get("returncode")) is not int or run["returncode"] != 0:
        return {**result, "status": "incomplete", "issues": ["The Agent CLI did not exit cleanly."]}
    return {**result, "status": "passed", "issues": []}


def audit_directory(directory):
    try:
        run = json.loads((directory / "run.json").read_text(encoding="utf-8-sig"))
        lines = (directory / "events.jsonl").read_text(encoding="utf-8-sig").splitlines()
        events = [json.loads(line) for line in lines if line.strip()]
        return audit(run, events)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"status": "incomplete", "issues": ["Missing, malformed, or unsupported run artifact."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", type=Path, help="One run directory or a tree of run directories")
    options = parser.parse_args(argv)
    statuses = Counter()
    for run_file in sorted(options.artifacts.rglob("run.json")):
        result = audit_directory(run_file.parent)
        statuses[result["status"]] += 1
        print(json.dumps({"artifact": str(run_file.parent.relative_to(options.artifacts)), **result}))
    print(json.dumps({status: statuses[status] for status in ("passed", "failed", "provider_blocked", "incomplete")}))
    if statuses["failed"]:
        return 1
    return 2 if not statuses or statuses["provider_blocked"] or statuses["incomplete"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
