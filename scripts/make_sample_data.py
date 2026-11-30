"""Make a SYNTHETIC sample file in the EAGLE-I format, ONLY to test that the code runs.

Do NOT report results from this data. Use the real ORNL files for the project:
https://doi.org/10.6084/m9.figshare.24237376

Usage: python scripts/make_sample_data.py --rows 2000000 --out data/sample
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

STATES = {
    "Illinois": ("17", ["Cook", "DuPage", "Lake", "Will", "Kane", "McHenry", "Winnebago", "Madison",
                        "St. Clair", "Champaign", "Sangamon", "Peoria", "McLean", "Rock Island", "Tazewell"]),
    "Texas": ("48", ["Harris", "Dallas", "Tarrant", "Bexar", "Travis", "Collin", "Denton", "Hidalgo",
                     "El Paso", "Fort Bend", "Montgomery", "Williamson", "Cameron", "Brazoria", "Bell"]),
    "California": ("06", ["Los Angeles", "San Diego", "Orange", "Riverside", "San Bernardino", "Santa Clara",
                          "Alameda", "Sacramento", "Contra Costa", "Fresno", "Kern", "San Francisco",
                          "Ventura", "San Mateo", "San Joaquin"]),
    "Florida": ("12", ["Miami-Dade", "Broward", "Palm Beach", "Hillsborough", "Orange", "Duval", "Pinellas",
                       "Lee", "Polk", "Brevard", "Pasco", "Volusia", "Seminole", "Sarasota", "Manatee"]),
    "New York": ("36", ["Kings", "Queens", "New York", "Suffolk", "Bronx", "Nassau", "Westchester", "Erie",
                        "Monroe", "Richmond", "Onondaga", "Orange", "Rockland", "Albany", "Dutchess"]),
    "Ohio": ("39", ["Franklin", "Cuyahoga", "Hamilton", "Summit", "Montgomery", "Lucas", "Butler", "Stark",
                    "Lorain", "Warren", "Lake", "Mahoning", "Delaware", "Clermont", "Licking"]),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=2_000_000)
    ap.add_argument("--out", default="data/sample")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)

    counties = []
    for state, (sfips, names) in STATES.items():
        for i, name in enumerate(names):
            fips = "17031" if (state, name) == ("Illinois", "Cook") else f"{sfips}{(i * 2 + 1):03d}"
            counties.append((fips, name, state, int(rng.integers(20_000, 2_000_000))))
    c = pd.DataFrame(counties, columns=["fips_code", "county", "state", "customers"])

    snapshots = pd.date_range("2022-01-01", "2022-12-31 23:45", freq="15min")
    t_idx = np.sort(rng.integers(0, len(snapshots), args.rows))          # time-ordered, like the real files
    c_idx = rng.integers(0, len(c), args.rows)
    out = np.minimum(rng.lognormal(4.0, 1.8, args.rows).astype(int), c["customers"].to_numpy()[c_idx])

    df = pd.DataFrame({
        "fips_code": c["fips_code"].to_numpy()[c_idx],
        "county": c["county"].to_numpy()[c_idx],
        "state": c["state"].to_numpy()[c_idx],
        "customers_out": out,
        "run_start_time": snapshots[t_idx].strftime("%Y-%m-%d %H:%M:%S"),
    })
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    df.to_csv(outdir / "sample_outages.csv", index=False)
    c[["fips_code", "customers"]].rename(columns={"fips_code": "County_FIPS", "customers": "Customers"}) \
        .to_csv(outdir / "sample_MCC.csv", index=False)
    print(f"Wrote {len(df):,} SYNTHETIC rows to {outdir}/ (for testing only)")


if __name__ == "__main__":
    main()
