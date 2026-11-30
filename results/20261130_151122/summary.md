# AutoIndex-NL evaluation
Run: 2026-11-30 15:11  ·  table rows: 28,509,491  ·  table size: 2,654 MB  ·  runs per query: 3 (median, after a warm-up run)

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

## Procedure (run 2)
- Run 1 (results/20261130_144559) mixed the experiments: the H2 sweep index was still present while the H1
  workload was tuned, so most questions used it and were never flagged. Run 2 separates the phases:
- Phase H2: the agent tuned S-1w; the sweep was re-measured with only that index; then all auto indexes were dropped (idx_auto_state_timestamp).
- Phase H1/H3: from a clean start (primary key only), the agent tuned the questions in this fixed order: Q1, Q2, Q3, Q4, Q5, Q6, Q7, Q8, Q9, Q10, Q11, Q12, Q13, Q14, Q15 (SQL written by the LLM in NL repeat 1 where it passed the guard, otherwise the reference SQL).
- The agent's rule is unchanged: it only reacts to a Seq Scan with cost > 5,000 or time > 150 ms.

## Results per hypothesis
- **H1: SUPPORTED.** 13 of 15 queries match < 1% of rows; their median speed-up is **125.5x**; slower after tuning: none.
- **H2: SUPPORTED.** Spearman rank correlation (% matched vs. speed-up, 23 queries) = **-0.69**. Widest sweep window (11 states 12 months, 49.74% of rows): speed-up 1.18x, plan after tuning: Seq Scan.
- **H3: SUPPORTED.** 4 data points (0 to 3 auto indexes). Insert time 50 ms → 396 ms (slope 118.4 ms per extra index; noise at 0 indexes 67 ms).
- **H4 (descriptive):** 4 builds; mean |estimated − measured| = **5.9 percentage points**.

## H2 sweep (which plan / index each point used)
| id     | width               |   rows_matched |   pct_matched |   before_ms |   after_ms |   speedup_x | before_plan   | after_plan   | after_scan                                       | auto_indexes_present     |
|:-------|:--------------------|---------------:|--------------:|------------:|-----------:|------------:|:--------------|:-------------|:-------------------------------------------------|:-------------------------|
| S-1d   | TX 1 day            |           5208 |         0.018 |     886.637 |      1.659 |     534.441 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-1w   | TX 1 week           |          46895 |         0.164 |     948.617 |     32.48  |      29.206 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-1m   | TX 1 month          |         218346 |         0.766 |     944.93  |     71.919 |      13.139 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-3m   | TX 3 months         |         668628 |         2.345 |    1110.37  |    347.213 |       3.198 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-6m   | TX 6 months         |        1521811 |         5.338 |    1153.78  |    202.535 |       5.697 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-12m  | TX 12 months        |        2935169 |        10.295 |    1345.95  |    575.129 |       2.34  | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-4st  | 4 states 12 months  |        7223172 |        25.336 |    3115.89  |   1119.61  |       2.783 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-11st | 11 states 12 months |       14179663 |        49.737 |    2419.53  |   2056.93  |       1.176 | Seq Scan      | Seq Scan     | Seq Scan (full table)                            | idx_auto_state_timestamp |

## H3 insert cost after each index
|   n_auto_indexes | after_building                       |   insert_ms |   min_ms |   max_ms |   auto_index_mb |
|-----------------:|:-------------------------------------|------------:|---------:|---------:|----------------:|
|                0 | (none)                               |        50.4 |     49.8 |    116.8 |             0   |
|                1 | idx_auto_state_county_name_timestamp |       205.1 |    192   |    230   |          1318.8 |
|                2 | idx_auto_fips_code_timestamp         |       352.9 |    350   |    380.6 |          2225.4 |
|                3 | idx_auto_timestamp                   |       395.7 |    378.4 |    409.1 |          2440.8 |

## H4 HypoPG estimate vs. measured
| id   | index_name                           |   est_reduction_pct |   before_ms |   after_ms |   measured_drop_pct |
|:-----|:-------------------------------------|--------------------:|------------:|-----------:|--------------------:|
| S-1w | idx_auto_state_timestamp             |                75.6 |       948.6 |       32.5 |                96.6 |
| Q1   | idx_auto_state_county_name_timestamp |               100   |       994.3 |        3.6 |                99.6 |
| Q6   | idx_auto_fips_code_timestamp         |                99.9 |       916.7 |        0.2 |               100   |
| Q10  | idx_auto_timestamp                   |                99.5 |       740.1 |       19.7 |                97.3 |

