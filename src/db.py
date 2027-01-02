"""SQLite helper for the nse-assist schema.

Five tables, one job each:

  prices        daily OHLCV bars, keyed (symbol, date) so re-ingesting a day is
                an upsert rather than a duplicate row
  signals       one row per rule firing, with the levels that were valid *at the
                time it fired* — never recomputed, so a backtest reads the same
                numbers the delivery message showed
  paper_trades  the ledger: what a signal actually did once taken
  fund_navs     AMFI NAVs, keyed (scheme_code, date), same upsert reasoning
  runs          stage-level audit trail written by src/runlog.py

Nothing here runs at import: init_db() is called once from main().
"""

import os
import sqlite3

from src.config import DB_PATH

# Composite primary key rather than a surrogate id: a bar is uniquely identified by
# its symbol and date, and INSERT OR REPLACE then makes re-ingest idempotent.
# `source` records which feed produced the bar so a feed swap is auditable.
_PRICES_SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume INTEGER,
    source TEXT,
    PRIMARY KEY (symbol, date)
)
"""

# entry/stop/target are stored, not derived, so that a signal reviewed weeks later
# shows the levels it was actually generated with even if the rule has since changed.
# status: 'new' -> 'taken' | 'skipped' | 'expired'.
_SIGNALS_SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    rule TEXT NOT NULL,
    direction TEXT NOT NULL,
    entry REAL,
    stop REAL,
    target REAL,
    size INTEGER,
    status TEXT DEFAULT 'proposed',
    created_at TEXT,
    -- Other rules that fired on the same symbol the same day. Multi-rule agreement
    -- is a testable conviction signal, so the losers of the dedupe are recorded
    -- rather than discarded — Burst 8 can ask whether agreement predicts anything.
    confirming_rules TEXT
)
"""

# Paper only. exit_reason is one of 'target', 'stop', 'time', 'manual' — kept as
# free text because a new exit rule should not require a migration.
_PAPER_TRADES_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER,
    entry_date TEXT,
    entry_price REAL,
    exit_date TEXT,
    exit_price REAL,
    exit_reason TEXT,
    pnl REAL,
    FOREIGN KEY (signal_id) REFERENCES signals (id)
)
"""

# Splits and bonuses, for symbols the paper ledger held or was about to enter. Stored
# because a trade outlives the night its split was fetched, and a later failed fetch
# must not forget it. `factor` is shares after per share before.
_CORPORATE_ACTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS corporate_actions (
    symbol TEXT NOT NULL,
    ex_date TEXT NOT NULL,
    factor REAL NOT NULL,
    PRIMARY KEY (symbol, ex_date)
)
"""

_FUND_NAVS_SCHEMA = """
CREATE TABLE IF NOT EXISTS fund_navs (
    scheme_code TEXT NOT NULL,
    date TEXT NOT NULL,
    nav REAL,
    PRIMARY KEY (scheme_code, date)
)
"""

# Point-in-time fund metrics, one row per scheme per as-of date. Cached rather than
# recomputed because a weekly digest would otherwise re-derive a year of rolling
# windows every time it runs, and the inputs for a past date never change.
_FUND_METRICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS fund_metrics (
    scheme_code TEXT NOT NULL,
    date TEXT NOT NULL,
    return_1m REAL,
    return_3m REAL,
    return_6m REAL,
    return_1y REAL,
    return_annualized REAL,
    vol_3m REAL,
    vol_1y REAL,
    max_drawdown_1y REAL,
    worst_month_1y REAL,
    consistency_3m REAL,
    observations INTEGER,
    obs_per_year INTEGER,
    computed_at TEXT,
    PRIMARY KEY (scheme_code, date)
)
"""

# OBSERVATIONAL ONLY. Nothing reads this table to make a decision — not sizing,
# not filtering, not ordering. It exists to accumulate the evidence that would be
# needed to decide whether it should ever be read for a decision, and until that
# evidence exists it is a diary.
#
# headlines_json stores what was actually seen at fetch time because free news
# sources do not serve history: a query for today, run next month, returns next
# month's index. The point-in-time record can only be built forward, which is why
# this runs every evening rather than being backfilled when someone wants it.
#
# fetched_at is the fetch timestamp, not the trading date. They differ whenever a
# run is late or replayed, and the difference is exactly what tells you whether a
# score could have been known before the fill.
_NEWS_SENTIMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS news_sentiment (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER,
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    score REAL,
    rationale TEXT,
    headlines_json TEXT,
    headline_count INTEGER,
    provider TEXT,
    model TEXT,
    fetched_at TEXT,
    FOREIGN KEY (signal_id) REFERENCES signals (id)
)
"""

