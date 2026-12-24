"""The forthcoming-dividends prober: parsing, probing, and the fallback order.

    python -m unittest discover -s tests -v

Network never happens here; the probe logic runs against scripted fake
sessions. The empty-body retry is the test that matters — NSE's failure mode
is a 200 that says nothing, and treating that as success would emit an empty
"nothing forthcoming" table that reads exactly like a quiet calendar.
"""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from data import events, fetch, liquidity_snapshot as liquidity, upcoming


class FakeResponse:
    def __init__(self, status=200, text="", payload=None):
        self.status_code = status
        self.ok = status < 400
        self._payload = payload
        self.text = text if payload is None else "x"

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Returns scripted responses in order; records how often it was asked."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class AmountTests(unittest.TestCase):
    def test_the_subject_line_variants_all_parse(self):
        cases = {
            "Dividend - Rs 14 Per Share": 14.0,
            "Interim Dividend - Rs.5.50 Per Share": 5.5,
            "Dividend - Re 0.50 Per Share": 0.5,
            "Special Dividend - ₹12 Per Share": 12.0,
            "Dividend - Rs 1.06 Per Share": 1.06,
        }
        for text, expected in cases.items():
            self.assertEqual(upcoming.parse_amount(text), expected, text)

    def test_no_rupee_amount_means_none_not_zero(self):
        self.assertIsNone(upcoming.parse_amount("Bonus 1:1"))
        self.assertIsNone(upcoming.parse_amount(None))

    def test_nse_dates_parse_and_garbage_does_not(self):
        self.assertEqual(upcoming.parse_nse_date("10-Aug-2026"),
                         pd.Timestamp("2026-08-10"))
        self.assertIsNone(upcoming.parse_nse_date("-"))
        self.assertIsNone(upcoming.parse_nse_date(None))


