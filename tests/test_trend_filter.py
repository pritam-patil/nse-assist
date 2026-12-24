"""momentum_trend_filtered: rule 1 unchanged, taken only in an index uptrend.

    python -m unittest discover -s tests -v

Pre-registered in docs/trend-filter-test-plan.md. These pin the rule to exactly
what that plan says, so the walk-forward judges the hypothesis that was written
down rather than whatever the code drifted into. The point-in-time properties
live in tests/test_point_in_time.py with the rest.
"""

import os
import tempfile
import unittest
from unittest import mock

from src import features, rules_config, signals, walkforward
from src.db import get_connection, init_db
from tests.test_point_in_time import synthetic_bars

FIRES = {"close": 100.0, "dist_52w_high": -0.01, "sma_50": 90.0, "volume_ratio_20": 2.0}


class RuleTestCase(unittest.TestCase):
    def test_the_setting_is_the_pre_registered_one(self):
        self.assertEqual(rules_config.MOMENTUM_TREND_INDEX_SMA, 200)

    def test_fires_only_when_momentum_fires_in_an_uptrend(self):
        self.assertEqual(signals.rule_momentum_continuation(FIRES), signals.LONG)
        self.assertEqual(
            signals.rule_momentum_trend_filtered({**FIRES, "index_trend_up": True}),
            signals.LONG)
        not_momentum = {**FIRES, "volume_ratio_20": 1.0, "index_trend_up": True}
        self.assertIsNone(signals.rule_momentum_trend_filtered(not_momentum))

    def test_a_downtrend_or_a_missing_reading_does_not_fire(self):
        for reading in (False, None):
            with self.subTest(reading=reading):
                self.assertIsNone(
                    signals.rule_momentum_trend_filtered({**FIRES, "index_trend_up": reading}))
        self.assertIsNone(signals.rule_momentum_trend_filtered(FIRES))

    def test_it_is_registered_but_not_enabled(self):
        """A rule missing from RULE_ENABLED defaults to enabled in signals.py, so the
        explicit False is what keeps it out of the live scan until it is judged."""
        self.assertIn(signals.MOMENTUM_TREND, signals.RULES)
        self.assertIs(rules_config.RULE_ENABLED[signals.MOMENTUM_TREND], False)
        self.assertNotIn(signals.MOMENTUM_TREND, signals.ENABLED_RULES)


class WiringTestCase(unittest.TestCase):
    def setUp(self):
        self.bars = synthetic_bars()
        features.clear_cache()

    def tearDown(self):
        features.clear_cache()

    def test_without_index_bars_the_filtered_rule_never_fires_and_nothing_else_moves(self):
        stocks = {"TESTCO": self.bars}
        with_index = walkforward.scan_with_features(stocks, index_bars=self.bars)
        features.clear_cache()
        without = walkforward.scan_with_features(stocks)

        def others(firings):
            return [(f["date"], f["rule"]) for f in firings
                    if f["rule"] != signals.MOMENTUM_TREND]

        self.assertEqual(others(with_index), others(without))
        self.assertFalse(any(f["rule"] == signals.MOMENTUM_TREND for f in without))

    def test_the_live_scan_attaches_the_reading_as_of_each_rows_own_date(self):
        handle, path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        conn = get_connection(path)
        try:
            init_db(conn)
            for symbol in ("TESTCO", features.INDEX_SYMBOL):
                conn.executemany(
                    "INSERT INTO prices (symbol, date, open, high, low, close, volume, "
                    "source) VALUES (?, ?, ?, ?, ?, ?, ?, 'test')",
                    [(symbol, b["date"], b["open"], b["high"], b["low"], b["close"],
                      b["volume"]) for b in self.bars])
            conn.commit()

            seen = []
            with mock.patch.object(signals, "evaluate",
                                   side_effect=lambda row: seen.append(row) or []):
                signals.propose(conn, symbols=("TESTCO",))

            expected = features.index_above_sma(
                self.bars, seen[0]["date"], rules_config.MOMENTUM_TREND_INDEX_SMA)
            self.assertIsNotNone(expected)
            self.assertIs(seen[0]["index_trend_up"], expected)
        finally:
            conn.close()
            os.unlink(path)

    def test_doctors_rule_check_passes_on_the_committed_config(self):
        rules_config.assert_consistent()

    def test_doctors_rule_check_names_a_rule_that_has_no_expectancy(self):
        with mock.patch.dict(signals.RULES, {"brand_new_rule": lambda f: None}):
            with self.assertRaisesRegex(RuntimeError, "brand_new_rule"):
                rules_config.assert_consistent()

    def test_doctors_rule_check_names_a_rule_that_has_no_enabled_flag(self):
        # signals.py runs an unlisted rule, so a forgotten flag goes live unjudged.
        with mock.patch.dict(signals.RULES, {"brand_new_rule": lambda f: None}), \
                mock.patch.dict(rules_config.RULE_EXPECTANCY, {"brand_new_rule": 0.0}):
            with self.assertRaisesRegex(RuntimeError, "RULE_ENABLED.*brand_new_rule"):
                rules_config.assert_consistent()


if __name__ == "__main__":
    unittest.main()
