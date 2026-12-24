"""The paper ledger must fill exactly as the backtest does, and be safe to re-run.

    python -m unittest discover -s tests -v

The load-bearing test is test_journal_matches_backtest_trade_for_trade. Everything
else in this project is measured against the backtest, so if the live ledger fills
differently the comparison is not merely noisy — it is meaningless, and it looks
fine while being meaningless. That failure has already happened once: journal.py
used to hold positions for 20 sessions against the backtest's 10.
"""

import os
import tempfile
import unittest
from unittest import mock

from src import backtest, corporate_actions, journal
from src.db import get_connection, get_state, init_db, set_state

SYMBOL = "TESTCO"


def bar(day, open_, high, low, close):
    return (SYMBOL, day, open_, high, low, close, 100_000, "test")


class SharedFillLogicTestCase(unittest.TestCase):
    """The journal must not own a second definition of a fill."""

    def test_journal_uses_the_backtest_function_object(self):
        self.assertIs(journal.backtest.resolve_exit, backtest.resolve_exit)

    def test_hold_limits_are_the_same_number(self):
        """They were 20 and 10 once. Nothing failed; the ledger just measured a
        different strategy than the one being validated."""
        self.assertEqual(journal.MAX_HOLD_BARS, backtest.MAX_HOLD_BARS)


