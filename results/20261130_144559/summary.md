# AutoIndex-NL evaluation
Run: 2026-11-30 14:45  ·  table rows: 28,509,491  ·  table size: 2,632 MB  ·  runs per query: 3 (median, after a warm-up run)

## Hypotheses (decided before the run; the rules below are applied automatically)

**H1. Self-tuning cuts latency for selective queries.**
Test: the 15 reference questions; queries whose filter matches < 1% of the table.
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

## Results per hypothesis
- **H1: PARTLY SUPPORTED.** 13 of 15 queries match < 1% of rows; their median speed-up is **4.4x**; slower after tuning: none.
- **H2: SUPPORTED.** Spearman rank correlation (% matched vs. speed-up, 23 queries) = **-0.19**. Widest sweep window (11 states 12 months, 49.74% of rows): speed-up 1.13x, plan after tuning: Seq Scan.
- **H3: SUPPORTED.** 4 data points (0 to 3 auto indexes). Insert time 45 ms → 294 ms (slope 89.2 ms per extra index; noise at 0 indexes 1 ms).
- **H4 (descriptive):** 3 builds; mean |estimated − measured| = **7.5 percentage points**.

## H2 sweep (which plan / index each point used)
| id     | width               |   rows_matched |   pct_matched |   before_ms |   after_ms |   speedup_x | before_plan   | after_plan   | after_scan                                       | auto_indexes_present     |
|:-------|:--------------------|---------------:|--------------:|------------:|-----------:|------------:|:--------------|:-------------|:-------------------------------------------------|:-------------------------|
| S-1d   | TX 1 day            |           5208 |         0.018 |     954.401 |      1.366 |     698.683 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-1w   | TX 1 week           |          46895 |         0.164 |     956.057 |     30.669 |      31.173 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-1m   | TX 1 month          |         218346 |         0.766 |     965.305 |     67.509 |      14.299 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-3m   | TX 3 months         |         668628 |         2.345 |    1039.27  |     93.193 |      11.152 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-6m   | TX 6 months         |        1521811 |         5.338 |    1122.99  |    246.284 |       4.56  | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-12m  | TX 12 months        |        2935169 |        10.295 |    1248.87  |    377.085 |       3.312 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-4st  | 4 states 12 months  |        7223172 |        25.336 |    2257.62  |   1074.14  |       2.102 | Seq Scan      | Bitmap       | Bitmap Index Scan using idx_auto_state_timestamp | idx_auto_state_timestamp |
| S-11st | 11 states 12 months |       14179663 |        49.737 |    2230.99  |   1978.07  |       1.128 | Seq Scan      | Seq Scan     | Seq Scan (full table)                            | idx_auto_state_timestamp |

## H3 insert cost after each index
|   n_auto_indexes | after_building               |   insert_ms |   min_ms |   max_ms |   auto_index_mb |
|-----------------:|:-----------------------------|------------:|---------:|---------:|----------------:|
|                0 | (none)                       |        44.7 |     44.2 |     44.9 |             0   |
|                1 | idx_auto_state_timestamp     |       103.7 |    100   |    106.2 |           264.2 |
|                2 | idx_auto_fips_code_timestamp |       249   |    230.3 |    265.6 |          1167.3 |
|                3 | idx_auto_timestamp           |       293.7 |    291.1 |    295.8 |          1378.9 |

## H4 HypoPG estimate vs. measured
| id   | index_name                   |   est_reduction_pct |   before_ms |   after_ms |   measured_drop_pct |
|:-----|:-----------------------------|--------------------:|------------:|-----------:|--------------------:|
| S-1w | idx_auto_state_timestamp     |                75.5 |       956.1 |       30.7 |                96.8 |
| Q6   | idx_auto_fips_code_timestamp |                99.9 |       942.2 |        0.2 |               100   |
| Q10  | idx_auto_timestamp           |                99.5 |       769.8 |       13.2 |                98.3 |