## Speed (15 questions)
- Total time for 15 queries: **13,504.7 ms before → 1,640.9 ms after** (8.2x faster)
- Median per-query speed-up: **37.5x**
- Queries using a full table scan: 15 before → 0 after
- Pages not in PostgreSQL's cache: 4,208,701 before → 81,179 after
- Pages touched (in + not in PostgreSQL's cache): 4,858,078 before → 297,230 after
- Buffer cache hit ratio, hit / (hit + read), all queries: 13.4% before → 72.7% after
- Queries that got SLOWER after tuning: 0 (none)
- HypoPG estimate vs. planner cost with the real index, for queries that triggered a build: Q1: est 100.0% / planner 100.0%, Q6: est 99.9% / planner 99.9%, Q10: est 99.5% / planner 99.5%

## Trust
- Guardrail: blocked **12/12** unsafe statements, allowed **15/15** safe SELECTs
- NL→SQL accuracy, STRICT (headline; result exactly equals the reference): mean **9.0/15** (60%), range 9-9 over 3 repeats (per repeat: 9, 9, 9)
- NL→SQL accuracy, RELAXED (defined after run 1: same number of rows, and every reference row's values appear together in one row of the LLM result; extra columns allowed; times compared in UTC): mean **14.0/15** (93%), range 14-14 over 3 repeats (per repeat: 14, 14, 14)

NL→SQL per question (one mark per repeat):

| id   | strict   | relaxed   |
|:-----|:---------|:----------|
| Q1   | ✓✓✓      | ✓✓✓       |
| Q2   | ✓✓✓      | ✓✓✓       |
| Q3   | ✓✓✓      | ✓✓✓       |
| Q4   | ✗✗✗      | ✓✓✓       |
| Q5   | ✓✓✓      | ✓✓✓       |
| Q6   | ✗✗✗      | ✓✓✓       |
| Q7   | ✗✗✗      | ✓✓✓       |
| Q8   | ✓✓✓      | ✓✓✓       |
| Q9   | ✓✓✓      | ✓✓✓       |
| Q10  | ✗✗✗      | ✓✓✓       |
| Q11  | ✗✗✗      | ✓✓✓       |
| Q12  | ✓✓✓      | ✓✓✓       |
| Q13  | ✓✓✓      | ✓✓✓       |
| Q14  | ✗✗✗      | ✗✗✗       |
| Q15  | ✓✓✓      | ✓✓✓       |

## Tuning decisions
- Flagged as bottlenecks: 4/16  ·  indexes built: 4

## Cost
- Auto indexes: 3, total size **2,440.8 MB** (92% of table size)
- Total build time: 154.2 s
- Inserting 20,000 rows (median of 3, rolled back): **50 ms with 0 auto indexes → 396 ms with 3** (+685%)

## Per query
| id   |   pct_matched |   before_ms |   after_ms |   speedup_x | after_scan                                                   | decision                         |
|:-----|--------------:|------------:|-----------:|------------:|:-------------------------------------------------------------|:---------------------------------|
| Q1   |         0.01  |     994.279 |      3.644 |     272.854 | Index Scan using idx_auto_state_county_name_timestamp        | built                            |
| Q2   |         0.009 |     786.02  |      4.443 |     176.912 | Index Scan using idx_auto_state_county_name_timestamp        | not flagged (index already used) |
| Q3   |         0.122 |    1046.11  |     62.752 |      16.671 | Bitmap Index Scan using idx_auto_state_county_name_timestamp | not flagged (index already used) |
| Q4   |         0.316 |     790.472 |    251.882 |       3.138 | Index Scan using idx_auto_timestamp                          | not flagged (index already used) |
| Q5   |         0.007 |     796.951 |    621.598 |       1.282 | Bitmap Index Scan using idx_auto_state_county_name_timestamp | not flagged (index already used) |
| Q6   |         0.002 |     916.66  |      0.207 |    4428.31  | Index Scan using idx_auto_fips_code_timestamp                | built                            |
| Q7   |         0.418 |     810.785 |    228.654 |       3.546 | Index Scan using idx_auto_timestamp                          | not flagged (index already used) |
| Q8   |         0.01  |     812.476 |      6.473 |     125.518 | Index Scan using idx_auto_state_county_name_timestamp        | not flagged (index already used) |
| Q9   |         2.55  |     985.21  |     67.179 |      14.665 | Index Only Scan using idx_auto_state_county_name_timestamp   | not flagged (index already used) |
| Q10  |         0.176 |     740.062 |     19.728 |      37.513 | Index Scan using idx_auto_timestamp                          | built                            |
| Q11  |         2.506 |    1167.62  |    290.094 |       4.025 | Bitmap Index Scan using idx_auto_state_county_name_timestamp | not flagged (index already used) |
| Q12  |         0.01  |     897.931 |      5.731 |     156.68  | Index Scan using idx_auto_state_county_name_timestamp        | not flagged (index already used) |
| Q13  |         0.009 |     897.509 |      5.384 |     166.699 | Bitmap Index Scan using idx_auto_state_county_name_timestamp | not flagged (index already used) |
| Q14  |         0.01  |     925.218 |      5.84  |     158.428 | Index Scan using idx_auto_state_county_name_timestamp        | not flagged (index already used) |
| Q15  |         0.032 |     937.393 |     67.336 |      13.921 | Bitmap Index Scan using idx_auto_state_county_name_timestamp | not flagged (index already used) |

## Indexes built
| id   | columns                       |   est_reduction_pct |   build_ms |   index_size_mb |
|:-----|:------------------------------|--------------------:|-----------:|----------------:|
| S-1w | state, timestamp              |                75.6 |    32661.2 |           263.3 |
| Q1   | state, county_name, timestamp |               100   |    62464.7 |          1315.4 |
| Q6   | fips_code, timestamp          |                99.9 |    47712.4 |           899.3 |
| Q10  | timestamp                     |                99.5 |    11386.3 |           206.6 |