# Small key/value scratch space that has to outlive an ephemeral runner. Currently
# one key: the Telegram getUpdates offset. It lives in the committed database
# rather than a file because "which updates have already been handled" is state
# whose loss re-processes commands, and the database is the only thing every
# workflow already pushes back.
_APP_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT
)
"""

# Written by every stage start/ok/fail. Survives ephemeral CI runners because the
# DB is committed back after each scheduled run.
_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    date TEXT,
    stage TEXT,
    status TEXT,
    detail TEXT
)
"""

# Signals are almost always read "what fired today" or "everything still open",
# and paper trades are read by signal. Both are full scans without these.
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_signals_date ON signals (date)",
    "CREATE INDEX IF NOT EXISTS idx_signals_status ON signals (status)",
    # UNIQUE, not just indexed: one signal can produce at most one paper trade, and
    # the database is what enforces it. Re-running the evening chain must not open a
    # second position because a Python guard was skipped or raced.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_paper_trades_signal ON paper_trades (signal_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_date ON runs (date)",
    # UNIQUE: one score per signal. A re-run of the evening chain must re-use the
    # score fetched the first time rather than paying for a second LLM call and
    # overwriting a point-in-time record with a later view of the news.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_news_sentiment_signal ON news_sentiment (signal_id)",
)

TABLES = ("prices", "signals", "paper_trades", "corporate_actions", "fund_navs", "fund_metrics",
          "news_sentiment", "app_state", "runs")


def get_connection(db_path=None):
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_column(conn, table, column, definition):
    """Adds a column to an existing table if it is missing.

    The database is committed and long-lived, so a schema addition has to migrate
    what is already there rather than only shaping new files.
    """
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db(conn=None, db_path=None):
    owns_conn = conn is None
    conn = conn or get_connection(db_path)
    try:
        conn.execute(_PRICES_SCHEMA)
        conn.execute(_SIGNALS_SCHEMA)
        conn.execute(_PAPER_TRADES_SCHEMA)
        conn.execute(_CORPORATE_ACTIONS_SCHEMA)
        conn.execute(_FUND_NAVS_SCHEMA)
        conn.execute(_FUND_METRICS_SCHEMA)
        conn.execute(_NEWS_SENTIMENT_SCHEMA)
        conn.execute(_APP_STATE_SCHEMA)
        conn.execute(_RUNS_SCHEMA)
        _ensure_column(conn, "signals", "confirming_rules", "TEXT")
        # Paper trades grew to mirror what the backtest records per trade, so the
        # two can be compared field by field rather than only in aggregate.
        _ensure_column(conn, "paper_trades", "status", "TEXT DEFAULT 'open'")
        _ensure_column(conn, "paper_trades", "gross_pnl", "REAL")
        _ensure_column(conn, "paper_trades", "costs", "REAL")
        _ensure_column(conn, "paper_trades", "held_bars", "INTEGER")
        for statement in _INDEXES:
            conn.execute(statement)
        conn.commit()
    finally:
        if owns_conn:
            conn.close()


def get_state(conn, key, default=None):
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_state(conn, key, value):
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def table_counts(conn=None, db_path=None):
    """Row count per table, in TABLES order. Used by the doctor stage."""
    owns_conn = conn is None
    conn = conn or get_connection(db_path)
    try:
        init_db(conn)
        return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES}
    finally:
        if owns_conn:
            conn.close()
