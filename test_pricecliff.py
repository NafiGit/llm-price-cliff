import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path

import pricecliff

HERE = Path(__file__).resolve().parent
BIG = ["--input-tokens", "2000000000", "--output-tokens", "400000000"]
CSV_HEADER = "model,input_tokens,output_tokens,cached_tokens\n"


def cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = pricecliff.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def cli_json(*argv):
    code, out, err = cli(*argv, "--json")
    if code == pricecliff.EXIT_USAGE:
        raise AssertionError(err)
    return json.loads(out)


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return str(path)


class ArithmeticTest(unittest.TestCase):
    def setUp(self):
        self.prices = pricecliff.load_prices(pricecliff.DEFAULT_PRICES)

    def analyze(self, tier="standard", storage=0, cached=0):
        usage = {"gemini-3.8-flash": {
            "input": 2_000_000_000, "output": 400_000_000, "cached": cached}}
        return pricecliff.analyze(self.prices, usage, tier, storage)

    def test_exact_uncached(self):
        result = self.analyze()
        self.assertEqual(result["before"]["total"], Decimal("3000"))
        self.assertEqual(result["after"]["total"], Decimal("6000"))
        self.assertEqual(result["delta_usd"], Decimal("3000"))
        self.assertEqual(result["delta_pct"], Decimal("100"))

    def test_cached_is_subset_of_input(self):
        result = self.analyze(cached=500_000_000)
        # 1500M * 0.75 + 500M * 0.075 + 400M * 3.75
        self.assertEqual(result["before"]["total"], Decimal("2662.5"))
        self.assertEqual(result["after"]["total"], Decimal("5325"))

    def test_cache_storage(self):
        result = self.analyze(storage=10_000_000)
        self.assertEqual(result["before"]["storage"], Decimal("5"))
        self.assertEqual(result["after"]["storage"], Decimal("10"))
        self.assertEqual(
            {u["name"] for u in result["unavailable"]},
            {"gemini-helium (standard)", "gemini-3.5-flash-lite (standard)"})

    def test_new_batch_equals_old_standard(self):
        for cached in (0, 123_456_789):
            self.assertEqual(
                self.analyze("batch", cached=cached)["after"]["total"],
                self.analyze("standard", cached=cached)["before"]["total"])

    def test_alternatives_ranked(self):
        alternatives = self.analyze()["alternatives"]
        self.assertEqual(
            [(a["rank"], a["name"], a["after_usd"]) for a in alternatives],
            [(1, "gemini-3.5-flash-lite (standard)", Decimal("1600")),
             (2, "gemini-3.8-flash (batch)", Decimal("3000")),
             (3, "gemini-helium (standard)", Decimal("6000"))])
        self.assertEqual(alternatives[0]["savings_usd"], Decimal("4400"))

    def test_batch_tier_has_no_batch_alternative(self):
        names = [a["name"] for a in self.analyze("batch")["alternatives"]]
        self.assertEqual(names, ["gemini-3.5-flash-lite (batch)", "gemini-helium (batch)"])


