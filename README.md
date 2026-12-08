# AutoIndex-NL

Ask questions about U.S. power outages in plain English. Every query is checked for safety,
run, and profiled; when a query is slow, a tuning agent tests an index with HypoPG and builds
it only if it cuts the estimated cost by more than 50%.

## What you need to run it

**Software**
- Docker Desktop (runs PostgreSQL 16 + HypoPG; no local PostgreSQL install needed)
- Python 3.11 or newer (tested with 3.13) and Git
- An Anthropic API key, only for English questions and the NL→SQL accuracy test.
  "Write SQL" mode in the app and `python evaluate.py --skip-llm` work without a key.

**Disk space** (measured with the full 2025 file)
| Item | Size |
|---|---|
| `eaglei_outages_2025.csv` + `MCC.csv` | 1.4 GB |
| Database: table (28.5 M rows) plus the 3 indexes the agent builds | about 4.1 GB on disk (table 2.65 GB, indexes 2.44 GB as PostgreSQL reports them) |
| Docker image (PostgreSQL 16 + HypoPG) | 0.7 GB |
| Python packages (`.venv`) | 0.5 GB |
| **Total** | **about 7 GB; leave 10 GB free** |

**Memory and CPU**
- The database is set to use `shared_buffers=512MB` and `work_mem=64MB` (`docker-compose.yml`).
- Tested on: Intel Core i5-8365U (4 cores / 8 threads), 31.8 GB RAM, NVMe SSD, Windows 11,
  Docker Desktop (WSL2 VM with 8 CPUs and 15.5 GiB). Smaller machines should work but will be slower.

**Time** (on the machine above)
- Building the 3 indexes during the evaluation took 154 s in total (Cook County index alone: about 1 minute).
- A full `python evaluate.py` run with the LLM took about 9 minutes.

**Network**
- One download of 1.4 GB (the data), plus Docker and pip packages on first setup.
- Internet access during use only for the LLM calls.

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
