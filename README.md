# AutoIndex-NL

Ask questions about U.S. power outages in plain English. Every query is checked for safety,
run, and profiled; when a query is slow, a tuning agent tests an index with HypoPG and builds
it only if it cuts the estimated cost by more than 50%.

## How the code maps to the proposal

| Stage | File | What it does |
|---|---|---|
| Data | `sql/schema.sql`, `scripts/load_data.py` | Table with only the primary key indexed; loads ORNL EAGLE-I CSVs + MCC.csv |
| 1 · Translate | `autoindex/nl2sql.py` | LLM prompt with exact schema + real sample values → SQL |
| 2 · Guard | `autoindex/guard.py` | sqlglot syntax tree; only one read-only SELECT allowed. Queries also run in a READ ONLY transaction with a timeout |
| 3 · Profile | `autoindex/profiler.py` | `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`; flags Seq Scan with cost > 5,000 or time > 150 ms |
| 4 · Tune | `autoindex/tuner.py` | WHERE/JOIN columns → B-Tree (equality columns first, one range column last) → HypoPG test → `CREATE INDEX CONCURRENTLY` if > 50% cheaper |
| Loop | `autoindex/pipeline.py` | Ties stages 1–4 together |
| App | `app.py` | Streamlit UI (English or SQL input, plan, tuning panel, index list, reset) |
| Evaluation | `evaluate.py`, `eval/questions.json` | Before/after timing, guard test, NL→SQL accuracy, index size, build time, insert slowdown |

## Run it

### 1. Start the database (PostgreSQL 16 + HypoPG)
With Docker (easiest):
```bash
docker compose up -d --build
```
Without Docker: install PostgreSQL 16 and the `postgresql-16-hypopg` package, create a database
`outages`, and set `DATABASE_URL` in `.env`.

### 2. Python setup
```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # then put your OpenAI or Anthropic key in .env
python -m pytest tests             # guard tests, no database needed
```

### 3. Get the data
Download from the ORNL EAGLE-I county outage dataset on Figshare:
https://doi.org/10.6084/m9.figshare.24237376
(ORNL keeps adding newer years to this dataset; it now goes beyond the 2014–2022 years in the original paper.)
- `eaglei_outages_2025.csv`: direct link https://ndownloader.figshare.com/files/62164877,
  MD5 `cd2feb1282a42fb048cb6885398bc1cc` (1.4 GB, 30,482,141 rows, one row per county per 15-minute snapshot)
- `MCC.csv`: customers per county

Put both in a `data/` folder.

### 4. Load it
```bash
python scripts/load_data.py --outages data/eaglei_outages_2025.csv --mcc data/MCC.csv --truncate
```
`--max-rows N` loads only the FIRST N rows of the file. If the file is sorted by time, that means only
the first weeks or months, and questions about later months return nothing. Use it only for quick tests.

Check the value formats (the questions assume full state names like `Illinois` and counties like `Cook`):
```bash
psql postgresql://postgres:postgres@localhost:5433/outages -c "SELECT state, county_name, fips_code, timestamp FROM county_outage_events LIMIT 5"
```
If the format differs, update the reference SQL in `eval/questions.json`.

### 5. Run the app
```bash
streamlit run app.py
```
Demo: run the Cook County question twice. The first run shows a Seq Scan and the agent builds an index;
the second shows an Index Scan and a much lower time. Use **Reset: drop auto indexes** in the sidebar to start over.

### 6. Run the evaluation
```bash
python evaluate.py              # with the LLM (needs API key)
python evaluate.py --skip-llm   # without the LLM
```
Results go to `results/<timestamp>/`: `summary.md`, `per_query.csv`, `tuning_decisions.csv`,
`nl_results.csv`, `latency_before_after.png`. Use these numbers in the slides.

## Testing only: synthetic sample
`scripts/make_sample_data.py` writes fake data in the same format, only to check that the code runs.
**Do not report results from it.**

## Changes from the proposal
1. **Dataset:** ORNL EAGLE-I historical county outages for 2025 (`eaglei_outages_2025.csv`) instead of the
   live ODIN feed. Both are ORNL outage data; a fixed historical year gives a reproducible benchmark.
   Live ODIN data is future work.
2. **`utility_name` removed:** it is not in the historical files.
3. **`customers_tracked`** comes from `MCC.csv` (one total per county), joined on `fips_code`.
4. **`state` is the full name** (`'Illinois'`), not a 2-letter code (`'IL'`), because that is how the files store it.
5. **Added safety and bookkeeping:** a `source` column (`historical` / `live`, so live ODIN rows can be added
   later); an `autoindex_log` table recording every tuning decision; user queries run in a READ ONLY
   transaction with a statement timeout; side-effect functions (e.g. `pg_sleep`, `query_to_xml`,
   `nextval`, advisory locks) are blocked by the guard.
6. **Index design rules:** equality columns first, one range column last, at most 3 columns; columns
   wrapped in functions are skipped; no index if an existing one already covers the columns; the
   planner must actually use the HypoPG index for it to be built.
7. **Full evaluation added:** latency, planner cost, buffers and cache hit ratio, NL→SQL accuracy, guard
   tests, index size, build time and insert slowdown (`evaluate.py`).
8. **LLM:** GPT-4o (OpenAI) or a current Claude model (default `claude-sonnet-5-5`); Claude 3.5 Sonnet,
   named in the proposal, has been retired.

Not implemented (future work): a live ODIN collector, and dropping unused indexes.

## Known limitations
- **Indexes can make some queries slower.** On a filter that matches a large share of the table
  (e.g. a whole big state), the planner may pick an index scan that is slower than a full scan.
  The evaluation lists these as "Queries that got SLOWER after tuning."
- **Indexes slow down inserts.** The evaluation measures this directly.
- Columns wrapped in functions (e.g. `EXTRACT(month FROM timestamp) = 7`) cannot use a normal B-Tree,
  so the agent skips them; the LLM prompt asks for plain date ranges instead.
- Only one range column is put in an index (columns after a range column cannot narrow a B-Tree search).
- HypoPG gives estimates, not real timings; the evaluation compares the estimate with the real result.
- Results depend on cache state; the evaluation uses a warm-up run and the median of several runs.
- No automatic removal of unused indexes yet (future work: `pg_stat_user_indexes`).
