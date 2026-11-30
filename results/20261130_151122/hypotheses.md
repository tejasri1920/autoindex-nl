Written at run start: 2026-11-30 15:11:22

## Hypotheses (decided before the run; the rules below are applied automatically)

**H1. Self-tuning cuts latency for selective queries.**
Test: the 15 reference questions, tuned from a clean start in fixed order Q1..Q15; queries whose filter matches
< 1% of the table.
- Supported if the median speed-up (before ms / after ms) of those queries is >= 10x AND none of them got slower.
- Rejected if that median speed-up is < 2x.
- Otherwise: partly supported.

**H2. The more rows a filter matches, the smaller the speed-up; very broad filters go back to a Seq Scan or get slower.**
Test: a sweep of one query (MAX(customers_out), state = 'Texas', time window 1 day ... 12 months, then 12 months for
the 4 and the 11 largest states, about 25% and 50% of the table), measured before tuning and again right after the agent tuned the 1-week version itself (so the only auto index is the matching
one it built), plus the 15 questions.
- Supported if the rank (Spearman) correlation between "% of table matched" and speed-up over all measured queries
  is negative AND at the widest sweep window the speed-up is <= 1.5x or the planner chose a Seq Scan.
- Rejected if the correlation is >= 0 (the speed-up does not shrink as filters get broader).
- Otherwise: partly supported.

**H3. Each extra index makes inserts slower.**
Test: time to insert 20,000 rows (median of 3, rolled back), measured with 0 auto indexes and again after each index the agent builds.
- Supported if the least-squares slope (ms per extra index) is > 0 AND the time with all indexes exceeds the time with
  0 indexes by more than the run-to-run noise at 0 indexes (max - min of its 3 runs).
- Rejected if the increase is within that noise.
- The number of data points (number of indexes + 1) is reported; with only 2-3 points the result is weak evidence.

**H4 (backup). HypoPG's estimated cost drop predicts the measured latency drop.**
Test: for each query that triggered an index build: HypoPG estimated cost drop % vs. measured latency drop %.
- Descriptive only: mean absolute difference (percentage points) and a scatter plot against the diagonal y = x.
