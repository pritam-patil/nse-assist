# Test plan — momentum with a market-trend filter

*Pre-registration, written 2026-12-24 before any code or result exists. Commit
this file on its own, before the implementation: the commit timestamp is the
proof that the rule and the pass criteria came first. Nothing below may be
edited after the run except the Result section at the end.*

## The hypothesis

`momentum_continuation` loses out-of-sample (−257.2 per trade over 274 trades,
positive in 0 of 3 judged windows; live paper −141 over 55 trades). Published
momentum research reports that the effect fails mainly in falling markets.
**Hypothesis: taking the same signals only while NIFTY 50 is in an uptrend turns
the rule's out-of-sample expectancy positive and beats the index.**

The idea comes from outside this repo's data. Our own losing stretch
(Aug–Oct 2026, NIFTY −10%) is consistent with it, which is exactly why that
stretch is excluded from the verdict below.

## The rule, exactly

`momentum_trend_filtered` fires on a symbol and date **if and only if**:

1. `momentum_continuation` fires on that symbol and date, unchanged (same
   thresholds, same levels, same sizing), **and**
2. the NIFTY 50 close on the signal date is **strictly above** the simple
   average of the 200 NIFTY 50 closes ending on and including that date.

- Point in time: only index closes up to the signal date's close are used, so
  it's known on the evening the signal is written; the fill stays the next open.
- No index bar on the signal date: use the latest index bar before it.
- Fewer than 200 index closes available: the rule does not fire (fail closed).
- **One setting, not swept.** 200 sessions is fixed. No 100/150-day, no EMA, no
  other index, no slope condition — sweeping them would be fitting the filter.

## How it is run

- **Harness:** `--stage walkforward`, unchanged (12-month in-sample, 6-month
  out-of-sample, 6-month step, 3×3 scale × ratio grid, plateau selection, costs
  and slippage included). Without `--apply`.
- **Control and treatment in one run.** The filtered rule is added as a fourth
  rule (disabled in `RULE_ENABLED`), so it is judged on the identical folds,
  bars and costs as the unfiltered rule.
- **Span: through 2026-07-31**, the same span as the original verdict and before
  the live test began. Run against a copy of `output/nse.db` with every
  `prices` row after 2026-07-31 deleted (index included); record the source
  commit hash in the Result section.
- **Data first.** `--stage verify-data` and `--stage doctor` must show no
  blended-adjustment dates and no unreviewed discontinuities inside
  2022-06-23 → 2026-07-31. Fix or document any before running.
- **Control check.** The unfiltered rule must come out DISABLE with negative
  out-of-sample expectancy. If it differs from −257.2, record why; if its verdict
  flips, stop — the harness or the data changed, and nothing else can be read.

## Pass criteria (all must hold)

1. **≥ 30 out-of-sample trades** (`MIN_TRADES_FOR_EVIDENCE`).
2. **Out-of-sample expectancy positive after costs in a majority of ALL folds.**
   Stricter than the harness on purpose: the harness takes the majority over
   *judged* folds only, and a fold where in-sample tuning found no profitable
   cell is not judged. A filter that thins the trades could otherwise "win" 1 of
   1 judged folds while 3 sit unjudged. Here an unjudged fold counts as not
   positive.
3. **Combined out-of-sample return beats NIFTY buy-and-hold** over the same
   span, as the harness computes it.

The harness's own verdict is reported beside this one. Both must say SURVIVES.

## What each outcome means

- **Pass** → end the current momentum pipeline test, then enable
  `momentum_trend_filtered` **on paper only**, judged by the frozen evaluation
  gate with its thresholds unchanged (6 weeks and 30 closed trades, at least).
  No real money follows from a backtest pass.
- **Fail or insufficient evidence** → the momentum family is retired. No
  follow-up runs with other lengths, indices or trend definitions. The result
  goes into RESULTS.md beside the others, and the rule stays in the code,
  disabled, as the record of what was tried.

## Reported, not judged

These are descriptive only, because the period was already seen:

- Out-of-sample trade counts, hit rate against break-even, and expectancy per
  fold, both arms.
- Share of sessions the filter was on.
- The filtered rule replayed over the live window (2026-08-04 → 2026-12-23)
  next to the actual paper record.

## Known limits

- **Survivorship.** The universe is the NIFTY 100 list as of 2026-08-02,
  applied backwards. It flatters both arms equally, so the comparison holds,
  but absolute numbers are optimistic. Treat a marginal pass with suspicion.
- **Short history.** Prices start 2022-06-23, so there are only about four folds.
  The 200-day average is defined from about 2023-04, before the first firing
  (2023-07).

## Implementation touch points

- `src/features.py`: index trend as of a date, from `NIFTY50` bars, point in time.
- `src/signals.py`: `rule_momentum_trend_filtered`, registered in `RULES`.
- `src/rules_config.py`: the 200-day constant; the new rule disabled, with
  placeholder expectancy and hit-rate entries.
- `src/walkforward.py` (`scan_with_features`) and the live feature frame: both
  must carry the index feature.
- `tests/test_point_in_time.py`: the filter as of D must not change when later
  index bars are added or altered.

## Result

**FAIL. The momentum family is retired.** Run 2026-12-24.

- **Code:** `054411b` (#24 merged). **Data:** `output/nse.db` at `8c898d6`, copied and
  truncated to 2026-07-31 (2022-06-23 → 2026-07-31, 100,110 bars).
- **Data checks on that copy:** `check_source_integrity` — no blended dates, no
  phantom bars, no seam jumps; `unreviewed_jumps` — none.
- **Control reproduced:** `momentum_continuation` came out DISABLE with the same
  274 trades and −257 expectancy as the original verdict. The index comparison
  read −0.8% (was −1.1%) after the benchmark refresh in #21; the verdict is
  unchanged.

Per fold, out of sample (scale 2.0, ratio 2.5 chosen in every judged fold, both arms):

| in-sample window | control trades | control exp | control hit | filtered trades | filtered exp | filtered hit |
|---|---|---|---|---|---|---|
| 2023-07-12 → 2024-07-12 | 142 | −262 | 31.0% | 137 | −237 | 31.4% |
| 2024-01-12 → 2025-01-12 | 41 | −188 | 36.6% | 26 | −128 | 34.6% |
| 2024-07-12 → 2025-07-12 | no positive cell | | | no positive cell | | |
| 2025-01-12 → 2026-01-12 | 91 | −281 | 31.9% | 34 | −601 | 20.6% |

| criterion | `momentum_trend_filtered` | |
|---|---|---|
| ≥ 30 out-of-sample trades | 197 | ✅ |
| positive in a majority of ALL folds | 0 of 4 (0 of 3 judged) | ❌ |
| combined return beats NIFTY | −45.0% vs −7.8% | ❌ |
| harness verdict | DISABLE | ❌ |

Combined expectancy −285.7 per trade against the control's −257.2: the filter
cut the trades by a quarter and made each one worse.

**Reported, not judged:**

- The filter was on for 564 of 753 sessions (75%), 2023-07-12 → 2026-07-31.
- In the live paper record, trades whose signal date had the filter on lost
  less (22 trades, −59 each) than those with it off (33 trades, −195 each). That
  is the window that motivated the idea, which is why it was kept out of the
  verdict; three years of history say the filter does not help.

**Outcome taken:** `momentum_continuation` and `momentum_trend_filtered` both
disabled, the momentum paper test ended, verdict numbers written by
`--stage walkforward --apply`. No follow-up runs with other lengths, indices or
trend definitions.
