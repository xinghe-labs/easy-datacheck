from support import CliCase
import json
from lib.common import redact
from lib.logs import canonical


class TestLogs(CliCase):
    def test_fractional_timestamps_sort_and_filter_chronologically(self):
        path = self.write("fractional.log", "2026-01-01T00:00:00Z ERROR request 1\n2026-01-01T00:00:00.1Z ERROR request 2\n")
        result, _ = self.invoke("logs", path)
        self.assertEqual(result["time_range"], {"first": "2026-01-01T00:00:00Z", "last": "2026-01-01T00:00:00.100000Z"})
        self.assertEqual(result["groups"][0]["count"], 2)
        result, _ = self.invoke("logs", path, "--since", "2026-01-01T00:00:00Z", "--until", "2026-01-01T00:00:00.1Z")
        self.assertEqual(result["matched_events"], 2)

    def test_chained_python_exceptions_stay_together(self):
        text = ('Traceback (most recent call last):\n  File "a.py", line 1, in main\nValueError: first\n\n'
                'During handling of the above exception, another exception occurred:\n\n'
                'Traceback (most recent call last):\n  File "b.py", line 2, in main\nRuntimeError: second\n')
        result, _ = self.invoke("logs", self.write("chain.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["groups"][0]["sample"].count("Traceback"), 2)

    def test_python_multiline_stacks_cluster_ids_lines_and_timestamps(self):
        text = "2026-01-01T00:00:00Z INFO service ready\n"
        for second, identifier, line in ((1, 123, 10), (2, 456, 90)):
            text += (f"2026-01-01T00:00:0{second}Z ERROR request {identifier} failed\n"
                     "Traceback (most recent call last):\n"
                     f'  File "app.py", line {line}, in handle\n'
                     '    raise ValueError("bad")\n'
                     f"ValueError: user {identifier} not found\n")
        result, _ = self.invoke("logs", self.write("python.log", text), "--cell-chars", "4096")
        self.assertEqual(result["severity_counts"], {"INFO": 1, "ERROR": 2})
        self.assertEqual(result["event_count"], 3)
        self.assertEqual(len(result["groups"]), 1)
        group = result["groups"][0]
        self.assertEqual(group["count"], 2)
        self.assertEqual(group["first_seen"], "2026-01-01T00:00:01Z")
        self.assertEqual(group["last_seen"], "2026-01-01T00:00:02Z")
        self.assertIn('File "app.py"', group["sample"])
        self.assertIn("ValueError", group["sample"])

    def test_node_stacks_cluster(self):
        text = ""
        for identifier, line in ((123, 4), (456, 20)):
            text += f"Error: request {identifier} failed at 10.0.0.{line}\n    at handle (/app/index.js:{line}:12)\n    at main (/app/main.js:2:1)\n"
        result, _ = self.invoke("logs", self.write("node.log", text), "--cell-chars", "4096")
        self.assertEqual(result["matched_events"], 2)
        self.assertEqual(len(result["groups"]), 1)
        self.assertEqual(result["groups"][0]["count"], 2)
        self.assertIn("at handle", result["groups"][0]["sample"])

    def test_node_exception_lines_stay_with_their_timestamped_header(self):
        text = ("2026-01-01T00:00:00Z ERROR unhandled rejection\n"
                "Error: connect ECONNREFUSED 127.0.0.1:5432\n"
                "    at TCPConnectWrap.afterConnect (node:net:1:1)\n"
                "    at main (/app/x.js:2:1)\n"
                "2026-01-01T00:00:01Z ERROR second failure\n")
        result, _ = self.invoke("logs", self.write("node-timed.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["severity_counts"], {"ERROR": 2})
        first = [group for group in result["groups"] if "unhandled rejection" in group["signature"]][0]
        self.assertEqual(first["count"], 1)
        self.assertIn("ECONNREFUSED", first["sample"])
        self.assertIn("at main", first["sample"])

    def test_oversized_lines_are_counted_not_turned_into_events(self):
        from lib.common import MAX_RECORD
        path = self.write("oversized.log", "2026-01-01T00:00:00Z ERROR first failure\n"
                          + "x" * (MAX_RECORD + 10) + "\n"
                          "2026-01-01T00:00:01Z ERROR second failure\n")
        result, _ = self.invoke("logs", path, "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["severity_counts"], {"ERROR": 2})
        self.assertEqual(result["oversized_lines"], 1)
        self.assertEqual(result["scanned_lines"], 3)
        self.assertIn("Oversized log lines were omitted.", result["warnings"])
        first = [group for group in result["groups"] if "first failure" in group["signature"]][0]
        self.assertTrue(first["sample_truncated"])
        self.assertNotIn("omitted", first["sample"])
        unknown, _ = self.invoke("logs", path, "--level", "UNKNOWN")
        self.assertEqual(unknown["matched_events"], 0)
        only_oversized = self.write("only-oversized.log", "y" * (MAX_RECORD + 10) + "\n")
        empty, _ = self.invoke("profile", only_oversized)
        self.assertEqual(empty["event_count"], 0)
        self.assertEqual(empty["severity_counts"], {})
        self.assertEqual(empty["oversized_lines"], 1)

    def test_oversized_header_does_not_pollute_the_previous_event(self):
        from lib.common import MAX_RECORD
        text = ("2026-01-01T00:00:00Z ERROR first failure\n"
                "2026-01-01T00:00:01Z ERROR " + "y" * (MAX_RECORD + 10) + "\n"
                "    at dropped (/app/dropped.js:1:1)\n"
                "2026-01-01T00:00:02Z ERROR third failure\n")
        result, _ = self.invoke("logs", self.write("oversized-header.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["severity_counts"], {"ERROR": 2})
        self.assertEqual(result["oversized_lines"], 1)
        first = [group for group in result["groups"] if "first failure" in group["signature"]][0]
        self.assertFalse(first["sample_truncated"])
        self.assertNotIn("at dropped", first["sample"])
        self.assertFalse(any("at dropped" in group["sample"] for group in result["groups"]))

    def test_warn_stack_followed_by_error_line_starts_an_error_event(self):
        text = ("2026-01-01T00:00:00Z WARN slow request\n"
                "    at handler (/app/x.js:1:1)\n"
                "Error: database connection lost\n"
                "    at db (/app/db.js:2:2)\n")
        result, _ = self.invoke("logs", self.write("warn-stack.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["severity_counts"], {"WARN": 1, "ERROR": 1})
        self.assertEqual(result["matched_events"], 1)
        self.assertEqual(result["groups"][0]["signature"], "Error: database connection lost")
        self.assertIn("at db", result["groups"][0]["sample"])

    def test_go_fatal_error_after_timestamped_error_is_its_own_fatal_event(self):
        text = ("2026-01-01T00:00:00Z ERROR worker broke\n"
                "fatal error: concurrent map writes\n\n"
                "goroutine 1 [running]:\nmain.main()\n\t/app/main.go:10 +0x1d\n")
        result, _ = self.invoke("logs", self.write("go-fatal.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["severity_counts"], {"ERROR": 1, "FATAL": 1})
        fatal = [group for group in result["groups"] if group["severity"] == "FATAL"][0]
        self.assertEqual(fatal["signature"], "fatal error: concurrent map writes")
        self.assertIn("main.main()", fatal["sample"])

    def test_slash_date_with_t_separator_parses(self):
        from lib.common import timestamp
        self.assertEqual(timestamp("2026/12/09T12:00:00"), "2026-12-09T12:00:00Z")
        self.assertEqual(timestamp("2026/12/09T12:00:00+08:00"), "2026-12-09T04:00:00Z")
        path = self.write("slash-t.log", "2026/12/09T12:00:00 ERROR slash t failure\n")
        result, _ = self.invoke("logs", path)
        self.assertEqual(result["time_range"]["first"], "2026-12-09T12:00:00Z")

    def test_java_stacks_and_caused_by_cluster(self):
        text = ""
        for second, line in ((1, 12), (2, 99)):
            text += (f"2026-01-01 00:00:0{second} ERROR request failed\n"
                     "java.lang.RuntimeException: request 12 failed\n"
                     f"\tat app.Main.main(Main.java:{line})\n"
                     "Caused by: java.io.IOException: refused at 127.0.0.1\n"
                     "\tat app.Client.open(Client.java:8)\n")
        result, _ = self.invoke("logs", self.write("java.log", text), "--cell-chars", "4096")
        self.assertEqual(len(result["groups"]), 1)
        self.assertEqual(result["groups"][0]["count"], 2)
        self.assertIn("Caused by:", result["groups"][0]["sample"])

    def test_go_stacks_and_fatal_severity(self):
        text = ("panic: failed request 123\n\n"
                "goroutine 1 [running]:\nmain.main()\n\t/app/main.go:12 +0x45\n"
                "2026-01-01T00:00:03Z FATAL worker stopped\n")
        result, _ = self.invoke("logs", self.write("go.log", text), "--cell-chars", "4096")
        self.assertEqual(result["severity_counts"], {"ERROR": 1, "FATAL": 1})
        self.assertEqual(result["matched_events"], 2)
        self.assertTrue(any("main.go" in group["sample"] for group in result["groups"]))

    def test_signature_normalizes_dynamic_tokens(self):
        first = "2026-01-01T01:02:03Z id=123 peer=10.0.0.1 addr=0xabcdef uuid=12345678-1234-1234-1234-123456789abc file.js:10:12"
        second = "2026-12-31T21:22:23Z id=999 peer=192.168.1.100 addr=0x123456 uuid=abcdefab-abcd-abcd-abcd-abcdefabcdef file.js:99:98"
        self.assertEqual(canonical(first), canonical(second))
        self.assertEqual(canonical("peer [::1]"), canonical("peer [2001:db8::abcd]"))

    def test_same_message_with_and_without_traceback_shares_a_group(self):
        text = ("2026-01-01T00:00:01Z ERROR payment failed\n"
                "2026-01-01T00:00:02Z ERROR payment failed\n"
                "Traceback (most recent call last):\n"
                '  File "pay.py", line 12, in charge\n'
                "ValueError: bad amount\n")
        result, _ = self.invoke("logs", self.write("mixed-stack.log", text), "--cell-chars", "4096")
        groups = [group for group in result["groups"] if "payment failed" in group["signature"]]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["count"], 2)
        self.assertIn("ValueError", groups[0]["sample"])

    def test_headerless_tracebacks_key_on_their_exception(self):
        text = ('Traceback (most recent call last):\n  File "a.py", line 1, in go\nValueError: bad\n'
                'Traceback (most recent call last):\n  File "b.py", line 2, in go\nRuntimeError: worse\n')
        result, _ = self.invoke("logs", self.write("two-stacks.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 2)
        signatures = sorted(group["signature"] for group in result["groups"])
        self.assertEqual(signatures, ["RuntimeError: worse", "ValueError: bad"])

    def test_long_headerless_traceback_keys_on_the_exception_in_its_tail(self):
        text = ('Traceback (most recent call last):\n'
                '  File "a.py", line 1, in one\n'
                '  File "b.py", line 2, in two\n'
                '  File "c.py", line 3, in three\n'
                '  File "d.py", line 4, in four\n'
                '  File "e.py", line 5, in five\n'
                'KeyError: missing\n')
        result, _ = self.invoke("logs", self.write("long-stack.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["groups"][0]["signature"], "KeyError: missing")

    def test_secret_redaction_default_explicit_and_opt_out(self):
        secrets = ("super-secret", "raw-token", "my-api-key", "url-password", "querysecret", "jsonsecret")
        text = ('2026-01-01T00:00:00Z ERROR auth Bearer raw-token password=super-secret api_key=my-api-key '
                'url=https://user:url-password@example.test/x?token=querysecret '
                '{"password":"jsonsecret"}\n')
        path = self.write("secrets.log", text)
        for flags in ((), ("--redact",)):
            result, run = self.invoke("logs", path, *flags, "--cell-chars", "4096")
            for secret in secrets:
                self.assertNotIn(secret, run.stdout)
                self.assertNotIn(secret, run.stderr)
            self.assertIn("[REDACTED]", run.stdout)
            self.assertTrue(result["redacted"])
        result, run = self.invoke("logs", path, "--no-redact", "--cell-chars", "4096")
        for secret in secrets:
            self.assertIn(secret, run.stdout)
        self.assertFalse(result["redacted"])

    def test_level_regex_and_inclusive_time_filters(self):
        path = self.write("filters.txt", "2026-01-01T00:00:01Z WARN slow\n2026-01-01T00:00:02Z ERROR network timeout\n2026-01-01T00:00:03Z ERROR disk full\n")
        result, _ = self.invoke("logs", path, "--level", "WARNING,ERROR", "--grep", "timeout", "--since", "2026-01-01T00:00:02Z", "--until", "2026-01-01T00:00:02Z")
        self.assertEqual(result["matched_events"], 1)
        self.assertIn("network timeout", result["groups"][0]["sample"])
        self.assertEqual(result["severity_counts"], {"WARN": 1, "ERROR": 2})

    def test_profile_logs_time_counts_gzip_and_scan_cap(self):
        path = self.write("profile.log", "2026-01-01T00:00:02+02:00 INFO first\n2026-01-01T00:00:01Z ERROR last\n  detail\n")
        result, _ = self.invoke("profile", self.gz(path))
        self.assertEqual(result["line_count"], 3)
        self.assertEqual(result["time_range"], {"first": "2025-12-31T22:00:02Z", "last": "2026-01-01T00:00:01Z"})
        result, _ = self.invoke("logs", path, "--max-scan-rows", "2")
        self.assertEqual(result["scanned_lines"], 2)
        self.assertTrue(result["truncated"])
        self.assertIsNone(result["line_count"])

    def test_profile_strict_privacy_hides_log_text_but_keeps_counts(self):
        path = self.write("privacy.log",
                          "2026-12-22 10:00:00 ERROR request failed for user alice@example.com password=hunter2\n"
                          "java.lang.IllegalStateException: boom\n"
                          "\tat com.example.Service.run(Service.java:10)\n"
                          "Caused by: java.io.IOException: disk /var/secret/data\n"
                          "2026-12-22 10:00:01 WARN slow request id=42\n"
                          "2026-12-22 10:00:02 ERROR simple failure id=7\n")
        result, run = self.invoke("profile", path, "--strict-privacy")
        self.assertTrue(result["strict_privacy"])
        self.assertEqual(result["event_count"], 3)
        self.assertEqual(result["severity_counts"], {"ERROR": 2, "WARN": 1})
        self.assertEqual(result["matched_events"], 2)
        self.assertEqual(result["time_range"], {"first": "2026-12-22T10:00:00Z", "last": "2026-12-22T10:00:02Z"})
        self.assertEqual(len(result["groups"]), 2)
        group, plain = result["groups"]
        self.assertEqual(group["severity"], "ERROR")
        self.assertEqual(group["count"], 1)
        self.assertEqual(group["first_seen"], "2026-12-22T10:00:00Z")
        self.assertEqual(group["signature"], "[STRICT_PRIVACY]")
        self.assertEqual(group["sample"], "[STRICT_PRIVACY]")
        self.assertEqual(group["root_cause"], "[STRICT_PRIVACY]")
        self.assertEqual(plain["signature"], "[STRICT_PRIVACY]")
        self.assertEqual(plain["sample"], "[STRICT_PRIVACY]")
        self.assertNotIn("root_cause", plain)
        self.assertEqual(result["first_error"]["signature"], "[STRICT_PRIVACY]")
        self.assertEqual(result["first_error"]["sample"], "[STRICT_PRIVACY]")
        for text in ("alice@example.com", "hunter2", "IllegalStateException", "Service.java", "/var/secret/data",
                     "simple failure"):
            self.assertNotIn(text, run.stdout)
        control, control_run = self.invoke("profile", path)
        self.assertNotIn("strict_privacy", control)
        self.assertIn("IllegalStateException", control_run.stdout)
        self.assertIn("alice@example.com", control_run.stdout)
        self.assertIn("alice@example.com", control["first_error"]["signature"])

        quiet = self.write("quiet.log", "2026-12-22 10:00:00 INFO ready\n")
        empty, _ = self.invoke("profile", quiet, "--strict-privacy")
        self.assertTrue(empty["strict_privacy"])
        self.assertEqual(empty["groups"], [])
        self.assertIsNone(empty["first_error"])

    def test_scan_cap_marks_a_buffered_stack_sample_as_potentially_incomplete(self):
        path = self.write("capped-stack.log", "2026-01-01T00:00:00Z INFO import starting\n"
                          "2026-01-01T00:00:01Z ERROR import failed request_id=batch-1\n"
                          "Traceback (most recent call last):\n"
                          '  File "import_batch.py", line 10, in main\n'
                          "ValueError: missing input mapping\n")
        result, _ = self.invoke("logs", path, "--trace", "batch-1", "--max-scan-rows", "3")
        self.assertEqual(result["scanned_lines"], 3)
        self.assertEqual(result["matched_events"], 1)
        self.assertTrue(result["truncated"])
        for evidence in (result["first_error"], result["groups"][0], result["trace_timeline"][0]):
            self.assertTrue(evidence["sample_truncated"])
            self.assertNotIn("missing input mapping", evidence["sample"])

        result, _ = self.invoke("logs", path, "--max-scan-rows", "5")
        self.assertFalse(result["truncated"])
        self.assertFalse(result["first_error"]["sample_truncated"])
        self.assertIn("missing input mapping", result["first_error"]["sample"])

    def test_scan_cap_does_not_mark_a_finished_event_as_incomplete(self):
        structured = self.write("structured.log", '{"level":"error","message":"first"}\n'
                                '{"level":"error","message":"second"}\n')
        first_shard = self.write("first.log", "2026-01-01T00:00:01Z ERROR first shard\n")
        next_shard = self.write("next.log", "2026-01-01T00:00:02Z ERROR second shard\n")
        for path, options in ((structured, ()), (first_shard, ("--also", next_shard))):
            with self.subTest(path=path):
                result, _ = self.invoke("logs", path, *options, "--max-scan-rows", "1")
                self.assertTrue(result["truncated"])
                self.assertEqual(result["matched_events"], 1)
                self.assertFalse(result["first_error"]["sample_truncated"])

    def test_invalid_log_filters_are_structured(self):
        path = self.write("x.log", "ERROR test\n")
        for flags, code in ((("--grep", "["), "invalid_regex"), (("--since", "yesterday"), "invalid_time"),
                            (("--level", "NONSENSE"), "invalid_level"),
                            (("--since", "2026-02-01", "--until", "2026-01-01"), "invalid_time")):
            result, _ = self.invoke("logs", path, *flags, ok=False)
            self.assertEqual(result["error"]["code"], code)

    def test_error_sample_is_trimmed_and_top_limit_is_respected(self):
        path = self.write("long.log", "ERROR first\n" + "  stack line\n" * 2000 + "ERROR second\n")
        result, run = self.invoke("logs", path, "--top", "1", "--cell-chars", "100", "--max-chars", "1200")
        self.assertLessEqual(len(run.stdout), 1200)
        self.assertLessEqual(len(result.get("groups", [])), 1)
        self.assertTrue(result["output_truncated"])

    def test_redact_header_and_key_spellings(self):
        for value, expected in (
            ("bEaReR abcdef", "Bearer [REDACTED]"),
            ("Authorization: Basic abcdef", "Authorization: [REDACTED]"),
            ("Authorization: Bearer abcdef", "Authorization: [REDACTED]"),
            ("authorization=Bearer abcdef", "authorization=[REDACTED]"),
            ("Authorization: [Bearer abcdef]", "Authorization: [REDACTED]"),
            ("authorization=[Bearer abcdef]", "authorization=[REDACTED]"),
            ("Authorization: (Bearer abcdef)", "Authorization: [REDACTED]"),
            ("Authorization: {Bearer abcdef}", "Authorization: [REDACTED]"),
            ("headers=map[Authorization:[Bearer abcdef]]", "headers=map[Authorization:[REDACTED]]"),
            ("curl -H 'Authorization: Bearer abc.def' ok", "curl -H 'Authorization: [REDACTED]' ok"),
            ("Authorization: [Bearer abcdef", "Authorization: [REDACTED]"),
            ("[Bearer abcdef]", "[Bearer [REDACTED]]"),
            ("password=abc(def)", "password=[REDACTED]"),
            ("token=abc[secret]", "token=[REDACTED]"),
            ("api_key=key<val>", "api_key=[REDACTED]"),
            ("authorization: map[Bearer abcdef]", "authorization: [REDACTED]"),
            ("authorization: map[Basic abcdef]", "authorization: [REDACTED]"),
            ("Bearer [abcdef]", "Bearer [REDACTED]"),
            ("Bearer abc(def)xyz", "Bearer [REDACTED]"),
            ("token=abc[secret]def", "token=[REDACTED]"),
            ("password=[hunter2]def", "password=[REDACTED]"),
            ("https://user:secret@example.test/a", "https://[REDACTED]@example.test/a"),
            ('api-key="secret value"', "api-key=[REDACTED]"),
            ("password='a b c'", "password=[REDACTED]"),
            ("token=abc&next=2", "token=[REDACTED]&next=2"),
            ("sk-abcdefghijklmnop", "[REDACTED]"),
            ("AKIAABCDEFGHIJKLMNOP", "[REDACTED]"),
            ("ghp_abcdefghijklmnop", "[REDACTED]"),
            ("订单 001 remain unchanged", "订单 001 remain unchanged"),
        ):
            with self.subTest(value=value):
                self.assertEqual(redact(value), expected)

    def test_go_slash_and_clf_timestamps_start_new_events(self):
        path = self.write("slash.log", "2026/12/09 12:00:00 ERROR first one\n"
                                        "  2026/12/09 12:00:01 ERROR first one\n"
                                        "09/Dec/2026:12:00:02 +0800 ERROR third one\n")
        result, _ = self.invoke("logs", path)
        self.assertEqual(result["event_count"], 3)
        self.assertEqual(result["severity_counts"], {"ERROR": 3})
        self.assertEqual(result["time_range"], {"first": "2026-12-09T04:00:02Z", "last": "2026-12-09T12:00:01Z"})
        groups = [group for group in result["groups"] if "first one" in group["signature"]]
        self.assertEqual(groups[0]["count"], 2)

    def test_json_structured_logs_with_multiline_stacktrace_and_epoch(self):
        records = [
            {"level": "error", "ts": 1700000000, "msg": "request failed",
             "stack": 'Traceback (most recent call last):\n  File "a.py", line 1\nValueError: boom'},
            {"message": "recovered", "time": 1700000001000, "severity": "warn"},
            {"error": "disk full"},
        ]
        path = self.write("json.log", "".join(json.dumps(record) + "\n" for record in records))
        result, _ = self.invoke("logs", path, "--cell-chars", "4096", "--level", "WARN,ERROR")
        self.assertEqual(result["event_count"], 3)
        self.assertEqual(result["severity_counts"], {"ERROR": 2, "WARN": 1})
        self.assertEqual(result["time_range"], {"first": "2023-11-14T22:13:20Z", "last": "2023-11-14T22:13:21Z"})
        self.assertTrue(any("ValueError: boom" in group["sample"] for group in result["groups"]))
        self.assertTrue(any("recovered" in group["sample"] for group in result["groups"]))

    def test_json_group_upgrades_its_sample_to_the_first_stack(self):
        rows = [{"level": "error", "msg": "request failed"},
                {"level": "error", "msg": "request failed",
                 "stack": "Traceback (most recent call last):\nValueError: token=private-value"},
                {"level": "error", "msg": "request failed", "stack": "TypeError: later failure"}]
        path = self.write("merged-json.log", "\n".join(json.dumps(row) for row in rows) + "\n")
        payload, run = self.invoke("logs", path, "--cell-chars", "4096")
        self.assertEqual(payload["matched_events"], 3)
        self.assertEqual(len(payload["groups"]), 1)
        self.assertEqual(payload["groups"][0]["count"], 3)
        self.assertIn("ValueError", payload["groups"][0]["sample"])
        self.assertNotIn("later failure", payload["groups"][0]["sample"])
        self.assertNotIn("private-value", run.stdout)

    def test_json_structured_logs_are_redacted_and_do_not_break_plain_text(self):
        path = self.write("mixed.log", json.dumps({"level": "info", "msg": "token=raw-secret"}) + "\n"
                                         + 'Traceback (most recent call last):\n  File "a.py", line 1\nValueError: plain\n'
                                         + json.dumps({"level": "error", "msg": "json secret", "stack": "token=other-secret"}) + "\n")
        result, run = self.invoke("logs", path, "--cell-chars", "4096")
        self.assertNotIn("raw-secret", run.stdout)
        self.assertNotIn("other-secret", run.stdout)
        self.assertIn("ValueError", run.stdout)
        self.assertEqual(result["event_count"], 3)

    def test_also_scans_rotated_shards_and_shares_scan_cap(self):
        first = self.write("app.log", "2026-01-01T00:00:01Z ERROR first shard failure\n")
        second = self.write("app.rotated.log", "2026-01-01T00:00:02Z ERROR second shard failure\n"
                                                 "2026-01-01T00:00:03Z WARN third shard warning\n")
        compressed = self.gz(second)
        result, _ = self.invoke("logs", first, "--also", compressed, "--cell-chars", "4096")
        self.assertEqual(result["scanned_lines"], 3)
        self.assertEqual(result["line_count"], 3)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["event_count"], 3)
        self.assertEqual(result["severity_counts"], {"ERROR": 2, "WARN": 1})
        self.assertEqual(result["path"], str(first.resolve()))
        self.assertEqual(result["extra_paths"], [str(compressed.resolve())])
        result, _ = self.invoke("logs", first)
        self.assertNotIn("extra_paths", result)
        result, _ = self.invoke("logs", first, "--also", compressed, "--max-scan-rows", "2")
        self.assertEqual(result["scanned_lines"], 2)
        self.assertTrue(result["truncated"])
        self.assertIsNone(result["line_count"])
        self.assertEqual(result["event_count"], 2)
        result, _ = self.invoke("logs", first, "--also", self.write("data.csv", "id\n1\n"), ok=False)
        self.assertEqual(result["error"]["code"], "unsupported_operation")

    def test_logs_reads_bounded_stdin(self):
        result, _ = self.invoke("logs", "-", stdin="2026-01-01T00:00:01Z ERROR stdin failure\n")
        self.assertEqual(result["path"], "-")
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["severity_counts"], {"ERROR": 1})
        self.assertEqual(result["groups"][0]["count"], 1)
        self.assertEqual(result["first_error"]["severity"], "ERROR")

    def test_nginx_access_status_levels(self):
        text = ('127.0.0.1 - - [09/Dec/2026:12:00:00 +0800] "GET /a HTTP/1.1" 502 123\n'
                '127.0.0.1 - - [09/Dec/2026:12:00:01 +0800] "GET /b HTTP/1.1" 404 12\n'
                '127.0.0.1 - - [09/Dec/2026:12:00:02 +0800] "GET /c HTTP/1.1" 200 34\n')
        path = self.write("nginx.log", text)
        result, _ = self.invoke("logs", path, "--level", "INFO,WARN,ERROR")
        self.assertEqual(result["severity_counts"], {"ERROR": 1, "WARN": 1, "INFO": 1})
        result, _ = self.invoke("logs", path)
        self.assertEqual(result["matched_events"], 1)
        self.assertEqual(result["groups"][0]["severity"], "ERROR")

    def test_first_error_prefers_earliest_timestamped_error(self):
        text = ("2026-01-01T00:00:01Z ERROR earliest failure\n"
                "2026-01-01T00:00:02Z ERROR repeated failure\n"
                "2026-01-01T00:00:03Z ERROR repeated failure\n"
                "2026-01-01T00:00:04Z ERROR repeated failure\n")
        result, _ = self.invoke("logs", self.write("first-error.log", text))
        self.assertEqual(result["first_error"]["time"], "2026-01-01T00:00:01Z")
        self.assertEqual(result["first_error"]["severity"], "ERROR")
        self.assertIn("earliest failure", result["first_error"]["sample"])
        self.assertFalse(result["first_error"]["sample_truncated"])

    def test_java_caused_by_root_cause_is_reported(self):
        text = ("2026-01-01 00:00:01 ERROR request failed\n"
                "java.lang.RuntimeException: request 12 failed\n"
                "\tat app.Main.main(Main.java:12)\n"
                "Caused by: java.io.IOException: refused at 127.0.0.1\n"
                "\tat app.Client.open(Client.java:8)\n")
        result, _ = self.invoke("logs", self.write("root-cause.log", text), "--cell-chars", "4096")
        group = result["groups"][0]
        self.assertIn("java.io.IOException", group["root_cause"])
        self.assertNotIn("127.0.0.1", group["root_cause"])
        plain, _ = self.invoke("logs", self.write("plain.log", "2026-01-01T00:00:01Z ERROR plain\n"))
        self.assertNotIn("root_cause", plain["groups"][0])

    def test_trace_collects_full_cross_severity_timeline_with_redaction(self):
        records = [
            {"level": "error", "ts": "2026-01-01T00:00:03Z", "msg": "failed token=supersecret", "request_id": "req-123"},
            {"level": "info", "ts": "2026-01-01T00:00:01Z", "msg": "started", "request_id": "req-123"},
            {"level": "warn", "ts": "2026-01-01T00:00:02Z", "msg": "slow token=othersecret", "request_id": "req-123"},
            {"level": "error", "ts": "2026-01-01T00:00:00Z", "msg": "decoy", "request_id": "req-999"},
        ]
        path = self.write("trace.log", "".join(json.dumps(record) + "\n" for record in records))
        result, run = self.invoke("logs", path, "--trace", "req-123", "--cell-chars", "4096")
        self.assertEqual(result["trace_id"], "req-123")
        timeline = result["trace_timeline"]
        self.assertEqual([item["severity"] for item in timeline], ["INFO", "WARN", "ERROR"])
        self.assertEqual([item["time"] for item in timeline],
                         ["2026-01-01T00:00:01Z", "2026-01-01T00:00:02Z", "2026-01-01T00:00:03Z"])
        self.assertNotIn("supersecret", run.stdout)
        self.assertNotIn("othersecret", run.stdout)
        self.assertIn("[REDACTED]", run.stdout)
        plain, _ = self.invoke("logs", self.write("plain-trace.log",
                                                  "2026-01-01T00:00:01Z INFO [req-123] started\n"
                                                  "2026-01-01T00:00:02Z ERROR [req-123] failed\n"), "--trace", "req-123")
        self.assertEqual([item["severity"] for item in plain["trace_timeline"]], ["INFO", "ERROR"])

    def test_fractional_timestamp_widths_normalize_consistently(self):
        from lib.common import timestamp
        self.assertEqual(timestamp("2026-01-01T00:00:00.1Z"), "2026-01-01T00:00:00.100000Z")
        self.assertEqual(timestamp("2026-01-01T00:00:00.1234567Z"), "2026-01-01T00:00:00.123456Z")

    def test_json_log_field_normalization_and_time_fallbacks(self):
        records = [
            {"level": "error", "msg": {"detail": "boom"}, "error": 7},
            {"level": "info", "message": ["step", 1]},
        ]
        path = self.write("json-fields.log", "".join(json.dumps(record) + "\n" for record in records))
        result, _ = self.invoke("logs", path, "--level", "INFO,ERROR")
        self.assertEqual(result["event_count"], 2)
        samples = {group["signature"]: group["sample"] for group in result["groups"]}
        self.assertEqual(samples['{"detail": "boom"}'], '{"detail": "boom"}\n7')
        self.assertEqual(samples['["step", <n>]'], '["step", 1]')
        self.assertEqual(result["time_range"], {"first": None, "last": None})

        times = [
            {"level": "error", "ts": True, "msg": "bool time"},
            {"level": "error", "ts": 12345, "msg": "small epoch"},
            {"level": "error", "ts": {"seconds": 1}, "msg": "object time"},
        ]
        path = self.write("json-times.log", "".join(json.dumps(record) + "\n" for record in times))
        result, _ = self.invoke("logs", path, "--level", "ERROR")
        self.assertEqual(result["event_count"], 3)
        self.assertEqual(result["time_range"], {"first": None, "last": None})
        self.assertEqual(result["first_error"]["signature"], "bool time")
        self.assertIsNone(result["first_error"]["time"])
        self.assertTrue(all(group["first_seen"] is None for group in result["groups"]))

    def test_json_event_keeps_lines_past_the_first_four_in_its_tail(self):
        record = {"level": "error", "msg": "m1", "message": "m2", "error": "e3", "err": "e4",
                  "exception": "e5", "stack": "s6", "traceback": "t7"}
        path = self.write("json-many.log", json.dumps(record) + "\n")
        result, _ = self.invoke("logs", path, "--level", "ERROR", "--cell-chars", "4096")
        group = result["groups"][0]
        self.assertEqual(group["signature"], "m1")
        self.assertEqual(group["sample"], "m1\nm2\ne3\ne4\ne5\ns6\nt7")

    def test_json_traceback_signature_uses_the_exception_past_the_first_four(self):
        record = {"level": "error", "msg": "Traceback (most recent call last):",
                  "message": '  File "a.py", line 1, in one',
                  "error": '  File "b.py", line 2, in two',
                  "err": '  File "c.py", line 3, in three',
                  "exception": '  File "d.py", line 4, in four',
                  "stack": "KeyError: missing"}
        path = self.write("json-stack.log", json.dumps(record) + "\n")
        result, _ = self.invoke("logs", path, "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["groups"][0]["signature"], "KeyError: missing")

    def test_canonical_keeps_tokens_that_only_look_like_ipv6(self):
        self.assertEqual(canonical("host a:b:c up"), "host a:b:c up")
        self.assertEqual(canonical("peer ::1"), "peer <ip>")

    def test_exception_line_promotes_an_unknown_event_to_error(self):
        text = "service noise\n    detail line\njava.lang.RuntimeException: boom\n"
        result, _ = self.invoke("logs", self.write("unknown-stack.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["severity_counts"], {"ERROR": 1})
        self.assertEqual(result["matched_events"], 1)
        group = result["groups"][0]
        self.assertEqual(group["signature"], "service noise")
        self.assertIn("java.lang.RuntimeException: boom", group["sample"])

    def test_unclassified_lines_and_out_of_range_access_status_are_unknown(self):
        text = ('127.0.0.1 - - [09/Dec/2026:12:00:00 +0800] "GET /a HTTP/1.1" 999 0\n'
                "plain unstructured line\n")
        result, _ = self.invoke("logs", self.write("unknown.log", text), "--level", "UNKNOWN")
        self.assertEqual(result["severity_counts"], {"UNKNOWN": 2})
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["matched_events"], 2)

    def test_leading_blank_lines_are_skipped(self):
        path = self.write("leading-blank.log", "\n   \nERROR first failure\n")
        result, _ = self.invoke("logs", path)
        self.assertEqual(result["scanned_lines"], 3)
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["severity_counts"], {"ERROR": 1})
        self.assertEqual(result["groups"][0]["signature"], "ERROR first failure")

    def test_broken_or_keyless_json_lines_are_parsed_as_plain_text(self):
        text = '{"level":"error","msg":"structured"}\n{broken}\n{"foo":1}\n'
        result, _ = self.invoke("logs", self.write("broken-json.log", text), "--level", "UNKNOWN")
        self.assertEqual(result["event_count"], 3)
        self.assertEqual(result["severity_counts"], {"ERROR": 1, "UNKNOWN": 2})
        self.assertEqual(result["matched_events"], 2)
        self.assertEqual(sorted(group["signature"] for group in result["groups"]),
                         ['{"foo":<n>}', "{broken}"])

    def test_truncated_headerless_traceback_keys_on_its_header(self):
        text = 'Traceback (most recent call last):\n  File "a.py", line 1, in main\n'
        result, _ = self.invoke("logs", self.write("truncated-stack.log", text), "--cell-chars", "4096")
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["severity_counts"], {"ERROR": 1})
        self.assertEqual(result["groups"][0]["signature"], "Traceback (most recent call last):")

    def test_scan_cap_stops_before_opening_following_shards(self):
        import io
        from contextlib import nullcontext
        from lib.logs import LogReader

        class Source:
            def __init__(self, text=None):
                self.text = text

            def open_text(self):
                if self.text is None:
                    raise AssertionError("a shard after truncation must never be opened")
                return nullcontext(io.StringIO(self.text))

        reader = LogReader([Source("ERROR one\nERROR two\nERROR three\n"), Source()], 2)
        events = list(reader.events())
        self.assertTrue(reader.truncated)
        self.assertEqual(reader.lines, 2)
        self.assertEqual(len(events), 2)

    def test_scan_cap_stops_before_reading_following_shards(self):
        first = self.write("cap-first.log",
                           "2026-01-01T00:00:01Z ERROR first\n"
                           "2026-01-01T00:00:02Z ERROR second\n"
                           "2026-01-01T00:00:03Z ERROR third\n")
        second = self.write("cap-second.log", "2026-01-01T00:00:04Z ERROR from second shard\n")
        result, _ = self.invoke("logs", first, "--also", second, "--max-scan-rows", "2")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["scanned_lines"], 2)
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["matched_events"], 2)
        self.assertEqual(result["extra_paths"], [str(second.resolve())])
        self.assertFalse(any("second shard" in group["signature"] for group in result["groups"]))

    def test_grep_filters_out_non_matching_events(self):
        path = self.write("grep-filter.log", "ERROR alpha failed\nERROR beta failed\n")
        result, _ = self.invoke("logs", path, "--grep", "alpha")
        self.assertEqual(result["event_count"], 2)
        self.assertEqual(result["matched_events"], 1)
        self.assertEqual(result["groups"][0]["signature"], "ERROR alpha failed")

    def test_more_than_1024_signatures_evicts_the_least_frequent_group(self):
        def code(index):
            letters = []
            for _ in range(3):
                index, remainder = divmod(index, 26)
                letters.append(chr(97 + remainder))
            return "".join(reversed(letters))

        # 1023 signatures with two events each, plus one unique signature in the middle
        # of the insertion order. The 1025th distinct signature must evict the count-1
        # group (least frequent), not the first, last or most frequent one.
        lines = []
        for index in list(range(512)) + [None] + list(range(512, 1023)):
            if index is None:
                lines.append("ERROR unique zzz")
                continue
            signature = "ERROR repeated " + code(index)
            lines.extend([signature, signature])
        lines.append("ERROR aaa new")
        path = self.write("many-groups.log", "\n".join(lines) + "\n")
        result, _ = self.invoke("logs", path, "--top", "1000", "--limit", "1000", "--max-chars", "1000000")
        self.assertEqual(result["event_count"], 2048)
        self.assertEqual(result["matched_events"], 2048)
        self.assertTrue(result["groups_approximate"])
        self.assertTrue(result["groups_truncated"])
        self.assertEqual(len(result["groups"]), 1000)
        self.assertNotIn("ERROR unique zzz", [group["signature"] for group in result["groups"]])
        top = result["groups"][0]
        self.assertEqual(top["signature"], "ERROR aaa new")
        self.assertEqual(top["count"], 2)
        self.assertEqual(top["max_count_error"], 1)

    def test_logs_rejects_tabular_input(self):
        result, _ = self.invoke("logs", self.write("data.csv", "id\n1\n"), ok=False)
        self.assertEqual(result["error"]["code"], "unsupported_operation")
        self.assertIn("logs expects .log/.txt", result["error"]["message"])

    def test_extra_shard_warnings_are_merged_with_dedup_and_cap(self):
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        from lib.logs import analyze_logs
        from lib.source import DataSource

        # Log shards do not currently emit warnings of their own, so exercise the
        # shard-warning merge with warned DataSource instances.
        primary = self.write("primary.log", "ERROR primary failure\n")
        first_extra = self.write("first-extra.log", "ERROR first extra\n")
        second_extra = self.write("second-extra.log", "ERROR second extra\n")
        shard_warnings = {
            first_extra.name: ["w%d" % index for index in range(9)],
            second_extra.name: ["w0", "w9", "w10"],
        }
        original_init = DataSource.__init__

        def warned_init(source, path, *args, **kwargs):
            original_init(source, path, *args, **kwargs)
            source.warnings = list(shard_warnings.get(Path(path).name, ()))

        source = DataSource(primary)
        args = SimpleNamespace(max_scan_rows=100, top=10, limit=10,
                               also=[str(first_extra), str(second_extra)])
        with patch.object(DataSource, "__init__", warned_init):
            result = analyze_logs(source, args)
        self.assertEqual(result["extra_paths"],
                         [str(first_extra.resolve()), str(second_extra.resolve())])
        self.assertEqual(result["warnings"], ["w%d" % index for index in range(10)])
        self.assertEqual(result["event_count"], 3)