class LedgerTestCase(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.conn = get_connection(self.path)
        init_db(self.conn)
        # No test here may reach NSE.
        patcher = mock.patch.object(corporate_actions, "fetch", return_value=set())
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.path)

    def _prices(self, bars):
        self.conn.executemany(
            "INSERT OR REPLACE INTO prices "
            "(symbol, date, open, high, low, close, volume, source) VALUES (?,?,?,?,?,?,?,?)",
            bars)
        self.conn.commit()

    def _signal(self, day, entry=100.0, stop=95.0, target=110.0, size=10,
                rule="momentum_continuation"):
        cursor = self.conn.execute(
            "INSERT INTO signals (date, symbol, rule, direction, entry, stop, target, "
            "size, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (day, SYMBOL, rule, "long", entry, stop, target, size,
             journal.STATUS_PROPOSED, "x"))
        self.conn.commit()
        return cursor.lastrowid

    # --- the comparison the whole project rests on ---

    def test_journal_matches_backtest_trade_for_trade(self):
        """Walk a position day by day and run it in one pass: identical outcome.

        Same entry price, same exit price, same reason, same P&L. If these diverge,
        every live-versus-backtest number in the system is comparing two different
        strategies.
        """
        bars = [
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),   # signal evening
            bar("2026-01-02", 100.5, 102.0, 99.5, 101.0),   # fill at open
            bar("2026-01-05", 101.0, 103.0, 100.0, 102.0),
            bar("2026-01-06", 102.0, 111.0, 101.0, 109.0),  # target
        ]
        self._prices(bars)
        self._signal("2026-01-01")

        for day in ("2026-01-02", "2026-01-05", "2026-01-06"):
            journal.walk_open(self.conn, day)
            journal.fill_proposed(self.conn, day)
            journal.walk_open(self.conn, day)

        live = self.conn.execute(
            "SELECT entry_price, exit_price, exit_reason, pnl, held_bars, gross_pnl, costs "
            "FROM paper_trades").fetchone()

        as_bars = [{"date": b[1], "open": b[2], "high": b[3], "low": b[4], "close": b[5]}
                   for b in bars]
        simulated, _ = backtest.simulate_position(
            as_bars, 0,
            {"symbol": SYMBOL, "rule": "momentum_continuation",
             "entry": 100.0, "stop": 95.0, "target": 110.0, "size": 10})

        self.assertEqual(live["entry_price"], simulated["entry_price"])
        self.assertEqual(live["exit_price"], simulated["exit_price"])
        self.assertEqual(live["exit_reason"], simulated["exit_reason"])
        self.assertAlmostEqual(live["pnl"], simulated["pnl"], places=2)
        self.assertAlmostEqual(live["costs"], simulated["costs"], places=2)
        self.assertEqual(live["held_bars"], simulated["held_bars"])

    def test_gap_through_the_stop_fills_at_the_open_here_too(self):
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 100.5, 102.0, 99.5, 101.0),
            bar("2026-01-05", 90.0, 91.0, 88.0, 89.0),      # gaps under the stop
        ])
        self._signal("2026-01-01")
        journal.fill_proposed(self.conn, "2026-01-02")
        journal.walk_open(self.conn, "2026-01-05")
        row = self.conn.execute("SELECT exit_price, exit_reason FROM paper_trades").fetchone()
        self.assertEqual(row["exit_reason"], "stop")
        self.assertEqual(row["exit_price"], 90.0, "must fill at the open, not the stop")

    def test_a_day_containing_both_levels_is_a_stop(self):
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 100.5, 112.0, 94.0, 105.0),
        ])
        self._signal("2026-01-01")
        journal.fill_proposed(self.conn, "2026-01-02")
        journal.walk_open(self.conn, "2026-01-02")
        row = self.conn.execute("SELECT exit_reason, pnl FROM paper_trades").fetchone()
        self.assertEqual(row["exit_reason"], "stop")
        self.assertLess(row["pnl"], 0)

    # --- entry ---

    def test_entry_is_todays_actual_open(self):
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 103.0, 104.0, 102.0, 103.5),
        ])
        self._signal("2026-01-01", entry=100.0)
        journal.fill_proposed(self.conn, "2026-01-02")
        row = self.conn.execute("SELECT entry_price, status FROM paper_trades").fetchone()
        self.assertEqual(row["entry_price"], 103.0)
        self.assertEqual(row["status"], journal.TRADE_OPEN)

    def test_a_signal_written_tonight_does_not_fill_tonight(self):
        self._prices([bar("2026-01-02", 100.0, 101.0, 99.0, 100.0)])
        self._signal("2026-01-02")
        filled, _ = journal.fill_proposed(self.conn, "2026-01-02")
        self.assertEqual(filled, [])

    def test_an_open_past_the_stop_is_not_entered(self):
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 90.0, 92.0, 89.0, 91.0),
        ])
        self._signal("2026-01-01")
        filled, skipped = journal.fill_proposed(self.conn, "2026-01-02")
        self.assertEqual(filled, [])
        self.assertIn("gapped past the stop", skipped[0][1])

    def test_a_stale_proposal_expires(self):
        days = ["2026-01-01", "2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07"]
        self._prices([bar(d, 100.0, 101.0, 99.0, 100.0) for d in days])
        self._signal("2026-01-01")
        journal.fill_proposed(self.conn, days[-1])
        status = self.conn.execute("SELECT status FROM signals").fetchone()["status"]
        self.assertEqual(status, journal.STATUS_EXPIRED)

    # --- idempotency ---

    def test_refilling_does_not_open_a_second_position(self):
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 100.5, 102.0, 99.5, 101.0),
        ])
        self._signal("2026-01-01")
        for _ in range(3):
            journal.fill_proposed(self.conn, "2026-01-02")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0], 1)

    def test_rewalking_does_not_book_pnl_twice(self):
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 100.5, 102.0, 99.5, 101.0),
            bar("2026-01-05", 101.0, 112.0, 100.0, 111.0),
        ])
        self._signal("2026-01-01")
        journal.fill_proposed(self.conn, "2026-01-02")
        first, _ = journal.walk_open(self.conn, "2026-01-05")
        again, _ = journal.walk_open(self.conn, "2026-01-05")
        self.assertEqual(len(first), 1)
        self.assertEqual(again, [], "a closed trade must not be walked again")
        total = self.conn.execute("SELECT SUM(pnl) FROM paper_trades").fetchone()[0]
        self.assertAlmostEqual(total, first[0][3], places=2)

    def test_the_unique_index_is_the_guard_not_the_python(self):
        """Enforced by the database, so a raced or skipped guard cannot duplicate."""
        self._prices([bar("2026-01-02", 100.0, 101.0, 99.0, 100.0)])
        signal_id = self._signal("2026-01-01")
        self.conn.execute(
            "INSERT INTO paper_trades (signal_id, entry_date, entry_price, status) "
            "VALUES (?,?,?,?)", (signal_id, "2026-01-02", 100.0, journal.TRADE_OPEN))
        self.conn.commit()
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO paper_trades (signal_id, entry_date, entry_price, status) "
                "VALUES (?,?,?,?)", (signal_id, "2026-01-02", 100.0, journal.TRADE_OPEN))

    # --- splits and bonuses ---

    BONUS = {(SYMBOL, "2026-01-05", "Bonus 1:1")}

    def _held_through_a_bonus(self, last=(51.0, 51.5, 50.0, 51.0)):
        """Signal on the 1st, filled at 100 on the 2nd, halved by a 1:1 bonus on the 5th."""
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 100.0, 102.0, 99.0, 101.0),
            bar("2026-01-05", *last),
        ])
        self._signal("2026-01-01")
        self._watermark("2026-01-01")

    def _trade(self):
        return self.conn.execute("SELECT * FROM paper_trades").fetchone()

    def test_a_bonus_is_not_a_stop_out(self):
        self._held_through_a_bonus()
        self.fetch.return_value = self.BONUS
        journal.catch_up(self.conn, symbols=(SYMBOL,))
        self.assertEqual(self._trade()["status"], "open")

    def test_an_exit_after_a_bonus_books_the_real_pnl(self):
        """Target 110 is 55 after the bonus. 10 shares became 20, so +100 either way."""
        self._held_through_a_bonus(last=(51.0, 56.0, 50.0, 55.5))
        self.fetch.return_value = self.BONUS
        journal.catch_up(self.conn, symbols=(SYMBOL,))
        trade = self._trade()
        self.assertEqual(trade["exit_reason"], "target")
        self.assertEqual(trade["gross_pnl"], 100.0)

    def test_a_proposal_fills_across_a_bonus(self):
        self._prices([
            bar("2026-01-02", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-05", 50.5, 51.0, 50.0, 50.5),
        ])
        self._signal("2026-01-02")
        self._watermark("2026-01-02")
        self.fetch.return_value = self.BONUS
        journal.catch_up(self.conn, symbols=(SYMBOL,))
        self.assertEqual(self._trade()["entry_price"], 101.0)

    def test_a_split_sized_gap_is_not_walked_while_nse_is_unreachable(self):
        self._held_through_a_bonus()
        self.fetch.side_effect = RuntimeError("NSE down")
        with self.assertRaisesRegex(RuntimeError, "TESTCO 2026-01-05 -50%"):
            journal.catch_up(self.conn, symbols=(SYMBOL,))
        self.assertEqual(get_state(self.conn, journal.SESSION_KEY), "2026-01-01")

        self.fetch.side_effect, self.fetch.return_value = None, self.BONUS
        journal.catch_up(self.conn, symbols=(SYMBOL,))
        self.assertEqual(self._trade()["status"], "open")

    def test_an_ordinary_session_is_walked_while_nse_is_unreachable(self):
        self._held_through_a_bonus(last=(100.0, 101.0, 94.0, 95.0))
        self.fetch.side_effect = RuntimeError("NSE down")
        journal.catch_up(self.conn, symbols=(SYMBOL,))
        self.assertEqual(self._trade()["exit_reason"], "stop")

    def test_a_stored_bonus_survives_a_later_failed_fetch(self):
        self._held_through_a_bonus()
        self.fetch.return_value = self.BONUS
        journal.catch_up(self.conn, symbols=(SYMBOL,))
        self._prices([bar("2026-01-06", 51.0, 51.5, 50.0, 51.0)])
        self.fetch.side_effect = RuntimeError("NSE down")
        journal.catch_up(self.conn, symbols=(SYMBOL,))
        self.assertEqual(self._trade()["status"], "open")

    def test_a_split_and_a_bonus_on_one_day_multiply(self):
        """BOSCHLTD, 2026-12-23."""
        self.fetch.return_value = {
            (SYMBOL, "2026-12-23", "Bonus 3:1"),
            (SYMBOL, "2026-12-23", "Face Value Split (Sub-Division) - From Rs 10/- Per Share "
                                   "To Rs 2/- Per Share")}
        corporate_actions.refresh(self.conn, {SYMBOL}, "2026-12-22", "2026-12-23")
        between = corporate_actions.factor_between
        self.assertEqual(between(self.conn, SYMBOL, "2026-12-22", "2026-12-23"), 20.0)
        self.assertEqual(between(self.conn, SYMBOL, "2026-12-23", "2026-12-24"), 1.0)

    def test_factors_are_read_from_nses_wording(self):
        for subject, factor in (
            ("Bonus 1:2", 1.5),
            ("Face Value Split (Sub-Division) - From Rs 5/- Per Share To Re 1/- Per Share", 5.0),
            ("Face Value Split (Sub-Division) - From Rs10/- Per Share To Rs 2/- Per Share", 5.0),
            ("Consolidation Of Equity Shares From Re 1 Per Share To Rs 10 Per Share", 0.1),
            ("Scheme Of Arrangement - Bonus Ncrps 4:1", None),
            ("Demerger", None),
            ("Dividend - Rs 5 Per Share", None),
        ):
            with self.subTest(subject):
                self.assertEqual(corporate_actions.parse_factor(subject), factor)

    # --- sessions, not the clock ---

    def _watermark(self, day):
        set_state(self.conn, journal.SESSION_KEY, day)
        self.conn.commit()

    def test_a_session_the_evening_run_skipped_is_walked_on_the_next(self):
        """2026-08-28, replayed. Both Friday slots landed on Saturday IST, the
        calendar gate skipped them, and Monday's run walked only Monday: Thursday's
        proposal filled at Monday's open and Friday's bar was never looked at.
        Catch-up fills at Friday's open and books Friday's stop on Friday."""
        self._prices([
            bar("2026-08-27", 100.0, 101.0, 99.0, 100.0),   # Thursday: signal evening
            bar("2026-08-28", 101.0, 102.0, 94.0, 95.5),    # Friday: fill, then the stop
            bar("2026-08-31", 97.0, 99.0, 96.0, 98.0),      # Monday
        ])
        self._signal("2026-08-27")
        self._watermark("2026-08-27")

        days, _, _ = journal.catch_up(self.conn, symbols=(SYMBOL,))

        self.assertEqual(days, ["2026-08-28", "2026-08-31"])
        row = self.conn.execute(
            "SELECT entry_date, entry_price, exit_date, exit_reason FROM paper_trades"
        ).fetchone()
        self.assertEqual(row["entry_date"], "2026-08-28")
        self.assertEqual(row["entry_price"], 101.0, "Friday's open, not Monday's")
        self.assertEqual(row["exit_date"], "2026-08-28")
        self.assertEqual(row["exit_reason"], "stop")
        self.assertEqual(get_state(self.conn, journal.SESSION_KEY), "2026-08-31")

    def test_with_no_watermark_only_the_newest_session_is_pending(self):
        """The first run after deploy must behave like the version it replaces,
        not replay the whole price history into the ledger."""
        self._prices([bar(d, 100.0, 101.0, 99.0, 100.0)
                      for d in ("2026-01-01", "2026-01-02", "2026-01-05")])
        self.assertEqual(journal.pending_sessions(self.conn, (SYMBOL,)), ["2026-01-05"])

    def test_a_second_run_finds_nothing_pending(self):
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 100.5, 102.0, 99.5, 101.0),
        ])
        self._signal("2026-01-01")
        self._watermark("2026-01-01")
        first, _, _ = journal.catch_up(self.conn, symbols=(SYMBOL,))
        again, _, _ = journal.catch_up(self.conn, symbols=(SYMBOL,))
        self.assertEqual(first, ["2026-01-02"])
        self.assertEqual(again, [])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0], 1)

    def test_walking_an_old_session_by_hand_never_rewinds_the_watermark(self):
        self._prices([bar(d, 100.0, 101.0, 99.0, 100.0)
                      for d in ("2026-01-01", "2026-01-02", "2026-01-05")])
        self._watermark("2026-01-05")
        journal.walk_session(self.conn, "2026-01-02")
        self.assertEqual(get_state(self.conn, journal.SESSION_KEY), "2026-01-05")

    def test_a_dry_run_does_not_move_the_watermark(self):
        self._prices([bar(d, 100.0, 101.0, 99.0, 100.0)
                      for d in ("2026-01-01", "2026-01-02")])
        self._watermark("2026-01-01")
        journal.catch_up(self.conn, symbols=(SYMBOL,), dry_run=True)
        self.assertEqual(get_state(self.conn, journal.SESSION_KEY), "2026-01-01")

    # --- costs and reporting ---

    def test_pnl_is_net_of_the_same_costs_module(self):
        from src import costs
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 100.0, 102.0, 99.5, 101.0),
            bar("2026-01-05", 101.0, 112.0, 100.0, 111.0),
        ])
        self._signal("2026-01-01")
        journal.fill_proposed(self.conn, "2026-01-02")
        journal.walk_open(self.conn, "2026-01-05")
        row = self.conn.execute(
            "SELECT entry_price, exit_price, gross_pnl, costs, pnl FROM paper_trades").fetchone()
        expected = costs.round_trip(row["entry_price"], row["exit_price"], 10)["total"]
        self.assertAlmostEqual(row["costs"], expected, places=2)
        self.assertAlmostEqual(row["pnl"], row["gross_pnl"] - row["costs"], places=2)

    def test_report_runs_on_an_empty_ledger(self):
        """An empty ledger must not divide by zero on the way to saying so.

        The connection is passed explicitly: without it report() opens the real
        output/nse.db, and this test only passed while the production ledger
        happened to be empty — it failed the morning the first live trade closed.
        """
        result = journal.report(conn=self.conn)
        self.assertEqual(result["summary"]["closed"], 0)

    def test_per_rule_live_groups_by_the_originating_rule(self):
        self._prices([
            bar("2026-01-01", 100.0, 101.0, 99.0, 100.0),
            bar("2026-01-02", 100.0, 102.0, 99.5, 101.0),
            bar("2026-01-05", 101.0, 112.0, 100.0, 111.0),
        ])
        self._signal("2026-01-01", rule="volume_breakout")
        journal.fill_proposed(self.conn, "2026-01-02")
        journal.walk_open(self.conn, "2026-01-05")
        per_rule = journal.per_rule_live(self.conn)
        self.assertIn("volume_breakout", per_rule)
        self.assertEqual(per_rule["volume_breakout"]["trades"], 1)
        self.assertEqual(per_rule["volume_breakout"]["hit_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
