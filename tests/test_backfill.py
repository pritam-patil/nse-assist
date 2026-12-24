"""Re-adjusting after a split must reach the sessions yfinance does not have.

    python -m unittest discover -s tests -v

Those sessions were filled from bhavcopy at the ratio of the day. After TECHM's 1:1
bonus (2026-11-30) and BOSCHLTD's 20x split-plus-bonus (2026-12-23), backfill fixed
every bar except the gap ones, leaving +99% and +1,900% spikes that neither doctor
check could see.
"""

import os
import tempfile
import unittest
from unittest import mock

from src import backfill, doctor, ingest, verify_data
from src.db import get_connection, init_db

BEFORE, GAP, AFTER = "2026-01-30", "2026-02-01", "2026-02-02"
SYMBOL = "TECHM"


def bar(day, close):
    return {"date": day, "open": close, "high": close + 1, "low": close - 1,
            "close": close, "volume": 1000}


class PriceDbTestCase(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.addCleanup(os.unlink, self.path)
        self.conn = get_connection(self.path)
        self.addCleanup(self.conn.close)
        init_db(self.conn)

    def _store(self, *bars):
        ingest.store_bars(self.conn, [(SYMBOL, bar(d, c), source) for d, c, source in bars])

    def _closes(self):
        return {r["date"]: r["close"] for r in self.conn.execute(
            "SELECT date, close FROM prices WHERE symbol = ?", (SYMBOL,))}


class RebuildGapBarsTestCase(PriceDbTestCase):
    """A 1:1 bonus since the gap was filled: raw 1680 is now 840 adjusted."""

    def setUp(self):
        super().setUp()
        self._store((BEFORE, 1690.0, "yfinance-adj"), (GAP, 1680.0, "bhavcopy-adj"),
                    (AFTER, 1660.0, "yfinance-adj"))

    def _run(self, raw, **kwargs):
        def fetch_bhavcopy(day, session=None):
            if isinstance(raw, Exception):
                raise raw
            return {SYMBOL: bar(day.isoformat(), raw[day.isoformat()])}

        fresh = {SYMBOL: [bar(BEFORE, 845.0), bar(AFTER, 830.0)]}
        with mock.patch.object(backfill, "get_connection",
                               side_effect=lambda: get_connection(self.path)), \
                mock.patch.object(backfill, "fetch_adjusted", return_value=fresh), \
                mock.patch.object(backfill, "nse_session"), \
                mock.patch.object(ingest, "fetch_bhavcopy", side_effect=fetch_bhavcopy), \
                mock.patch("time.sleep"):
            return backfill.run(symbols=(SYMBOL,), **kwargs)

    def test_the_gap_bar_moves_to_the_new_scale_with_its_neighbours(self):
        self._run({GAP: 1680.0, AFTER: 1660.0})
        self.assertEqual(self._closes(), {BEFORE: 845.0, GAP: 840.0, AFTER: 830.0})
        self.assertEqual(verify_data.unreviewed_jumps(self.conn, (SYMBOL,)), [])

    def test_a_gap_that_cannot_be_rebuilt_fails_loudly_and_keeps_its_bar(self):
        with self.assertRaisesRegex(RuntimeError, f"still on the old adjustment.*{GAP}"):
            self._run(RuntimeError("HTTP 403"))
        self.assertEqual(self._closes(), {BEFORE: 845.0, GAP: 1680.0, AFTER: 830.0})

    def test_a_dry_run_touches_nothing(self):
        before = self._closes()
        self._run({GAP: 1680.0, AFTER: 1660.0}, dry_run=True)
        self.assertEqual(self._closes(), before)


class UnreviewedJumpTestCase(PriceDbTestCase):
    def _jumps(self):
        return [(s, d) for s, d, _ in verify_data.unreviewed_jumps(self.conn, (SYMBOL,))]

    def test_a_spike_between_two_labels_of_one_basis_is_reported(self):
        self._store((BEFORE, 845.0, "yfinance-adj"), (GAP, 1680.0, "bhavcopy-adj"),
                    (AFTER, 830.0, "yfinance-adj"))
        self.assertEqual(self._jumps(), [(SYMBOL, GAP), (SYMBOL, AFTER)])

    def test_a_jump_across_bases_is_left_to_the_integrity_check(self):
        self._store((BEFORE, 845.0, "yfinance-adj"), (AFTER, 1660.0, "bhavcopy"))
        self.assertEqual(self._jumps(), [])
        with mock.patch.object(doctor, "get_connection",
                               side_effect=lambda: get_connection(self.path)):
            with self.assertRaisesRegex(RuntimeError, "source seam"):
                doctor.check_source_integrity()


if __name__ == "__main__":
    unittest.main()
