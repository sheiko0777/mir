"""Tests for the backtest arithmetic. Series here are synthetic."""

import unittest

from services.guardian.backtest import (
    BASE_UNIT, Observation, Policy, _ranked, alerts_sent, first_liquidations, lead_hours, push_lead_hours, summarize,
)
from services.guardian.risk import LEVEL_CRITICAL, LEVEL_DANGER, LEVEL_WATCH, SCALE


def series(factors, debt=1000 * BASE_UNIT):
    """factors[0] is the oldest poll; the last one is hours_before == 0."""
    n = len(factors)
    return [Observation(n - 1 - i, None if f is None else int(f * 1000) * SCALE // 1000, debt)
            for i, f in enumerate(factors)]


class TestLead(unittest.TestCase):
    def test_lead_counts_from_the_start_of_the_final_stretch(self):
        s = series([2, 2, 1.2, 1.08, 1.02, 0.99])
        self.assertEqual(lead_hours(s, LEVEL_WATCH), 3)
        self.assertEqual(lead_hours(s, LEVEL_DANGER), 2)
        self.assertEqual(lead_hours(s, LEVEL_CRITICAL), 1)

    def test_an_alert_that_cleared_does_not_count(self):
        self.assertIsNone(lead_hours(series([1.2, 2, 2, 0.9]), LEVEL_WATCH))

    def test_the_last_block_alone_is_not_a_warning(self):
        self.assertIsNone(lead_hours(series([2, 2, 0.9]), LEVEL_WATCH))

    def test_failed_reads_do_not_count_as_safe_or_as_warning(self):
        self.assertEqual(lead_hours(series([1.2, None, 1.2, 0.9]), LEVEL_WATCH), 3)
        self.assertIsNone(lead_hours(series([None, None, 0.9]), LEVEL_WATCH))

    def test_position_opened_inside_the_last_hour(self):
        s = [Observation(1, 2 ** 256 - 1, 0), Observation(0, SCALE - 1, 5 * BASE_UNIT)]
        self.assertIsNone(lead_hours(s, LEVEL_WATCH))


class TestSummary(unittest.TestCase):
    def test_gate_uses_every_liquidation_including_small_ones(self):
        warned = series([1.05, 1.05, 0.9])
        missed_small = series([2, 2, 0.9], debt=BASE_UNIT)
        r = summarize([warned] * 8 + [missed_small] * 2, [series([2, 2, 2])], Policy())
        self.assertEqual(r["gate"]["observedShare"], "0.800")
        self.assertFalse(r["gate"]["passed"])
        self.assertEqual(r["leadLargeDebt"]["liquidations"], 8)

    def test_a_level_that_is_not_pushed_does_not_pass_the_gate(self):
        r = summarize([series([1.2, 1.2, 0.9])] * 10, [], Policy())
        self.assertEqual(r["lead"][LEVEL_WATCH]["share"], "1.000")
        self.assertEqual(r["gate"]["observedShare"], "0.000")

    def test_push_lead(self):
        self.assertEqual(push_lead_hours(series([2, 1.05, 1.05, 0.9])), 2)
        self.assertIsNone(push_lead_hours(series([1.05, 2, 2, 0.9])))   # warned, recovered, then a sudden drop
        self.assertIsNone(push_lead_hours(series([2, 2, 0.9])))          # only at the last block

    def test_no_data_does_not_pass(self):
        r = summarize([], [], Policy())
        self.assertFalse(r["gate"]["passed"])
        self.assertIsNone(r["lead"][LEVEL_WATCH]["share"])

    def test_controls(self):
        no_debt = [Observation(0, 2 ** 256 - 1, 0)]
        r = summarize([], [series([2, 1.05, 2]), series([2, 2, 2]), no_debt], Policy())
        self.assertEqual(r["controlsWithDebt"], 2)
        self.assertEqual(r["controlAlerts"][LEVEL_DANGER], {"alerted": 1, "share": "0.500"})
        self.assertEqual(sum(alerts_sent(series([2, 1.05, 2])).values()), 2)  # alert, then recovered


class TestSampling(unittest.TestCase):
    def test_first_liquidation_per_user_and_stable_order(self):
        def log(user, block):
            return {"topics": ["0x", "0x", "0x", "0x" + "0" * 24 + user * 40], "blockNumber": hex(block)}
        rows = first_liquidations([log("a", 9), log("b", 5), log("a", 7)])
        self.assertEqual([b for _, b in rows], [7, 5])
        self.assertEqual(_ranked(["x", "y", "z"], str), _ranked(["z", "x", "y"], str))


if __name__ == "__main__":
    unittest.main()
