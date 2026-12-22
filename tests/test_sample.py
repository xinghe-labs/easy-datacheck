from collections import Counter
from types import SimpleNamespace

from support import CliCase
from lib.common import DataError
from lib.sample import sample


class TestSample(CliCase):
    def setUp(self):
        super().setUp()
        self.csv = self.write("rows.csv", "id,team\n" + "".join(str(n) + "," + ("A" if n < 90 else "B") + "\n" for n in range(100)))

    def test_head_and_tail(self):
        for mode, expected in (("head", ["0", "1", "2"]), ("tail", ["97", "98", "99"])):
            result, _ = self.invoke("sample", self.csv, "--mode", mode, "--n", "3")
            self.assertEqual([row["id"] for row in result["rows"]], expected)
            self.assertEqual(result["scanned_rows"], 3 if mode == "head" else 100)

    def test_head_does_not_request_next_record(self):
        class StreamingSource:
            columns = ["id"]

            def rows(self):
                yield {"id": 1}
                yield {"id": 2}
                raise AssertionError("head consumed record n+1")

            def metadata(self):
                return {}

        result = sample(StreamingSource(), SimpleNamespace(mode="head", n=2, seed=42, col=None, cell_chars=200))
        self.assertEqual(result["rows"], [{"id": 1}, {"id": 2}])

    def test_random_is_deterministic_reservoir(self):
        first, _ = self.invoke("sample", self.csv, "--mode", "random", "--n", "10", "--seed", "42")
        repeat, _ = self.invoke("sample", self.csv, "--mode", "random", "--n", "10", "--seed", "42")
        other, _ = self.invoke("sample", self.csv, "--mode", "random", "--n", "10", "--seed", "43")
        self.assertEqual(first["rows"], repeat["rows"])
        self.assertNotEqual(first["rows"], other["rows"])
        self.assertEqual(len({row["id"] for row in first["rows"]}), 10)
        self.assertEqual(first["scanned_rows"], 100)
        self.assertTrue(first["scan_complete"])

    def test_stratified_equal_allocation_is_total_n_and_deterministic(self):
        flags = ("sample", self.csv, "--mode", "stratified", "--col", "team", "--n", "10", "--seed", "42")
        first, _ = self.invoke(*flags)
        repeat, _ = self.invoke(*flags)
        self.assertEqual(Counter(row["team"] for row in first["rows"]), {"A": 5, "B": 5})
        self.assertEqual(first["rows"], repeat["rows"])
        self.assertEqual(first["strata_count"], 2)

    def test_stratified_requires_valid_column(self):
        result, _ = self.invoke("sample", self.csv, "--mode", "stratified", ok=False)
        self.assertEqual(result["error"]["code"], "column_required")
        result, _ = self.invoke("sample", self.csv, "--mode", "stratified", "--col", "missing", ok=False)
        self.assertEqual(result["error"]["code"], "unknown_column")

    def test_short_empty_gzip_and_sqlite_samples(self):
        for mode in ("head", "tail", "random", "stratified"):
            path = self.write("short.tsv", "id\tteam\n1\tA\n2\tB\n")
            result, _ = self.invoke("sample", self.gz(path), "--mode", mode, "--n", "10", "--col", "team")
            self.assertEqual(len(result["rows"]), 2)
            result, _ = self.invoke("sample", self.write("empty.csv", "id,team\n"), "--mode", mode, "--col", "team")
            self.assertEqual(result["rows"], [])
        result, _ = self.invoke("sample", self.database(), "--table", "users", "--mode", "tail", "--n", "1")
        self.assertEqual(result["rows"][0]["id"], 3)

    def test_retained_row_budget_is_enforced(self):
        class BigSource:
            columns = ["big"]

            def rows(self):
                payload = b"\x00" * (1024 * 1024)
                for _ in range(20):
                    yield {"big": payload}

            def metadata(self):
                return {}

        arguments = SimpleNamespace(mode="head", n=20, seed=42, col=None, cell_chars=2_000_000)
        with self.assertRaises(DataError) as error:
            sample(BigSource(), arguments)
        self.assertEqual(error.exception.code, "resource_limit")
        self.assertIn("16 MiB", str(error.exception))

    def test_stratified_stratum_value_length_limit(self):
        path = self.write("long-stratum.csv", "id,team\n1," + "x" * 4097 + "\n")
        result, _ = self.invoke("sample", path, "--mode", "stratified", "--col", "team", ok=False)
        self.assertEqual(result["error"]["code"], "resource_limit")
        self.assertIn("4096 characters", result["error"]["message"])

    def test_stratified_strata_count_limit(self):
        rows = "".join("%d,t%d\n" % (index, index) for index in range(256))
        at_limit, _ = self.invoke("sample", self.write("strata-ok.csv", "id,team\n" + rows),
                                  "--mode", "stratified", "--col", "team", "--n", "3")
        self.assertEqual(at_limit["strata_count"], 256)
        self.assertEqual(len(at_limit["rows"]), 3)
        rows += "256,t256\n"
        over, _ = self.invoke("sample", self.write("strata-over.csv", "id,team\n" + rows),
                              "--mode", "stratified", "--col", "team", ok=False)
        self.assertEqual(over["error"]["code"], "resource_limit")
        self.assertIn("256 strata", over["error"]["message"])
