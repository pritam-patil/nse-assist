"""Splits and bonus issues, from NSE's corporate-actions feed, for the paper ledger.

A trade's stop, target and size are fixed on its signal date; the bars it is walked
against are raw. A 1:1 bonus halves the price overnight and would read as a stop-out.

NSE's feed because the alternatives are wrong for this: yfinance lists BOSCHLTD on
2026-12-23 as 5x and omits the 3:1 bonus of the same day (20x together), and the
bhavcopy's previous close is not adjusted on an ex-date.

Demergers carry no ratio, so they are reported and not handled.
"""

import re
import time
from datetime import date, datetime

from src import config, ingest

URL = "https://www.nseindia.com/api/corporates-corporateActions"
# The shared browser headers offer brotli, which requests cannot decode here.
HEADERS = {
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-actions",
    "Accept-Encoding": "gzip, deflate",
}

# "Bonus 3:1" is three new shares per one held. "Bonus Ncrps 4:1" hands out
# preference shares and leaves the equity price alone, hence no words in between.
_BONUS = re.compile(r"\bBonus\s+(\d+)\s*:\s*(\d+)", re.I)
_FACE_VALUE = re.compile(
    r"(?:Split|Sub-?Division|Consolidation).*?From\s+R[se]\.?\s*([\d.]+).*?To\s+R[se]\.?\s*([\d.]+)",
    re.I)
_PRICE_CHANGING = re.compile(r"split|sub-?division|consolidation|demerger|bonus(?!\s+ncrps)", re.I)


def parse_factor(subject):
    """Shares held after the action per share before, or None when it states no ratio."""
    factor = 1.0
    if bonus := _BONUS.search(subject):
        new, held = map(int, bonus.groups())
        factor *= 1 + new / held if held else 1
    if face := _FACE_VALUE.search(subject):
        old, new = map(float, face.groups())
        factor *= old / new if new else 1
    return factor if factor != 1 else None


def fetch(since, through, session=None):
    """Every equity action with an ex-date in [since, through], as (symbol, ex_date, subject)."""
    session = session or ingest.nse_session()
    params = {"index": "equities",
              "from_date": date.fromisoformat(since).strftime("%d-%m-%Y"),
              "to_date": date.fromisoformat(through).strftime("%d-%m-%Y")}
    error = None
    for attempt in range(ingest.MAX_RETRIES):
        if attempt:
            time.sleep(ingest.BACKOFF_BASE_SECONDS**attempt)
            session = ingest.nse_session()
        try:
            response = session.get(URL, params=params, headers=HEADERS,
                                   timeout=config.REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            # A set: the same action listed twice must not be applied twice.
            return {
                (row["symbol"],
                 datetime.strptime(row["exDate"], "%d-%b-%Y").date().isoformat(),
                 row["subject"])
                for row in response.json()
                if row["series"] == ingest.EQUITY_SERIES and row["exDate"] != "-"
            }
        except Exception as exc:  # NSE answers bots with HTML and a 200, so also bad JSON
            error = exc
    raise RuntimeError(f"NSE corporate actions unavailable: {error}")


def refresh(conn, symbols, since, through):
    """Store the factors for `symbols`. Does not commit; the caller owns that."""
    factors = {}
    for symbol, ex_date, subject in sorted(fetch(since, through)):
        if symbol not in symbols:
            continue
        factor = parse_factor(subject)
        if factor:
            # A split and a bonus can share an ex-date.
            factors[symbol, ex_date] = factors.get((symbol, ex_date), 1.0) * factor
            print(f"[actions] {symbol} {ex_date} x{factor:g}: {subject}")
        elif _PRICE_CHANGING.search(subject):
            print(f"[actions] {symbol} {ex_date} NOT HANDLED, check this trade by hand: {subject}")
    conn.executemany(
        "INSERT OR REPLACE INTO corporate_actions (symbol, ex_date, factor) VALUES (?, ?, ?)",
        [(symbol, ex_date, factor) for (symbol, ex_date), factor in factors.items()])


def factor_between(conn, symbol, after, through):
    """Combined factor of the actions with `after` < ex-date <= `through`; 1.0 for none."""
    combined = 1.0
    for (factor,) in conn.execute(
            "SELECT factor FROM corporate_actions WHERE symbol = ? AND ex_date > ? AND ex_date <= ?",
            (symbol, after, through)):
        combined *= factor
    return combined
