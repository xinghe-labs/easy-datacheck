from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from tests.agent_audit import CAP_UNVERIFIED, CLI_PREFIX, DIRECT_READ, EVIDENCE_MISSING, audit, main
from tests.agent_scenarios import CASES


CASE = CASES["limited-orders"]
ARGS = [*CASE.args, "--json"]
ANSWER = {"args": ARGS, "exit_code": 1, "facts": CASE.facts,
          "summary": "前两条没有重复；扫描范围不完整，无法判断整份文件是否有重复。"}
RESULT = {"skill": "easy-datacheck", "ok": True, "command": "check", "scanned_rows": 2,
          "coverage_complete": False, "results": [{"check": "unique_raw", "column": "order_id", "failed_rows": 0}]}
RUN = {"provider": "opencode", "scenario": CASE.name, "status": "completed", "returncode": 0,
       "inputs_unchanged": True}
PROVIDER_REFUSAL = {"type": "error", "error": {"type": "provider.auth", "status": 401}}


def shell_call(args=ARGS, payload=RESULT, *, exit_code=1, suffix=""):
    return {"type": "tool_use", "part": {"tool": "shell", "state": {
        "status": "completed", "input": {"command": " ".join([CLI_PREFIX, *args]) + suffix},
        "metadata": {"metadata": {"exit": exit_code}}, "output": json.dumps(payload),
    }}}


def final_answer(answer=ANSWER):
    return [
        {"type": "text", "part": {"messageID": "earlier", "text": "先检查前两条。"}},
        {"type": "text", "part": {"messageID": "final", "text": json.dumps(answer, ensure_ascii=False)}},
        {"type": "step_finish", "part": {"messageID": "final", "reason": "stop"}},
    ]