class CliTest(TempDirTest):
    def test_json_shape(self):
        data = cli_json(*BIG)
        self.assertEqual(set(data), {
            "tier", "models", "usage", "cliff_date", "before_through", "before", "after",
            "delta_usd", "delta_pct", "alternatives", "unavailable", "source", "checked",
            "notes", "input_mode", "demo_data", "gate"})
        self.assertEqual(set(data["before"]), {"input", "cached", "output", "storage", "total"})
        self.assertEqual(
            set(data["alternatives"][0]),
            {"rank", "name", "model", "tier", "after_usd", "savings_usd", "savings_pct"})
        self.assertEqual(data["before"]["total"], 3000.0)
        self.assertEqual(data["after"]["total"], 6000.0)
        self.assertEqual(data["checked"], "2026-12-31")
        self.assertFalse(data["demo_data"])

    def test_csv_aggregates_rows(self):
        path = self.write("u.csv", CSV_HEADER
                          + "gemini-3.8-flash,1500000000,100000000,0\n"
                          + "gemini-3.8-flash,500000000,300000000,0\n")
        data = cli_json("--usage-csv", path)
        self.assertEqual(data["usage"]["input_tokens"], 2_000_000_000)
        self.assertEqual(data["usage"]["output_tokens"], 400_000_000)
        self.assertEqual(data["after"]["total"], 6000.0)

    def test_csv_prices_each_model_at_its_own_rate(self):
        path = self.write("u.csv", CSV_HEADER
                          + "gemini-3.8-flash,1000000,0,0\n"
                          + "gemini-3.5-flash-lite,1000000,0,0\n")
        data = cli_json("--usage-csv", path)
        self.assertEqual(data["before"]["total"], 1.05)
        self.assertEqual(data["after"]["total"], 1.8)
        only = cli_json("--usage-csv", path, "--model", "gemini-3.8-flash")
        self.assertEqual(only["after"]["total"], 1.5)

    def test_csv_errors(self):
        for text, message in (
                ("model,input_tokens\n", "missing CSV column"),
                (CSV_HEADER, "no data rows"),
                (CSV_HEADER + "gemini-3.8-flash,10,1,11\n", "line 2"),
                (CSV_HEADER + "gemini-3.8-flash,10,1\n", "wrong number of fields"),
                (CSV_HEADER + "nope,10,1,0\n", "unknown model")):
            code, _, err = cli("--usage-csv", self.write("bad.csv", text))
            self.assertEqual(code, 2, text)
            self.assertIn(message, err)

    def test_invalid_flags(self):
        for argv, message in (
                (["--input-tokens", "10", "--output-tokens", "1", "--cached-tokens", "11"],
                 "exceed input"),
                (["--input-tokens", "-1", "--output-tokens", "1"], "whole number"),
                (["--input-tokens", "1.5", "--output-tokens", "1"], "whole number"),
                (["--input-tokens", "nan", "--output-tokens", "1"], "whole number"),
                ([*BIG, "--cached-tokens", ""], "not a number"),
                (["--input-tokens", "10"], "both required"),
                (["--demo", *BIG], "exactly one"),
                ([], "exactly one"),
                ([*BIG, "--model", "nope"], "unknown model"),
                ([*BIG, "--fail-on-increase-pct", "nan"], "must be a number")):
            code, out, err = cli(*argv)
            self.assertEqual((code, out), (2, ""), argv)
            self.assertIn(message, err)

    def test_fail_gate_exit_code(self):
        def exit_code(limit):
            return subprocess.run(
                [sys.executable, str(HERE / "pricecliff.py"), *BIG,
                 "--fail-on-increase-pct", limit],
                capture_output=True).returncode

        self.assertEqual(exit_code("50"), 1)
        self.assertEqual(exit_code("100"), 0)  # fails only when the limit is exceeded

    def test_custom_prices_file(self):
        rates = {"input": 1, "output": 2, "cached": 0.5}
        path = self.write("p.json", json.dumps({
            "source": "<script>x</script>", "checked": "2030-01-01",
            "cliff_date": "2030-03-01", "default_model": "m",
            "models": {"m": {"standard": {"before": rates, "after": rates}}}}))
        report = self.tmp / "r.html"
        code, out, _ = cli("--prices", path, *BIG, "--html", str(report))
        self.assertEqual(code, 0)
        self.assertIn("through 2030-02-28", out)
        self.assertIn("no batch tier", out)
        self.assertNotIn("<script>", report.read_text(encoding="utf-8"))

    def test_bad_prices_file(self):
        code, _, err = cli("--prices", self.write("p.json", "{}"), *BIG)
        self.assertEqual(code, 2)
        self.assertIn("source", err)

    def test_demo_is_labelled(self):
        report = self.tmp / "demo.html"
        code, out, _ = cli("--demo", "--html", str(report))
        self.assertEqual(code, 0)
        self.assertIn("DEMO DATA", out)
        text = report.read_text(encoding="utf-8")
        self.assertIn("DEMO DATA", text)
        self.assertNotIn("<link", text)
        self.assertNotIn("<script", text)


if __name__ == "__main__":
    unittest.main()
