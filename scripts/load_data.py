"""Load ORNL EAGLE-I county outage CSV files (and MCC.csv) into county_outage_events.

Usage:
  python scripts/load_data.py --outages data/eaglei_outages_2025.csv --mcc data/MCC.csv
  python scripts/load_data.py --outages data/eaglei_outages_2025.csv --mcc data/MCC.csv --max-rows 5000000

Expected outage columns (any order): fips_code, county, state, customers_out, run_start_time
"""
import argparse
import csv
import itertools
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from autoindex import config, db  # noqa: E402

REQUIRED = {"fips_code", "county", "state", "customers_out", "run_start_time"}


def load_mcc(cur, path: str) -> int:
    df = pd.read_csv(path, dtype=str)
    fips_col = next((c for c in df.columns if "fips" in c.lower()), None)
    cust_col = next((c for c in df.columns if "customer" in c.lower()), None)
    if not fips_col or not cust_col:
        raise SystemExit(f"MCC file needs a FIPS column and a customers column; found {list(df.columns)}")
    df = pd.DataFrame({
        "fips_code": df[fips_col].str.split(".").str[0].str.strip().str.zfill(5),
        "customers": pd.to_numeric(df[cust_col], errors="coerce"),
    }).dropna()
    # Keep only real counties: MCC.csv ends with a "Grand Total" row that is not a county.
    df = df[df["fips_code"].str.fullmatch(r"\d{5}")]
    cur.execute("DROP TABLE IF EXISTS mcc; CREATE TABLE mcc (fips_code VARCHAR(5) PRIMARY KEY, customers INTEGER)")
    df = df.drop_duplicates("fips_code")
    with cur.copy("COPY mcc (fips_code, customers) FROM STDIN") as cp:
        for f, c in zip(df["fips_code"], df["customers"]):
            cp.write_row((f, int(c)))
    return len(df)


def copy_outages(cur, path: str, max_rows: int | None) -> None:
    with open(path, newline="", encoding="utf-8") as fh:
        header = [h.strip().lower() for h in next(csv.reader([fh.readline()]))]
        missing = REQUIRED - set(header)
        if missing:
            raise SystemExit(f"{path}: missing columns {missing}; found {header}")
        cur.execute("DROP TABLE IF EXISTS staging_outages")
        cur.execute("CREATE UNLOGGED TABLE staging_outages ("
                    + ", ".join(f'"{h}" TEXT' for h in header) + ")")
        with cur.copy("COPY staging_outages FROM STDIN WITH (FORMAT csv)") as cp:
            if max_rows:
                for line in itertools.islice(fh, max_rows):
                    cp.write(line)
            else:
                while chunk := fh.read(8 * 1024 * 1024):
                    cp.write(chunk)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--outages", nargs="+", required=True, help="one or more eaglei_outages_YYYY.csv files")
    ap.add_argument("--mcc", help="MCC.csv (customers per county) to fill customers_tracked")
    ap.add_argument("--max-rows", type=int, help="load only the first N rows of each file (for quick tests)")
    ap.add_argument("--truncate", action="store_true", help="empty the table first")
    args = ap.parse_args()

    t0 = time.time()
    with db.connect() as conn, conn.cursor() as cur:
        schema = Path(__file__).resolve().parent.parent / "sql" / "schema.sql"
        cur.execute(schema.read_text())
        if args.truncate:
            cur.execute(f"TRUNCATE {config.TABLE} RESTART IDENTITY")
        has_mcc = False
        if args.mcc:
            print(f"Loaded {load_mcc(cur, args.mcc):,} counties from {args.mcc}")
            has_mcc = True
        conn.commit()

        for path in args.outages:
            print(f"Copying {path} ...", flush=True)
            copy_outages(cur, path, args.max_rows)
            join = "LEFT JOIN mcc m ON m.fips_code = s.fips" if has_mcc else ""
            tracked = "m.customers" if has_mcc else "NULL"
            cur.execute(f"""
                INSERT INTO {config.TABLE}
                    (timestamp, state, county_name, fips_code, customers_out, customers_tracked, source)
                SELECT s.ts, s.state, s.county, s.fips, s.out, {tracked}, 'historical'
                FROM (
                    SELECT (run_start_time::timestamp AT TIME ZONE 'UTC') AS ts,
                           trim(state) AS state, trim(county) AS county,
                           lpad(split_part(trim(fips_code), '.', 1), 5, '0') AS fips,
                           round(NULLIF(trim(customers_out), '')::numeric)::int AS out
                    FROM staging_outages
                    WHERE NULLIF(trim(customers_out), '') IS NOT NULL
                      AND NULLIF(trim(run_start_time), '') IS NOT NULL
                ) s {join}
            """)
            print(f"  inserted {cur.rowcount:,} rows", flush=True)
            cur.execute("DROP TABLE staging_outages")
            conn.commit()

    with db.connect(autocommit=True) as conn, conn.cursor() as cur:
        print("Running VACUUM ANALYZE ...", flush=True)
        cur.execute(f"VACUUM ANALYZE {config.TABLE}")
        cur.execute(f"SELECT count(*), pg_size_pretty(pg_table_size('{config.TABLE}')) FROM {config.TABLE}")
        n, size = cur.fetchone()
    print(f"Done: {n:,} rows, table size {size}, in {time.time() - t0:,.0f} s")
    print("Only the primary key is indexed. The tuning agent adds the rest.")


if __name__ == "__main__":
    main()