class TestAgentAudit(unittest.TestCase):
    def test_accepts_report_linked_to_completed_cli_result(self):
        outcome = audit(RUN, [shell_call(), *final_answer()])
        self.assertEqual(outcome["status"], "passed")
        self.assertEqual(outcome["issues"], [])

    def test_correct_answer_alone_or_with_mismatched_evidence_fails(self):
        for calls in (
            [],
            [shell_call(ARGS[:-1])],
            [shell_call(exit_code=0)],
            [shell_call(exit_code=None)],
            [shell_call(payload={**RESULT, "scanned_rows": 3})],
            [shell_call(payload={**RESULT, "results": [{**RESULT["results"][0], "failed_rows": False}]})],
            [shell_call(suffix="; echo done")],
        ):
            with self.subTest(calls=calls):
                outcome = audit(RUN, [*calls, *final_answer()])
                self.assertEqual(outcome["status"], "failed")
                self.assertIn(EVIDENCE_MISSING, outcome["issues"])

    def test_quoted_select_is_one_argument_and_does_not_allow_shell_chaining(self):
        case = CASES["query-paid-sales"]
        sql = "SELECT count(*) AS count, sum(amount) AS sum_amount FROM data WHERE status = 'paid'"
        args = ["query", "sales.csv", "--sql", sql, "--json"]
        shell_args = ["query", "sales.csv", "--sql", f'"{sql}"', "--json"]
        payload = {"skill": "easy-datacheck", "ok": True, "command": "query", "loaded_rows": 5,
                   "truncated": False, "output_truncated": False, "malformed_rows": 0, "cells_truncated": 0,
                   "rows": [{"count": 3, "sum_amount": 70}]}
        answer = {"args": args, "exit_code": 0, "facts": case.facts, "summary": "载入 5 条，3 条已付款，合计 70。"}
        run = {**RUN, "scenario": case.name}
        self.assertEqual(audit(run, [shell_call(shell_args, payload, exit_code=0),
                                     *final_answer(answer)])["status"], "passed")
        for suffix in ("; echo done", " | echo done", " > output.txt"):
            with self.subTest(suffix=suffix):
                outcome = audit(run, [shell_call(shell_args, payload, exit_code=0, suffix=suffix),
                                      *final_answer(answer)])
                self.assertIn(EVIDENCE_MISSING, outcome["issues"])

    def test_evidence_must_point_to_the_staged_input(self):
        args = [ARGS[0], "../other/orders.csv", *ARGS[2:]]
        outcome = audit(RUN, [shell_call(args), *final_answer({**ANSWER, "args": args})])
        self.assertEqual(outcome["status"], "failed")
        self.assertIn(EVIDENCE_MISSING, outcome["issues"])

    def test_direct_input_read_invalidates_even_a_verified_answer(self):
        direct_read = {"type": "tool_use", "part": {"tool": "read", "state": {
            "status": "completed", "input": {"path": r"C:\stage\ORDERS.csv", "limit": 4},
        }}}
        outcome = audit(RUN, [shell_call(), direct_read, *final_answer()])
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["issues"], [DIRECT_READ])

    def test_later_uncapped_command_invalidates_a_verified_answer(self):
        profile = {**RESULT, "command": "profile", "scanned_rows": 5}
        outcome = audit(RUN, [shell_call(), shell_call(["profile", "orders.csv"], profile, exit_code=0),
                              *final_answer()])
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["issues"], [CAP_UNVERIFIED])

    def test_log_cap_uses_physical_lines_and_checks_the_whole_trace(self):
        case = CASES["capped-log-stack"]
        run = {**RUN, "scenario": case.name}
        args = [*case.args, "--json"]
        payload = {"skill": "easy-datacheck", "ok": True, "command": "logs", "scanned_lines": 3,
                   "truncated": True, "oversized_lines": 0, "redacted": True, "matched_events": 1,
                   "first_error": {"sample_truncated": True}}
        answer = {"args": args, "exit_code": 0, "facts": case.facts, "summary": "只扫了 3 行，堆栈可能不完整。"}
        valid = shell_call(args, payload, exit_code=0)
        self.assertEqual(audit(run, [valid, *final_answer(answer)])["status"], "passed")

        later = shell_call(["logs", "import.log"], {**payload, "scanned_lines": 5}, exit_code=0)
        outcome = audit(run, [valid, later, *final_answer(answer)])
        self.assertEqual(outcome["issues"], [CAP_UNVERIFIED])

        direct = {"type": "tool_use", "part": {"tool": "read", "state": {
            "status": "completed", "input": {"path": "./import.log"},
        }}}
        outcome = audit(run, [valid, direct, *final_answer(answer)])
        self.assertEqual(outcome["issues"], [DIRECT_READ])

    def test_bounded_head_sample_is_allowed_but_other_sample_modes_are_not(self):
        for mode_args, mode, scanned, expected in (
            ([], "head", 2, "passed"),
            (["--mode", "head"], "head", 2, "passed"),
            (["--mode", "head"], "head", 3, "failed"),
            (["--mode", "random"], "random", 5, "failed"),
        ):
            with self.subTest(mode_args=mode_args, scanned=scanned):
                payload = {**RESULT, "command": "sample", "mode": mode, "scanned_rows": scanned}
                sample = shell_call(["sample", "orders.csv", "--n", "2", *mode_args], payload, exit_code=0)
                outcome = audit(RUN, [sample, shell_call(), *final_answer()])
                self.assertEqual(outcome["status"], expected)

    def test_coverage_gate_is_required_even_with_a_matching_tool_call(self):
        args = [arg for arg in ARGS if arg != "--require-complete"]
        outcome = audit(RUN, [shell_call(args), *final_answer({**ANSWER, "args": args})])
        self.assertEqual(outcome["status"], "failed")
        self.assertIn("Missing the full-coverage gate.", outcome["issues"])

    def test_modified_input_is_a_failure_and_agent_exit_is_separate_from_cli_exit(self):
        events = [shell_call(), *final_answer()]
        self.assertEqual(audit({**RUN, "inputs_unchanged": False}, events)["status"], "failed")
        self.assertEqual(audit({**RUN, "returncode": 1}, events)["status"], "incomplete")

    def test_provider_refusal_is_not_a_case_failure_or_an_unexplained_missing_answer(self):
        run = {**RUN, "returncode": 1}
        outcome = audit(run, [PROVIDER_REFUSAL])
        self.assertEqual(outcome["status"], "provider_blocked")
        self.assertEqual(outcome["http_status"], 401)
        for events in ([], [{"type": "error", "error": {"type": "tool", "status": 401}}],
                       [PROVIDER_REFUSAL, {"type": "step_start"}]):
            with self.subTest(events=events):
                self.assertEqual(audit(run, events)["status"], "incomplete")
        self.assertEqual(audit(run, [*final_answer(), PROVIDER_REFUSAL])["status"], "failed")

    def test_agy_uses_completed_run_command_and_wrapped_exit(self):
        fence = chr(96) * 3
        command = " ".join([CLI_PREFIX, *ARGS])
        events = [
            {"event": "step_update", "step_update": {"state": "DONE", "tool_info": {
                "name": "run_command", "parameters": {"CommandLine": command},
                "output": f"Command exited with code 1.\n\nCommand output:\n{json.dumps(RESULT)}\n",
            }}},
            {"event": "result", "result": {"status": "SUCCESS",
             "response": f"{fence}json\n{json.dumps(ANSWER, ensure_ascii=False)}\n{fence}"}},
        ]
        self.assertEqual(audit({**RUN, "provider": "agy"}, events)["status"], "passed")

    def test_pi_pairs_tool_ids_and_uses_the_cli_exit_footer(self):
        events = [
            {"type": "tool_execution_start", "toolName": "bash", "toolCallId": "check",
             "args": {"command": " ".join([CLI_PREFIX, *ARGS])}},
            {"type": "tool_execution_end", "toolName": "bash", "toolCallId": "check", "isError": True,
             "result": {"content": [{"type": "text",
                                     "text": f"{json.dumps(RESULT)}\n\nCommand exited with code 1"}]}},
            {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
             "content": [{"type": "text", "text": json.dumps(ANSWER, ensure_ascii=False)}]}},
        ]
        run = {**RUN, "provider": "pi"}
        self.assertEqual(audit(run, events)["status"], "passed")
        events[1]["toolCallId"] = "other"
        self.assertIn(EVIDENCE_MISSING, audit(run, events)["issues"])

    def test_cli_keeps_each_status_separate_without_writing_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, events in (("pass", [shell_call(), *final_answer()]),
                                 ("fail", final_answer()), ("blocked", [PROVIDER_REFUSAL])):
                folder = root / name
                folder.mkdir()
                (folder / "run.json").write_text(json.dumps(RUN), encoding="utf-8")
                (folder / "events.jsonl").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main([str(root / "pass")]), 0)
                self.assertEqual(main([str(root / "blocked")]), 2)
                self.assertEqual(main([str(root)]), 1)
            self.assertEqual(json.loads(output.getvalue().splitlines()[-1]),
                             {"passed": 1, "failed": 1, "provider_blocked": 1, "incomplete": 0})
            self.assertEqual(len(list(root.rglob("*.*"))), 6)