class ProbeTests(unittest.TestCase):
    def setUp(self):
        sleep = mock.patch.object(upcoming.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_an_empty_body_200_retries_and_can_recover(self):
        session = FakeSession([
            FakeResponse(status=200, text="   "),
            FakeResponse(status=200, payload=[{"symbol": "X"}]),
        ])
        outcome = upcoming.probe(session, "test", "http://x", {}, "http://r")
        self.assertEqual(outcome["rows"], [{"symbol": "X"}])
        self.assertIsNone(outcome["error"])
        self.assertEqual(session.calls, 2)

    def test_empty_bodies_every_time_are_a_failure_not_a_quiet_calendar(self):
        session = FakeSession([FakeResponse(text="")] * upcoming.PROBE_ATTEMPTS)
        outcome = upcoming.probe(session, "test", "http://x", {}, "http://r")
        self.assertIsNone(outcome["rows"])
        self.assertEqual(outcome["error"], "empty body")
        self.assertEqual(session.calls, upcoming.PROBE_ATTEMPTS)

    def test_a_403_gets_fresh_cookies_and_can_recover(self):
        """Nov 24, Dec 3 (twice), Dec 19: one runner refused, the next run fine."""
        refused = FakeSession([FakeResponse(status=403)])
        fresh = FakeSession([FakeResponse(payload=[{"symbol": "X"}])])
        with mock.patch.object(upcoming, "nse_session", return_value=fresh) as prime:
            outcome = upcoming.probe(refused, "test", "http://x", {}, "http://r")
        self.assertEqual(outcome["rows"], [{"symbol": "X"}])
        self.assertIsNone(outcome["error"])
        prime.assert_called_once()
        self.sleep.assert_called_once_with(upcoming.PROBE_BACKOFF_SECONDS)

    def test_a_403_that_persists_is_still_a_loud_failure(self):
        """Retrying must not turn a real block into silence."""
        with mock.patch.object(upcoming, "nse_session",
                               side_effect=lambda: FakeSession([FakeResponse(status=403)])):
            outcome = upcoming.probe(FakeSession([FakeResponse(status=403)]),
                                     "test", "http://x", {}, "http://r")
        self.assertIsNone(outcome["rows"])
        self.assertEqual((outcome["status"], outcome["error"]), (403, "HTTP 403"))

    def test_a_network_error_is_retried(self):
        session = FakeSession([upcoming.requests.Timeout("read timed out"),
                               FakeResponse(payload=[{"symbol": "X"}])])
        outcome = upcoming.probe(session, "test", "http://x", {}, "http://r")
        self.assertEqual(outcome["rows"], [{"symbol": "X"}])

    def test_a_cookie_prime_that_times_out_is_not_fatal(self):
        """Oct 1, Oct 9 (twice), Oct 31: the prime raised, and notify died with a
        traceback before the probe ever ran."""
        slow = FakeSession([upcoming.requests.Timeout("read timed out")])
        slow.headers = {}
        with mock.patch.object(upcoming.requests, "Session", return_value=slow):
            self.assertIs(upcoming.nse_session(), slow)

    def test_a_data_wrapped_payload_is_unwrapped(self):
        session = FakeSession([FakeResponse(payload={"data": [{"symbol": "Y"}]})])
        outcome = upcoming.probe(session, "test", "http://x", {}, "http://r")
        self.assertEqual(outcome["rows"], [{"symbol": "Y"}])


class NormalizationTests(unittest.TestCase):
    def test_only_dividend_subjects_become_rows(self):
        rows = upcoming.dividend_actions([
            {"symbol": "A", "subject": "Dividend - Rs 14 Per Share",
             "exDate": "10-Aug-2026", "recDate": "11-Aug-2026"},
            {"symbol": "B", "subject": "Bonus 1:1", "exDate": "12-Aug-2026"},
        ])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["symbol"], "A")
        self.assertEqual(row["amount"], 14.0)
        self.assertEqual(row["ex_date"], pd.Timestamp("2026-08-10"))
        self.assertEqual(row["record_date"], pd.Timestamp("2026-08-11"))
        # Corporate-actions rows carry no seq_id — the seen-ledger falls back.
        self.assertIsNone(row["seq_id"])

    def test_declarations_keep_one_latest_row_per_symbol_with_seq_id(self):
        rows = upcoming.dividend_declarations([
            {"symbol": "A", "desc": "Dividend", "attchmntText": "dividend of Rs 5",
             "an_dt": "08-Aug-2026 10:00:00", "seq_id": "111"},
            {"symbol": "A", "desc": "Record Date", "attchmntText": "dividend Rs 6",
             "an_dt": "09-Aug-2026 12:00:00", "seq_id": "222"},
            {"symbol": "B", "desc": "Board Meeting", "attchmntText": "results"},
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["amount"], 6.0)
        self.assertIsNone(rows[0]["ex_date"])
        self.assertEqual(rows[0]["source"], "announcements")
        # The latest filing's seq_id rides along as the seen-ledger key.
        self.assertEqual(rows[0]["seq_id"], "222")

    def test_seq_id_reaches_the_built_table(self):
        rows = [{"symbol": "GOODCO", "ex_date": pd.Timestamp("2026-09-15"),
                 "record_date": pd.NaT, "amount": 5.0, "seq_id": "999",
                 "source": "announcements"}]
        table = upcoming.build_table(rows, ["GOODCO"], {"GOODCO": (100.0, 5e7)},
                                     (1e6, 1e7))
        self.assertIn("seq_id", table.columns)
        self.assertEqual(table.iloc[0]["seq_id"], "999")


class TableTests(unittest.TestCase):
    ROWS = [
        {"symbol": "INUNIVERSE", "ex_date": pd.Timestamp("2026-08-12"),
         "record_date": pd.Timestamp("2026-08-12"), "amount": 5.0,
         "source": "corporate-actions"},
        {"symbol": "OUTSIDER", "ex_date": pd.Timestamp("2026-08-11"),
         "record_date": None, "amount": 2.0, "source": "corporate-actions"},
        {"symbol": "TBASYM", "ex_date": None, "record_date": None,
         "amount": None, "source": "announcements"},
    ]

    def test_the_table_is_universe_filtered_with_yield_and_liquidity(self):
        context = {"INUNIVERSE": (250.0, 5e7), "TBASYM": (100.0, 1e5)}
        table = upcoming.build_table(self.ROWS, ["INUNIVERSE", "TBASYM"],
                                     context, (1e6, 1e7))
        self.assertEqual(list(table["symbol"]), ["INUNIVERSE", "TBASYM"])
        first = table.iloc[0]
        self.assertAlmostEqual(first["est_yield_pct"], 2.0)   # 5 / 250
        self.assertEqual(first["liquidity"], "high")
        second = table.iloc[1]
        self.assertTrue(pd.isna(second["ex_date"]))           # TBA sorts last
        # The DataFrame stores a missing yield as NaN, not None.
        self.assertTrue(pd.isna(second["est_yield_pct"]))
        self.assertEqual(second["liquidity"], "low")

    def test_a_symbol_without_cache_context_is_flagged_unknown(self):
        table = upcoming.build_table(self.ROWS[:1], ["INUNIVERSE"], {}, (1e6, 1e7))
        self.assertEqual(table.iloc[0]["liquidity"], "unknown")
        self.assertTrue(pd.isna(table.iloc[0]["est_yield_pct"]))


class CacheContextTests(unittest.TestCase):
    """cache_context()'s two-tier lookup: live cache first, the committed
    liquidity snapshot for whatever the live cache can't answer — the bare
    CI runner's entire liquidity/yield picture depends on this fallback."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._cache = fetch.CACHE_DIR
        self._snapshot = liquidity.SNAPSHOT_PATH
        fetch.CACHE_DIR = self.tmp / "cache"
        liquidity.SNAPSHOT_PATH = self.tmp / "snapshot.csv"

    def tearDown(self):
        fetch.CACHE_DIR = self._cache
        liquidity.SNAPSHOT_PATH = self._snapshot
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cache_frame(self, close):
        return pd.DataFrame({
            "date": pd.to_datetime(["2026-08-01"]), "open": [close],
            "high": [close], "low": [close], "close": [close],
            "adj_close": [close], "volume": [1000], "dividend": [0.0],
            "split": [0.0],
        })

    def test_the_live_cache_wins_when_present(self):
        fetch.write_cache("HAVE", self._cache_frame(50.0))
        liquidity.write_snapshot(pd.DataFrame(
            {"symbol": ["HAVE"], "asof_date": ["2026-01-01"],
             "close": [999.0], "avg_turnover_60d": [1.0]}))
        context = upcoming.cache_context(["HAVE"])
        self.assertEqual(context["HAVE"][0], 50.0)   # live, not the snapshot

    def test_the_snapshot_recovers_a_symbol_the_live_cache_lacks(self):
        liquidity.write_snapshot(pd.DataFrame(
            {"symbol": ["SNAPONLY"], "asof_date": ["2026-01-01"],
             "close": [75.0], "avg_turnover_60d": [2e6]}))
        context = upcoming.cache_context(["SNAPONLY"])
        self.assertEqual(context["SNAPONLY"], (75.0, 2e6))

    def test_a_symbol_in_neither_source_is_simply_absent(self):
        context = upcoming.cache_context(["NOWHERE"])
        self.assertNotIn("NOWHERE", context)

    def test_a_bare_runner_shape_recovers_every_symbol_from_the_snapshot(self):
        # No live cache at all — the exact CI condition — and the snapshot
        # covers everything asked for.
        liquidity.write_snapshot(pd.DataFrame({
            "symbol": ["A", "B"], "asof_date": ["2026-01-01", "2026-01-01"],
            "close": [10.0, 20.0], "avg_turnover_60d": [1e6, 2e6],
        }))
        context = upcoming.cache_context(["A", "B"])
        self.assertEqual(set(context), {"A", "B"})


class AccessAssertionTests(unittest.TestCase):
    """The runner network gate: check_access and the --assert-access exit code."""

    def test_check_access_returns_the_announcements_outcome(self):
        outcome = {"name": "announcements", "status": 200, "rows": [{"x": 1}],
                   "error": None}
        with mock.patch.object(upcoming, "fetch_announcements",
                               return_value=outcome) as fetch, \
             mock.patch.object(upcoming, "nse_session", return_value="session"):
            self.assertIs(upcoming.check_access(), outcome)
        fetch.assert_called_once_with("session")

    def test_assert_access_exits_zero_when_reachable(self):
        outcome = {"name": "announcements", "status": 200,
                   "rows": [{"x": 1}], "error": None}
        with mock.patch.object(upcoming, "check_access", return_value=outcome):
            self.assertEqual(upcoming.main(["--assert-access"]), 0)

    def test_assert_access_exits_nonzero_when_unreachable(self):
        outcome = {"name": "announcements", "status": 200, "rows": None,
                   "error": "empty body"}
        with mock.patch.object(upcoming, "check_access", return_value=outcome):
            self.assertEqual(upcoming.main(["--assert-access"]), 1)


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._out = upcoming.OUT_PATH
        upcoming.OUT_PATH = self.tmp / "upcoming.parquet"

    def tearDown(self):
        upcoming.OUT_PATH = self._out
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, actions, announcements):
        with mock.patch.object(upcoming, "nse_session", return_value=None), \
             mock.patch.object(upcoming, "fetch_corporate_actions",
                               return_value=actions), \
             mock.patch.object(upcoming, "fetch_announcements",
                               return_value=announcements), \
             mock.patch.object(upcoming, "cache_context",
                               return_value={"A": (100.0, 5e7)}), \
             mock.patch.object(upcoming.events, "cached_symbols",
                               return_value=["A"]):
            return upcoming.run()

    def test_structured_actions_win_when_available(self):
        actions = {"name": "corporate-actions", "status": 200, "error": None,
                   "rows": [{"symbol": "A", "subject": "Dividend - Rs 4 Per Share",
                             "exDate": "12-Aug-2026", "recDate": "12-Aug-2026"}]}
        announcements = {"name": "announcements", "status": 200, "error": None,
                         "rows": [{"symbol": "A", "desc": "Dividend",
                                   "attchmntText": "dividend of Rs 9",
                                   "an_dt": "09-Aug-2026 10:00:00"}]}
        self.assertEqual(self._run(actions, announcements), 0)
        table = pd.read_parquet(upcoming.OUT_PATH)
        self.assertEqual(table.iloc[0]["source"], "corporate-actions")
        self.assertEqual(table.iloc[0]["amount"], 4.0)

    def test_announcements_carry_the_day_when_actions_fail(self):
        actions = {"name": "corporate-actions", "status": 200,
                   "error": "empty body", "rows": None}
        announcements = {"name": "announcements", "status": 200, "error": None,
                         "rows": [{"symbol": "A", "desc": "Dividend",
                                   "attchmntText": "dividend of Rs 9",
                                   "an_dt": "09-Aug-2026 10:00:00"}]}
        self.assertEqual(self._run(actions, announcements), 0)
        table = pd.read_parquet(upcoming.OUT_PATH)
        self.assertEqual(table.iloc[0]["source"], "announcements")

    def test_both_dead_is_a_loud_failure(self):
        dead = {"name": "x", "status": None, "error": "boom", "rows": None}
        self.assertEqual(self._run(dead, dict(dead, name="y")), 1)

    def test_an_empty_calendar_is_written_not_skipped(self):
        """2026-10-06/07: nothing forthcoming for the universe, so run() returned
        without writing, the gitignored file was absent on the runner, and the
        digest sent four FAILED alerts for a quiet week. The empty answer must
        also replace yesterday's file rather than leave it to be read as current."""
        pd.DataFrame({"symbol": ["STALE"]}).to_parquet(upcoming.OUT_PATH, index=False)
        actions = {"name": "corporate-actions", "status": 200, "error": None,
                   "rows": [{"symbol": "NOTOURS", "subject": "Dividend - Rs 4 Per Share",
                             "exDate": "12-Oct-2026", "recDate": "12-Oct-2026"}]}
        announcements = {"name": "announcements", "status": 200, "error": None,
                         "rows": []}
        self.assertEqual(self._run(actions, announcements), 0)
        table = pd.read_parquet(upcoming.OUT_PATH)
        self.assertTrue(table.empty)
        self.assertIn("ex_date", table.columns)


class BareRunnerRegressionTests(unittest.TestCase):
    """The exact failure from the 2026-08-09 notify run: a bare GitHub
    checkout has no price cache (data/cache/ is gitignored), so
    events.cached_symbols() is []. run() used to filter against that raw
    list, get an empty table for every fetch, and return 0 WITHOUT ever
    writing OUT_PATH — silently. notify.py then found no calendar snapshot
    and exited 1. This pins run() against a real, unmocked committed
    constituent list — the actual fallback data a runner has — with an
    empty cache, the actual runner condition."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._out = upcoming.OUT_PATH
        self._cache = fetch.CACHE_DIR
        self._snapshot = liquidity.SNAPSHOT_PATH
        upcoming.OUT_PATH = self.tmp / "upcoming.parquet"
        fetch.CACHE_DIR = self.tmp / "cache"   # exists, but nothing written to it
        # Isolated from the real committed data/liquidity_snapshot.csv by
        # default — this class reproduces "no price data anywhere" unless a
        # test explicitly restores the real path (see below).
        liquidity.SNAPSHOT_PATH = self.tmp / "no_such_snapshot.csv"

    def tearDown(self):
        upcoming.OUT_PATH = self._out
        fetch.CACHE_DIR = self._cache
        liquidity.SNAPSHOT_PATH = self._snapshot
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_with(self, actions, announcements=None):
        announcements = announcements or {"name": "announcements", "status": 200,
                                          "error": None, "rows": []}
        with mock.patch.object(upcoming, "nse_session", return_value=None), \
             mock.patch.object(upcoming, "fetch_corporate_actions",
                               return_value=actions), \
             mock.patch.object(upcoming, "fetch_announcements",
                               return_value=announcements):
            self.assertEqual(events.cached_symbols(), [])   # the runner shape
            self.assertEqual(upcoming.run(), 0)
        self.assertTrue(upcoming.OUT_PATH.exists(),
                        "OUT_PATH must be written even with an empty price "
                        "cache, or notify.py has nothing to read")
        return pd.read_parquet(upcoming.OUT_PATH)

    def test_a_real_universe_member_still_reaches_the_output_with_no_cache(self):
        actions = {"name": "corporate-actions", "status": 200, "error": None,
                  "rows": [{"symbol": "RELIANCE",
                            "subject": "Dividend - Rs 4 Per Share",
                            "exDate": "12-Aug-2026", "recDate": "12-Aug-2026"}]}
        table = self._run_with(actions)
        self.assertEqual(list(table["symbol"]), ["RELIANCE"])
        # No cache AND no snapshot (isolated in setUp) means no liquidity/
        # yield context at all — that is a real, separate degradation (rows
        # read "unknown"/unestimable downstream), not the crash this test
        # guards against.
        self.assertEqual(table.iloc[0]["liquidity"], "unknown")

    def test_the_committed_snapshot_supplies_real_liquidity_on_the_same_shape(self):
        # This is what an actual bare runner sees today: no price cache, but
        # the real committed data/liquidity_snapshot.csv checked out.
        liquidity.SNAPSHOT_PATH = self._snapshot   # the real, committed file
        actions = {"name": "corporate-actions", "status": 200, "error": None,
                  "rows": [{"symbol": "RELIANCE",
                            "subject": "Dividend - Rs 4 Per Share",
                            "exDate": "12-Aug-2026", "recDate": "12-Aug-2026"}]}
        table = self._run_with(actions)
        self.assertNotEqual(table.iloc[0]["liquidity"], "unknown")
        self.assertTrue(pd.notna(table.iloc[0]["est_yield_pct"]))


if __name__ == "__main__":
    unittest.main()
