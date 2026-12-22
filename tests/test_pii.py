import json
import os
import subprocess
import sys

from support import CLI, CliCase

from lib.pii import _cn_id_valid, _iban_valid, _luhn_valid, _mask_value, is_pii_column


class TestPii(CliCase):
    def run_pii(self, *arguments, expected=0, stdin=None):
        env = dict(os.environ, PYTHONIOENCODING="ascii", TMPDIR=str(self.directory),
                   TEMP=str(self.directory), TMP=str(self.directory))
        run = subprocess.run([sys.executable, "-B", str(CLI), "pii", *map(str, arguments)],
                             cwd=self.directory, capture_output=True, encoding="utf-8",
                             input=stdin, env=env, timeout=20)
        self.assertEqual(run.returncode, expected, run.stderr + "\n" + run.stdout)
        payload = json.loads(run.stdout)
        self.assertEqual(payload["ok"], expected in (0, 1))
        if expected in (0, 1):
            self.assertEqual(run.stderr, "")
        return payload, run

    def finding(self, payload, pii_type, column="missing"):
        for item in payload["findings"]:
            if item["pii_type"] != pii_type:
                continue
            if column == "missing" or item.get("column") == column:
                return item
        self.fail("Missing finding for " + pii_type + "/" + str(column))

    def test_validator_helpers(self):
        self.assertTrue(_luhn_valid("4111 1111 1111 1111"))
        self.assertFalse(_luhn_valid("4111111111111112"))
        self.assertFalse(_luhn_valid("0000000000000000"))
        self.assertTrue(_iban_valid("GB82WEST12345698765432"))
        self.assertFalse(_iban_valid("GB83WEST12345698765432"))
        self.assertTrue(_cn_id_valid("11010519491231002X"))
        self.assertFalse(_cn_id_valid("110105194912310021"))

    def test_luhn_card_validation_and_masking(self):
        path = self.write("cards.csv", "card\n4111 1111 1111 1111\n4111111111111112\n0000000000000000\n")
        payload, run = self.run_pii(path)
        self.assertTrue(payload["has_pii"])
        self.assertEqual(payload["scanned_rows"], 3)
        self.assertFalse(payload["truncated"])
        self.assertEqual(payload["pii_type_counts"], {"credit_card": 1})
        item = self.finding(payload, "credit_card", "card")
        self.assertEqual(item["count"], 1)
        self.assertEqual(item["examples"], [{"row": 1, "masked": "****1111"}])
        self.assertFalse(item["examples_suppressed"])
        self.assertNotIn("4111 1111 1111 1111", run.stdout)
        self.assertNotIn("4111111111111111", run.stdout)
        self.assertNotIn("4111111111111112", run.stdout)

    def test_iban_mod97_validation_and_masking(self):
        path = self.write("iban.csv", "iban\nGB82WEST12345698765432\nGB83WEST12345698765432\n")
        payload, run = self.run_pii(path)
        self.assertEqual(payload["pii_type_counts"], {"iban": 1})
        item = self.finding(payload, "iban", "iban")
        self.assertEqual(item["examples"], [{"row": 1, "masked": "GB82" + "*" * 14 + "5432"}])
        self.assertNotIn("GB82WEST12345698765432", run.stdout)
        self.assertNotIn("GB83WEST12345698765432", run.stdout)

    def test_cn_id_mod11_2_validation_and_masking(self):
        path = self.write("id_card.csv", "id_card\n11010519491231002X\n110105194912310021\n")
        payload, run = self.run_pii(path)
        self.assertEqual(payload["pii_type_counts"], {"cn_id": 1})
        item = self.finding(payload, "cn_id", "id_card")
        self.assertEqual(item["examples"], [{"row": 1, "masked": "1101" + "*" * 10 + "002X"}])
        self.assertIn("id_card", payload["pii_columns"])
        self.assertNotIn("11010519491231002X", run.stdout)
        self.assertNotIn("110105194912310021", run.stdout)

    def test_email_phone_ssn_ipv4_detection_and_masking(self):
        rows = [
            {"a": "alice@example.com", "b": "13812345678", "c": "123-45-6789",
             "d": "192.168.10.20", "e": "+1 (555) 123-4567"},
        ]
        path = self.write("mixed.jsonl", "".join(json.dumps(row) + "\n" for row in rows))
        payload, run = self.run_pii(path)
        self.assertTrue(payload["has_pii"])
        self.assertEqual(payload["pii_type_counts"],
                         {"email": 1, "ipv4": 1, "phone": 2, "ssn": 1})
        self.assertEqual(self.finding(payload, "email", "a")["examples"],
                         [{"row": 1, "masked": "a***@example.com"}])
        self.assertEqual(self.finding(payload, "phone", "b")["examples"],
                         [{"row": 1, "masked": "138****5678"}])
        self.assertEqual(self.finding(payload, "ssn", "c")["examples"],
                         [{"row": 1, "masked": "***-**-6789"}])
        self.assertEqual(self.finding(payload, "ipv4", "d")["examples"],
                         [{"row": 1, "masked": "192.168.*.*"}])
        self.assertEqual(self.finding(payload, "phone", "e")["examples"],
                         [{"row": 1, "masked": "155****4567"}])
        for raw in ("alice@example.com", "13812345678", "123-45-6789",
                    "192.168.10.20", "+1 (555) 123-4567"):
            self.assertNotIn(raw, run.stdout)
            self.assertNotIn(raw, run.stderr)

    def test_pii_column_name_detection(self):
        path = self.write("people.csv",
                          "full_name,email,birth_date,note\nAlice Smith,alice@example.com,1990-01-01,hello\n")
        payload, run = self.run_pii(path)
        self.assertTrue(payload["has_pii"])
        self.assertEqual(payload["pii_columns"], ["birth_date", "email", "full_name"])
        self.assertEqual(self.finding(payload, "email", "email")["count"], 1)
        self.assertNotIn("alice@example.com", run.stdout)

    def test_qualified_pii_column_names_are_detected(self):
        path = self.write("export.csv",
                          "user_email,customer_phone_primary,billing_address,address_line_1,"
                          "passport_no,email_verified,customer_id,company_name\n"
                          "hidden,hidden,hidden,hidden,hidden,true,1,Acme\n")
        payload, _ = self.run_pii(path)
        self.assertTrue(payload["has_pii"])
        self.assertEqual(payload["findings"], [])
        self.assertEqual(payload["pii_columns"],
                         ["address_line_1", "billing_address", "customer_phone_primary",
                          "passport_no", "user_email"])

    def test_compact_country_code_phone_needs_plus_or_phone_column(self):
        path = self.write("phones.csv",
                          "phone,order_id\n+8613700138000,\n8613800138000,8613800138000\n")
        payload, run = self.run_pii(path)
        self.assertEqual(payload["pii_type_counts"], {"phone": 2})
        item = self.finding(payload, "phone", "phone")
        self.assertEqual(item["count"], 2)
        self.assertEqual([example["masked"] for example in item["examples"]],
                         ["861******8000", "861******8000"])
        self.assertEqual([item["column"] for item in payload["findings"]], ["phone"])
        self.assertNotIn("8613700138000", run.stdout)
        self.assertNotIn("8613800138000", run.stdout)

        rows = [{"phone": 8613700138000}, {"contact": "8613700138000"},
                {"phone": 8613700138000.0}]
        jsonl = self.write("phones.jsonl", "".join(json.dumps(row) + "\n" for row in rows))
        payload, _ = self.run_pii(jsonl)
        self.assertEqual(payload["pii_type_counts"], {"phone": 2})
        self.assertEqual(self.finding(payload, "phone", "phone")["count"], 2)

    def test_compact_e164_phone_is_detected_in_plain_logs(self):
        path = self.write("e164.log", "2026-01-01 ERROR user +8613700138000 failed\n")
        payload, run = self.run_pii(path)
        self.assertEqual(payload["pii_type_counts"], {"phone": 1})
        self.assertEqual(self.finding(payload, "phone")["examples"],
                         [{"line": 1, "masked": "861******8000"}])
        self.assertNotIn("+8613700138000", run.stdout)

    def test_column_heuristic_alone_marks_pii(self):
        path = self.write("directory.csv", "full_name,phone\nAlice,not-a-number\n")
        payload, _ = self.run_pii(path)
        self.assertTrue(payload["has_pii"])
        self.assertEqual(payload["findings"], [])
        self.assertEqual(payload["pii_columns"], ["full_name", "phone"])

    def test_readiness_detects_chinese_pii_headers_without_matching_cell_patterns(self):
        path = self.write("local-pii.csv", "客户姓名,家庭住址,用户.手机号码,聯絡電話,邮箱已验证,手机号数量,公司名称,客户编号\n"
                          "虚构甲,示例城市测试路,8613700138000,,是,1,示例公司,7\n")
        payload, run = self.run_pii(path, "--fail-on-pii", expected=1)
        self.assertTrue(payload["has_pii"])
        self.assertCountEqual(payload["pii_columns"], ["客户姓名", "家庭住址", "用户.手机号码", "聯絡電話"])
        self.assertEqual(payload["pii_type_counts"], {"phone": 1})
        self.assertEqual(self.finding(payload, "phone", "用户.手机号码")["examples"],
                         [{"row": 1, "masked": "861******8000"}])
        for raw in ("虚构甲", "示例城市测试路", "8613700138000"):
            self.assertNotIn(raw, run.stdout)

        path = self.write("local-columns-only.csv", "收货人姓名,家庭住址,邮箱已验证\n虚构乙,测试路,是\n")
        payload, _ = self.run_pii(path, "--fail-on-pii", expected=1)
        self.assertTrue(payload["has_pii"])
        self.assertCountEqual(payload["pii_columns"], ["收货人姓名", "家庭住址"])
        self.assertEqual(payload["findings"], [])
        path = self.write("passport.csv", "护照号码\n8613700138000\n")
        payload, _ = self.run_pii(path, "--fail-on-pii", expected=1)
        self.assertEqual(payload["pii_columns"], ["护照号码"])
        self.assertEqual(payload["pii_type_counts"], {})

    def test_readiness_pii_gate_rejects_incomplete_no_match_results(self):
        path = self.write("limited-pii.csv", "id,note\n1,clean\n2,alice@example.org\n")
        payload, _ = self.run_pii(path, "--fail-on-pii", "--max-scan-rows", "1")
        self.assertFalse(payload["has_pii"])
        payload, _ = self.run_pii(path, "--fail-on-pii", "--max-scan-rows", "1", "--require-complete", expected=1)
        self.assertFalse(payload["has_pii"])
        self.assertFalse(payload["coverage_complete"])
        self.assertEqual(payload["coverage_issues"], ["scan_truncated"])

        path = self.write("partial.jsonl", '{"id":1}\nnot-json\n{"id":2}\n')
        payload, _ = self.run_pii(path, "--require-complete", expected=1)
        self.assertEqual(payload["coverage_issues"], ["malformed_rows"])
        path = self.write("clean.csv", "id,note\n1,clean\n")
        payload, _ = self.run_pii(path, "--require-complete")
        self.assertTrue(payload["coverage_complete"])
        self.assertEqual(payload["coverage_issues"], [])

    def test_readiness_pii_gate_reports_oversized_lines_and_truncated_cells(self):
        from lib.common import MAX_FIELD, MAX_RECORD

        path = self.write("oversized.log", "x" * MAX_RECORD + "\nclean\n")
        payload, _ = self.run_pii(path, "--require-complete", expected=1)
        self.assertEqual(payload["oversized_lines"], 1)
        self.assertEqual(payload["coverage_issues"], ["oversized_lines"])
        self.assertTrue(payload["warnings"])

        path = self.write("long-cells.jsonl", json.dumps({"note": "x" * (MAX_FIELD + 1)}) + "\n")
        payload, _ = self.run_pii(path, "--require-complete", expected=1)
        self.assertEqual(payload["cells_truncated"], 1)
        self.assertEqual(payload["coverage_issues"], ["cells_truncated"])

    def test_xlsx_extra_cells_cannot_pass_the_complete_coverage_gate(self):
        from test_formats import xlsx_bytes

        header = '<row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c></row>'
        row = ('<row r="2"><c r="A2"><v>1</v></c>'
               '<c r="B2" t="inlineStr"><is><t>alice@example.org</t></is></c></row>')
        path = self.write("extra-cells.xlsx", xlsx_bytes((("Sheet1", header + row),)))
        payload, _ = self.run_pii(path, "--fail-on-pii", "--require-complete", expected=1)
        self.assertFalse(payload["has_pii"])
        self.assertFalse(payload["coverage_complete"])
        self.assertEqual(payload["coverage_issues"], ["cells_truncated"])
        self.assertEqual(payload["cells_truncated"], 1)
        self.assertIn("beyond the header width", payload["warnings"][0])

        blank = ('<row r="2"><c r="A2"><v>1</v></c>'
                 '<c r="B2" t="inlineStr"><is><t> </t></is></c><c r="C2"/></row>')
        path = self.write("formatted-cells.xlsx", xlsx_bytes((("Sheet1", header + blank),)))
        payload, _ = self.run_pii(path, "--fail-on-pii", "--require-complete")
        self.assertTrue(payload["coverage_complete"])
        self.assertEqual(payload["cells_truncated"], 0)

    def test_plain_log_and_stdin_scanning(self):
        path = self.write("app.log",
                          "2026-01-01T00:00:00Z INFO user alice@example.com phone 13812345678\n"
                          "2026-01-01T00:00:01Z INFO ip 10.0.0.7\n")
        payload, run = self.run_pii(path)
        self.assertEqual(payload["format"], "log")
        self.assertEqual(payload["scanned_rows"], 2)
        self.assertEqual(payload["pii_columns"], [])
        self.assertEqual(self.finding(payload, "email")["examples"],
                         [{"line": 1, "masked": "a***@example.com"}])
        self.assertEqual(self.finding(payload, "phone")["examples"],
                         [{"line": 1, "masked": "138****5678"}])
        self.assertEqual(self.finding(payload, "ipv4")["examples"],
                         [{"line": 2, "masked": "10.0.*.*"}])
        self.assertNotIn("alice@example.com", run.stdout)

        payload, run = self.run_pii("-", "--format", "log", stdin="ERROR email bob@example.org\n")
        self.assertEqual(payload["path"], "-")
        self.assertEqual(payload["scanned_rows"], 1)
        self.assertEqual(self.finding(payload, "email")["examples"],
                         [{"line": 1, "masked": "b***@example.org"}])
        self.assertNotIn("bob@example.org", run.stdout)

    def test_fail_on_pii_exit_codes(self):
        dirty = self.write("dirty.csv", "email\nalice@example.com\n")
        payload, run = self.run_pii(dirty, "--fail-on-pii", expected=1)
        self.assertTrue(payload["has_pii"])
        self.assertIn('"ok":true', run.stdout)
        self.assertEqual(run.stderr, "")
        self.assertNotIn("alice@example.com", run.stdout)
        clean = self.write("clean.csv", "id,note\n1,hello\n")
        payload, _ = self.run_pii(clean, "--fail-on-pii")
        self.assertFalse(payload["has_pii"])
        payload, _ = self.run_pii(dirty)
        self.assertTrue(payload["has_pii"])

    def test_strict_privacy_and_zero_examples_suppress_values(self):
        path = self.write("emails.csv", "email\nalice@example.com\nbob@example.org\n")
        for flags, strict in ((("--strict-privacy",), True), (("--max-examples", "0"), False)):
            with self.subTest(flags=flags):
                payload, run = self.run_pii(path, "--fail-on-pii", *flags, expected=1)
                self.assertEqual(payload["strict_privacy"], strict)
                item = self.finding(payload, "email", "email")
                self.assertEqual(item["examples"], [])
                self.assertTrue(item["examples_suppressed"])
                self.assertEqual(item["count"], 2)
                self.assertNotIn("alice@example.com", run.stdout)
                self.assertNotIn("bob@example.org", run.stdout)
        payload, _ = self.run_pii(path, "--max-examples", "1")
        item = self.finding(payload, "email", "email")
        self.assertEqual(len(item["examples"]), 1)
        self.assertFalse(item["examples_suppressed"])

    def test_scan_cap_and_truncation_lookahead(self):
        path = self.write("many.csv", "email\nalice@example.com\nbob@example.org\n")
        payload, _ = self.run_pii(path, "--max-scan-rows", "1")
        self.assertEqual(payload["scanned_rows"], 1)
        self.assertTrue(payload["truncated"])
        self.assertEqual(self.finding(payload, "email", "email")["count"], 1)
        payload, _ = self.run_pii(path, "--max-scan-rows", "2")
        self.assertEqual(payload["scanned_rows"], 2)
        self.assertFalse(payload["truncated"])
        self.assertEqual(self.finding(payload, "email", "email")["count"], 2)

    def test_validator_and_column_helpers_reject_out_of_range_inputs(self):
        # Luhn-valid numbers just outside the 13-19 digit range are rejected; in-range ones accepted.
        self.assertFalse(_luhn_valid("411111111117"))
        self.assertTrue(_luhn_valid("4111111111127"))
        self.assertFalse(_luhn_valid("41111111111241111118"))
        self.assertTrue(_luhn_valid("4111111111124111115"))
        # Checksum-valid IBANs just outside the 15-34 character range are rejected; in-range ones accepted.
        self.assertFalse(_iban_valid("GB57WEST123456"))
        self.assertTrue(_iban_valid("GB25WEST1234567"))
        self.assertFalse(_iban_valid("GB68WEST1234567890WEST1234567890WES"))
        self.assertTrue(_iban_valid("GB28WEST1234567890WEST1234567890WE"))
        self.assertFalse(_iban_valid("not-an-iban"))
        self.assertTrue(is_pii_column("customer_phone_primary"))
        self.assertTrue(is_pii_column("user_email"))
        self.assertFalse(is_pii_column("order_id"))

    def test_mask_value_fallbacks_for_short_or_unknown_values(self):
        self.assertEqual(_mask_value("iban", "GB82"), "****")
        self.assertEqual(_mask_value("cn_id", "12345678"), "****")
        self.assertEqual(_mask_value("phone", "123"), "****")
        self.assertEqual(_mask_value("phone", "1234567"), "****4567")
        self.assertEqual(_mask_value("ipv4", "10.0.0"), "x.x.*.*")
        self.assertEqual(_mask_value("unknown", "secret"), "***")

    def test_phone_inside_an_email_is_not_detected_separately(self):
        path = self.write("overlap.log", "2026-01-01 ERROR user13812345678@example.com failed\n")
        payload, run = self.run_pii(path)
        self.assertEqual(payload["pii_type_counts"], {"email": 1})
        self.assertEqual(self.finding(payload, "email")["examples"],
                         [{"line": 1, "masked": "u***@example.com"}])
        self.assertNotIn("13812345678", run.stdout)

    def test_phone_column_requires_plausible_digit_lengths(self):
        path = self.write("short-phones.csv", "phone\n+1234567\n12345\n1234567890123456\n")
        payload, run = self.run_pii(path)
        self.assertEqual(payload["pii_columns"], ["phone"])
        self.assertEqual(payload["pii_type_counts"], {"phone": 1})
        item = self.finding(payload, "phone", "phone")
        self.assertEqual(item["count"], 1)
        self.assertEqual(item["examples"], [{"row": 1, "masked": "****4567"}])
        self.assertNotIn("+1234567", run.stdout)
        self.assertNotIn("1234567890123456", run.stdout)

    def test_null_cells_are_skipped_and_header_only_files_keep_pii_columns(self):
        path = self.write("nulls.jsonl", json.dumps({"email": None, "note": "alice@example.com"}) + "\n")
        payload, _ = self.run_pii(path)
        self.assertEqual(payload["pii_columns"], ["email"])
        self.assertEqual(payload["pii_type_counts"], {"email": 1})
        self.assertEqual([item["column"] for item in payload["findings"]], ["note"])
        self.assertEqual(self.finding(payload, "email", "note")["examples"],
                         [{"row": 1, "masked": "a***@example.com"}])

        header_only = self.write("header-only.csv", "full_name,phone,email\n")
        payload, _ = self.run_pii(header_only)
        self.assertTrue(payload["has_pii"])
        self.assertEqual(payload["pii_columns"], ["email", "full_name", "phone"])
        self.assertEqual(payload["scanned_rows"], 0)
        self.assertEqual(payload["findings"], [])

    def test_log_scan_cap_truncates_after_the_row_limit(self):
        path = self.write("two-emails.log", "alice@example.com\nbob@example.org\n")
        payload, _ = self.run_pii(path, "--max-scan-rows", "1")
        self.assertEqual(payload["scanned_rows"], 1)
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["pii_type_counts"], {"email": 1})
        self.assertEqual(self.finding(payload, "email")["examples"],
                         [{"line": 1, "masked": "a***@example.com"}])
        payload, _ = self.run_pii(path, "--max-scan-rows", "2")
        self.assertEqual(payload["scanned_rows"], 2)
        self.assertFalse(payload["truncated"])
