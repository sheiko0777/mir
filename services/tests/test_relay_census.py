"""Tests for the Across relayer census with synthetic logs."""

import tempfile
import unittest
from unittest import mock

from services import relay_census as rc
from services.common.report import validate_report
from services.common.rpc import RpcUnavailable

USDC_BASE, USDC_ARB = "833589fcd6edb6e08f4c7c32d4f71b54bda02913", "af88d065e77c8cc2239327c5edb3a432268e5831"
WETH_BASE = "4200000000000000000000000000000000000006"
R1, R2 = "11" * 20, "22" * 20


def w(n):
    return f"{n:064x}"


def log(token_in, token_out, paid_in, asked, paid_out, relayer=R1, exclusive="0" * 40, tx="0x01"):
    words = [token_in.rjust(64, "0"), token_out.rjust(64, "0"), w(paid_in), w(asked), w(0), w(0), w(0),
             exclusive.rjust(64, "0"), w(0), w(0), w(0), w(0), w(0), w(paid_out), w(0)]
    return {"transactionHash": tx, "data": "0x" + "".join(words),
            "topics": [rc.TOPIC_FILLED, "0x" + w(42161), "0x" + w(7), "0x" + relayer.rjust(64, "0")]}


class TestDecode(unittest.TestCase):
    def test_topic_matches_live_fills(self):
        self.assertEqual(rc.TOPIC_FILLED, "0x44b559f101f8fbcc8a0ea43fa91a05a729a5ea6e14a7c75aa750374690137208")

    def test_uses_the_amount_really_paid(self):
        f = rc.decode(log(USDC_ARB, USDC_BASE, 100_000_000, 99_990_000, 99_980_000, exclusive=R1))
        self.assertEqual((f.origin, f.asset, f.input_amount, f.output_amount, f.exclusive),
                         (42161, "USDC", 100_000_000, 99_980_000, True))
        self.assertEqual(f.relayer, "0x" + R1)

    def test_different_assets_are_not_priced(self):
        self.assertIsNone(rc.decode(log(USDC_ARB, WETH_BASE, 1, 1, 1)).asset)
        self.assertIsNone(rc.decode(log("ab" * 20, USDC_BASE, 1, 1, 1)).asset)


class TestAnalyze(unittest.TestCase):
    def test_sizes_shares_and_gas(self):
        fills = [rc.decode(l) for l in (
            log(USDC_ARB, USDC_BASE, 50_000_000, 0, 49_990_000, R1, tx="0xa"),   # earns 0.01
            log(USDC_ARB, USDC_BASE, 60_000_000, 0, 59_950_000, R1, tx="0xa"),   # earns 0.05
            log(USDC_ARB, USDC_BASE, 70_000_000, 0, 69_960_000, R2, tx="0xb"),   # earns 0.04
            log(WETH_BASE, WETH_BASE, 10 ** 18, 0, 10 ** 18 - 10 ** 15, R2, tx="0xc"),
            log("ab" * 20, USDC_BASE, 5, 0, 5, R2, tx="0xd"))]
        d = rc.analyze(fills, 2000.0, {"0xa": 0.04, "0xb": 0.01})
        small, _, large, _ = d["bySize"]
        self.assertEqual((small["fills"], small["relayers"], small["topSharePct"]), (3, 2, 66.7))
        self.assertEqual(small["medianGrossUsd"], 0.04)
        self.assertEqual((small["gasSamples"], small["medianGasUsd"]), (3, 0.02))  # 0xa is shared by two fills
        self.assertEqual(small["fillsLosingAfterGasPct"], 33.3)
        self.assertEqual((large["medianGrossUsd"], large["medianGrossBps"]), (2.0, 10.0))
        self.assertEqual((large["gasSamples"], large["medianGasUsd"], large["fillsLosingAfterGasPct"]), (0, None, None))
        self.assertEqual(d["unpricedFills"], 1)

    def test_nothing_is_unknown_not_zero(self):
        d = rc.analyze([], 2000.0, {})
        self.assertIsNone(d["overall"]["topSharePct"])
        self.assertIsNone(d["bySize"][0]["medianGrossUsd"])

    def test_l1_data_fee_is_included(self):
        r = {"gasUsed": hex(100), "effectiveGasPrice": hex(10 ** 9), "l1Fee": hex(10 ** 11)}
        self.assertAlmostEqual(rc.gas_cost_eth(r), 2e-7)


class TestCli(unittest.TestCase):
    def run_main(self, collect):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(rc, "collect", collect), \
                mock.patch.object(rc, "write_report", side_effect=lambda r, *_: seen.append(r)):
            seen = []
            return rc.main(["--out-dir", d]), seen

    def test_report_is_valid(self):
        code, (report,) = self.run_main(lambda *_: rc.analyze([], 2000.0, {}))
        self.assertEqual((code, validate_report(report)), (0, []))

    def test_unreachable_source(self):
        def down(*_):
            raise RpcUnavailable("https://key.example")
        code, (report,) = self.run_main(down)
        self.assertEqual((code, report["status"], validate_report(report)), (2, "source-unavailable", []))
        self.assertNotIn("key.example", str(report))


if __name__ == "__main__":
    unittest.main()
