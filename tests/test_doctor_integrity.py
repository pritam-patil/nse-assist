"""The blended-basis check must flag mixed stock bars, not the index beside them.

    python -m unittest discover -s tests -v

Once ensure_benchmark() refreshed the index forward (2026-10-09), every date where
its adjusted NIFTY50 bar sat next to raw bhavcopy stock bars read as "blended" —
95 dates by 2026-12-24, none of them a stock series mixing two bases. An alarm
that is always on is one nobody reads, which is how a real blend would get past.
"""

import os
import tempfile
import unittest
from unittest import mock

from src import doctor
from src.backtest import BENCHMARK_SYMBOL
from src.db import get_connection, init_db

DAY = "2026-08-03"


class BlendedBasisTestCase(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        conn = get_connection(self.path)
        init_db(conn)
        conn.close()

    def tearDown(self):
        os.unlink(self.path)

    def _store(self, *rows):
        conn = get_connection(self.path)
        conn.executemany(
            "INSERT INTO prices (symbol, date, open, high, low, close, volume, source) "
            "VALUES (?, ?, 100, 101, 99, 100, 1000, ?)", rows)
        conn.commit()
        conn.close()

    def _check(self):
        with mock.patch.object(doctor, "get_connection",
                               side_effect=lambda: get_connection(self.path)):
            return doctor.check_source_integrity()

    def test_the_index_beside_raw_stock_bars_is_not_a_blend(self):
        self._store(("RELIANCE", DAY, "bhavcopy"), (BENCHMARK_SYMBOL, DAY, "yfinance-adj"))
        self.assertIn("no blended dates", self._check())

    def test_two_stocks_on_different_bases_still_are(self):
        self._store(("RELIANCE", DAY, "bhavcopy"), ("INFY", DAY, "yfinance-adj"))
        with self.assertRaisesRegex(RuntimeError, "blend adjustment bases"):
            self._check()


if __name__ == "__main__":
    unittest.main()