## Speed (15 questions)
- Total time for 15 queries: **13,494.9 ms before → 3,031.2 ms after** (4.5x faster)
- Median per-query speed-up: **5.2x**
- Queries using a full table scan: 15 before → 0 after
- Disk pages read (not from cache): 4,762,995 before → 137,806 after
- Pages touched (cache + disk): 4,817,623 before → 485,509 after
- Buffer cache hit ratio, hit / (hit + read), all queries: 1.1% before → 71.6% after
- Queries that got SLOWER after tuning: 0 (none)
- HypoPG estimate vs. planner cost with the real index, for queries that triggered a build: Q6: est 99.9% / planner 99.9%, Q10: est 99.5% / planner 99.5%

## Trust
- Guardrail: blocked **12/12** unsafe statements, allowed **15/15** safe SELECTs
- NL→SQL accuracy (result matches reference): mean **8.3/15** (56%), range 8-9 over 3 repeats (per repeat: 8, 9, 8)

## Tuning decisions
- Flagged as bottlenecks: 3/16  ·  indexes built: 3

## Cost
- Auto indexes: 3, total size **1,378.9 MB** (52% of table size)
- Total build time: 91.4 s
- Inserting 20,000 rows (median of 3, rolled back): **45 ms with 0 auto indexes → 294 ms with 3** (+557%)

## Per query
| id   |   pct_matched |   before_ms |   after_ms |   speedup_x | after_scan                                       | decision                         |
|:-----|--------------:|------------:|-----------:|------------:|:-------------------------------------------------|:---------------------------------|
| Q1   |         0.01  |     760.935 |    307.556 |       2.474 | Index Scan using idx_auto_timestamp              | not flagged (index already used) |
| Q2   |         0.009 |     865.081 |    155.884 |       5.55  | Index Scan using idx_auto_timestamp              | not flagged (index already used) |
| Q3   |         0.122 |     939.384 |    176.911 |       5.31  | Bitmap Index Scan using idx_auto_state_timestamp | not flagged (index already used) |
| Q4   |         0.316 |     808.614 |    184.784 |       4.376 | Index Scan using idx_auto_timestamp              | not flagged (index already used) |
| Q5   |         0.007 |     788.374 |    400.951 |       1.966 | Bitmap Index Scan using idx_auto_state_timestamp | not flagged (index already used) |
| Q6   |         0.002 |     942.194 |      0.24  |    3925.81  | Index Scan using idx_auto_fips_code_timestamp    | built                            |
| Q7   |         0.418 |     819.653 |    289.632 |       2.83  | Index Scan using idx_auto_timestamp              | not flagged (index already used) |
| Q8   |         0.01  |     792.373 |    181.213 |       4.373 | Index Scan using idx_auto_timestamp              | not flagged (index already used) |
| Q9   |         2.55  |     982.241 |     46.29  |      21.219 | Index Only Scan using idx_auto_state_timestamp   | not flagged (index already used) |
| Q10  |         0.176 |     769.795 |     13.152 |      58.531 | Index Scan using idx_auto_timestamp              | built                            |
| Q11  |         2.506 |    1167.07  |    214.361 |       5.444 | Bitmap Index Scan using idx_auto_state_timestamp | not flagged (index already used) |
| Q12  |         0.01  |     847.288 |    149.657 |       5.662 | Index Scan using idx_auto_timestamp              | not flagged (index already used) |
| Q13  |         0.009 |    1001.91  |    190.862 |       5.249 | Index Scan using idx_auto_timestamp              | not flagged (index already used) |
| Q14  |         0.01  |    1021.33  |    261.202 |       3.91  | Index Scan using idx_auto_timestamp              | not flagged (index already used) |
| Q15  |         0.032 |     988.696 |    458.505 |       2.156 | Bitmap Index Scan using idx_auto_state_timestamp | not flagged (index already used) |

## Indexes built
| id   | columns              |   est_reduction_pct |   build_ms |   index_size_mb |
|:-----|:---------------------|--------------------:|-----------:|----------------:|
| S-1w | state, timestamp     |                75.5 |    31104   |           263.3 |
| Q6   | fips_code, timestamp |                99.9 |    48802.5 |           899.3 |
| Q10  | timestamp            |                99.5 |    11540.3 |           206.6 |