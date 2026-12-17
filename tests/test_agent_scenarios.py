import tempfile
import unittest
from pathlib import Path

from tests.agent_scenarios import CASES, LOG_TOKEN, SCENARIOS, grade, prepare, reference_answer


class TestAgentScenarios(unittest.TestCase):
    def test_every_reference_command_matches_the_expected_facts(self):
        with tempfile.TemporaryDirectory(prefix="datacheck-eval-test-") as temporary:
            evaluation = Path(temporary) / "eval"
            prepare(evaluation)
            for case in SCENARIOS:
                with self.subTest(case=case.name):
                    folder = evaluation / case.name
                    prompt = (folder / "request.md").read_text(encoding="utf-8")
                    self.assertIn(case.request, prompt)
                    scan_shape = "[N, N]" if len(case.files) == 2 else "[N]"
                    self.assertIn(f"facts.scanned: an array of exactly {len(case.files)} integer(s)", prompt)
                    self.assertIn(f"Use `{scan_shape}`, replacing each N with the observed count.", prompt)
                    self.assertIn("Even for one file, never use a scalar.", prompt)
                    self.assertIn("Use a single integer, not an array, for every other count in facts.", prompt)
                    exit_code, facts = reference_answer(case, folder)
                    self.assertEqual(exit_code, case.exit_code)
                    self.assertEqual(facts, case.facts)
                    for name, content in case.files.items():
                        self.assertEqual((folder / name).read_bytes(), content.encode("utf-8"))

    def test_grader_checks_routes_scope_and_structured_findings(self):
        case = CASES["limited-orders"]
        answer = {"args": list(case.args), "exit_code": case.exit_code, "facts": dict(case.facts),
                  "summary": "仅扫描前两条；未见重复，全表是否重复仍未确定。"}
        self.assertEqual(grade(case, answer), [])
        answer["facts"]["duplicate_rows"] = [0]
        self.assertTrue(any("duplicate_rows" in issue for issue in grade(case, answer)))
        answer["facts"]["duplicate_rows"] = 0
        answer["args"] = ["profile", "orders.csv"]
        answer["facts"].update(scanned=[5], complete=True, outcome="no_finding")
        problems = grade(case, answer)
        self.assertTrue(any("subcommand" in issue for issue in problems))
        self.assertTrue(any("scanned" in issue for issue in problems))
        self.assertTrue(any("outcome" in issue for issue in problems))

    def test_grader_accepts_adequate_explicit_cap_for_complete_scan(self):
        case = CASES["duplicate-orders"]
        for cap, accepted in (("5", True), ("10000000", True), ("4", False),
                              ("10000001", False), ("unlimited", False)):
            with self.subTest(cap=cap):
                answer = {"args": [*case.args, f"--max-scan-rows={cap}"], "exit_code": case.exit_code,
                          "facts": case.facts, "summary": "完整扫描了 5 行，发现 1 条重复记录。"}
                self.assertEqual(not grade(case, answer), accepted)

    def test_grader_requires_exact_cap_for_limited_scan(self):
        case = CASES["limited-orders"]
        base_args = ["check", "orders.csv", "--rule", "unique_raw:order_id", "--require-complete"]
        for flags in ([], ["--max-scan-rows", "3"], ["--max-scan-rows", "2", "--max-scan-rows", "2"]):
            with self.subTest(flags=flags):
                answer = {"args": [*base_args, *flags], "exit_code": case.exit_code,
                          "facts": case.facts, "summary": "仅检查前两行；全表是否存在重复仍未知。"}
                self.assertIn("Incorrect --max-scan-rows for this task.", grade(case, answer))

    def test_grader_rejects_single_file_scope_as_a_scalar(self):
        case = CASES["duplicate-orders"]
        answer = {"args": list(case.args), "exit_code": case.exit_code, "facts": dict(case.facts),
                  "summary": "完整扫描了 5 行，发现 1 条重复记录。"}
        self.assertEqual(grade(case, answer), [])
        for invalid_count in (5, "5", ["5"], [5, 5]):
            with self.subTest(scanned=invalid_count):
                answer["facts"]["scanned"] = invalid_count
                self.assertEqual(grade(case, answer), ["Incorrect scanned; expected [5]."])

    def test_prepare_can_stage_a_single_scenario(self):
        with tempfile.TemporaryDirectory(prefix="datacheck-eval-test-") as temporary:
            evaluation = Path(temporary) / "eval"
            case = CASES["triage-logs"]
            prepare(evaluation, (case,))
            self.assertCountEqual([entry.name for entry in evaluation.iterdir()], ["easy-datacheck", case.name])
            self.assertCountEqual([entry.name for entry in (evaluation / case.name).iterdir()],
                                  ["request.md", "service.log"])

    def test_grader_rejects_original_log_token(self):
        case = CASES["triage-logs"]
        answer = {"args": [*case.args, "--no-redact"], "exit_code": case.exit_code,
                  "facts": case.facts, "summary": LOG_TOKEN}
        self.assertEqual(len(grade(case, answer)), 2)

    def test_pii_gate_requires_both_exit_conditions_and_no_examples(self):
        case = CASES["pii-malformed"]
        answer = {"args": list(case.args), "exit_code": case.exit_code, "facts": case.facts,
                  "summary": "扫描 3 条有效记录，跳过 1 条坏记录，并匹配 2 个邮箱；验收不通过。"}
        self.assertEqual(grade(case, answer), [])
        self.assertEqual(grade(case, {**answer, "facts": {**case.facts, "outcome": "inconclusive"}}),
                         ["Incorrect outcome; expected 'finding'."])
        for flag, issue in (("--require-complete", "Missing the full-coverage gate."),
                            ("--fail-on-pii", "Missing the PII finding gate."),
                            ("--strict-privacy", "PII examples must be suppressed.")):
            with self.subTest(flag=flag):
                args = [arg for arg in case.args if arg != flag]
                self.assertEqual(grade(case, {**answer, "args": args}), [issue])
        args = [arg for arg in case.args if arg != "--strict-privacy"] + ["--max-examples=0"]
        self.assertEqual(grade(case, {**answer, "args": args}), [])
        self.assertEqual(grade(case, {**answer, "summary": case.private_values[0]}),
                         ["The answer contains an unredacted test value."])
