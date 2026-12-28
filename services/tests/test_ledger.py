import contextlib
import io
import json
import os
import tempfile
import unittest

from services import ledger
from services.common.report import validate_report

HEAD = "date,service,kind,usd,note\n"


class TestLedger(unittest.TestCase):
    def months(self, body):
        return ledger.monthly(ledger.parse((HEAD + body).splitlines()))

    def test_net_per_service_and_month(self):
        a, b, c = self.months("2027-01-03,bot,hosting,-4.50,x\n2027-01-09,bot,income,10.00,\n"
                              "2027-01-09,scanner,rpc,-0.10,\n2027-02-01,bot,hosting,-4.50,\n")
        self.assertEqual((a["incomeUsd"], a["costUsd"], a["netUsd"]), ("10.00", "-4.50", "5.50"))
        self.assertEqual((b["service"], b["netUsd"]), ("scanner", "-0.10"))
        self.assertEqual((c["month"], c["incomeUsd"], c["netUsd"]), ("2027-02", "0", "-4.50"))

    def test_unknown_cost_makes_the_net_unknown(self):
        (m,) = self.months("2027-01-03,bot,time,?,\n2027-01-09,bot,income,10.00,\n")
        self.assertEqual((m["incomeUsd"], m["costUsd"], m["netUsd"], m["unknownEntries"]), ("10.00", None, None, 1))

    def test_bad_lines_are_refused(self):
        for line in ("2027-13-01,bot,rpc,-1,", "2027-01-01,bot,rpc,1,", "2027-01-01,bot,income,-1,", "2027-01-01,bot,gift,1,",
                     "2027-01-01,bot,rpc,,", "2027-01-01,bot,rpc,NaN,", "2027-01-01,bot,rpc", "2027-01-01,Bot X,rpc,-1,"):
            with self.subTest(line), self.assertRaisesRegex(ValueError, "line 2"):
                self.months(line + "\n")
        with self.assertRaises(ValueError):
            ledger.parse(["date,usd\n"])

    def test_report_never_contains_notes(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            path = os.path.join(d, "l.csv")
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write(HEAD + "2027-01-03,bot,time,?,secret client\n")
            self.assertEqual(ledger.main(["--file", path, "--out-dir", d]), 0)
            with open(os.path.join(d, "ledger", "latest.json"), encoding="utf-8") as f:
                text = f.read()
        self.assertNotIn("secret", text)
        self.assertEqual(validate_report(json.loads(text)), [])
        self.assertIsNone(json.loads(text)["summary"]["netUsd"])

    def test_missing_file(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ledger.main(["--file", "/nonexistent.csv"]), 2)


if __name__ == "__main__":
    unittest.main()
