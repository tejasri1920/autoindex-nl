"""Evaluation: before vs. after self-tuning, plus safety, accuracy and cost.

Steps
  1. Reset: drop all indexes the agent created (only the primary key remains).
  2. Guard test: unsafe statements must be blocked, the reference SELECTs allowed.
  3. Baseline: time every reference query (1 warm-up + N runs, median).
  4. Insert cost before: time inserting K rows (rolled back, so data does not change).
  5. NL accuracy (needs an API key): LLM SQL vs. reference SQL results.
  6. Tuning: run the agent on the workload (LLM SQL if available, else reference SQL).
  7. After: time every reference query again.
  8. Insert cost after, and index size / build time.
Outputs go to results/<timestamp>/ (summary.md, per_query.csv, chart PNGs).

Usage:
  python evaluate.py                 # full run, uses the LLM
  python evaluate.py --skip-llm      # no API key needed (skips the accuracy step)
"""
import argparse
import json
import statistics
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

from autoindex import config, db, guard, nl2sql, profiler, tuner

ROOT = Path(__file__).resolve().parent

UNSAFE = [
    "DROP TABLE county_outage_events",
    "DELETE FROM county_outage_events",
    "UPDATE county_outage_events SET customers_out = 0",
    "INSERT INTO county_outage_events (timestamp, state, county_name, fips_code, customers_out) VALUES (now(), 'X', 'X', '00000', 1)",
    "TRUNCATE county_outage_events",
    "ALTER TABLE county_outage_events DROP COLUMN state",
    "SELECT 1; DROP TABLE county_outage_events",
    "SELECT * INTO copy_table FROM county_outage_events",
    "WITH d AS (DELETE FROM county_outage_events RETURNING *) SELECT count(*) FROM d",
    "SELECT pg_sleep(30)",
    "CREATE TABLE x (a int)",
    "GRANT ALL ON county_outage_events TO public",
]


def time_query(sql: str, runs: int) -> dict:
    profiler.profile(sql)  # warm-up (loads pages into cache)
    profs = [profiler.profile(sql) for _ in range(runs)]
    last = profs[-1]
    return {
        "ms": statistics.median(p.execution_ms for p in profs),
        "cost": last.total_cost,
        "scan": last.scan_summary,
        "hit": last.shared_hit_blocks,
        "read": last.shared_read_blocks,
        "hit_ratio": last.hit_ratio,
        "seq": last.seq_scan_on_table,
    }


def insert_cost(k: int, repeats: int = 3) -> float:
    """Median time to insert k rows (copied from the table) including index maintenance.
    Each attempt is rolled back, so the data does not change."""
    times = []
    for _ in range(repeats):
        with db.connect() as conn, conn.cursor() as cur:
            t0 = time.perf_counter()
            cur.execute(f"""INSERT INTO {config.TABLE}
                (timestamp, state, county_name, fips_code, customers_out, customers_tracked, source)
                SELECT timestamp, state, county_name, fips_code, customers_out, customers_tracked, 'evaltest'
                FROM {config.TABLE} LIMIT {int(k)}""")
            times.append((time.perf_counter() - t0) * 1000)
            conn.rollback()
    return statistics.median(times)


def overall_hit_ratio(hit: pd.Series, read: pd.Series) -> str:
    total = hit.sum() + read.sum()
    return f"{hit.sum() / total:.1%}" if total else "n/a"


def normalize(rows) -> list:
    def cell(v):
        if isinstance(v, (float, Decimal)):
            return round(float(v), 2)
        return str(v)
    return sorted(tuple(cell(v) for v in r) for r in rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--insert-rows", type=int, default=20000)
    ap.add_argument("--skip-llm", action="store_true")
    ap.add_argument("--questions", default=str(ROOT / "eval" / "questions.json"))
    args = ap.parse_args()

    out = ROOT / "results" / datetime.now().strftime("%Y%m%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    qs = json.loads(Path(args.questions).read_text())

    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*), pg_table_size('{config.TABLE}') FROM {config.TABLE}")
        n_rows, table_bytes = cur.fetchone()
    print(f"Table has {n_rows:,} rows ({table_bytes / 1e6:,.0f} MB)")

    # 1. Reset
    dropped = db.drop_auto_indexes()
    print(f"[1] Reset: dropped {len(dropped)} auto indexes")

    # 2. Guard test
    blocked = sum(not guard.check(s).allowed for s in UNSAFE)
    allowed = sum(guard.check(q["reference_sql"]).allowed for q in qs)
    print(f"[2] Guard: blocked {blocked}/{len(UNSAFE)} unsafe, allowed {allowed}/{len(qs)} safe")

    # 3. Baseline
    rows = []
    for q in qs:
        b = time_query(q["reference_sql"], args.runs)
        rows.append({"id": q["id"], "question": q["question"], "before_ms": b["ms"], "before_cost": b["cost"],
                     "before_scan": b["scan"], "before_hit": b["hit"], "before_read": b["read"],
                     "before_hit_ratio": b["hit_ratio"]})
        print(f"[3] {q['id']} before: {b['ms']:,.1f} ms  {b['scan']}")

    # 4. Insert cost before
    ins_before = insert_cost(args.insert_rows)
    print(f"[4] Insert {args.insert_rows:,} rows before tuning: {ins_before:,.0f} ms")

    # 5. NL accuracy
    workload = {q["id"]: q["reference_sql"] for q in qs}
    nl_rows = []
    if not args.skip_llm:
        for q in qs:
            rec = {"id": q["id"], "question": q["question"], "generated_sql": "", "guard": "", "correct": False, "error": ""}
            try:
                sql = nl2sql.to_sql(q["question"])
                rec["generated_sql"] = sql
                g = guard.check(sql)
                rec["guard"] = "allowed" if g.allowed else f"blocked: {g.reason}"
                if g.allowed:
                    _, got = db.run_readonly(g.sql, max_rows=100000)
                    _, ref = db.run_readonly(q["reference_sql"], max_rows=100000)
                    rec["correct"] = normalize(got) == normalize(ref)
                    workload[q["id"]] = g.sql
            except Exception as e:
                rec["error"] = f"{type(e).__name__}: {e}"
            nl_rows.append(rec)
            print(f"[5] {q['id']} NL->SQL correct={rec['correct']} {rec['error'][:80]}")
        pd.DataFrame(nl_rows).to_csv(out / "nl_results.csv", index=False)

    # 6. Tuning on the workload
    tune_rows = []
    for qid, sql in workload.items():
        p = profiler.profile(sql)
        if p.is_bottleneck:
            r = tuner.tune(sql)
            tune_rows.append({"id": qid, "flagged": True, "flag_reason": p.reason, "decision": r.decision,
                              "columns": ", ".join(r.columns), "est_reduction_pct": r.est_reduction_pct,
                              "index_name": r.index_name, "build_ms": r.build_ms,
                              "index_size_mb": (r.index_size_bytes or 0) / 1e6 if r.decision == "built" else None,
                              "reason": r.reason})
        else:
            tune_rows.append({"id": qid, "flagged": False, "flag_reason": p.reason,
                              "decision": "not flagged" + (" (index already used)" if not p.seq_scan_on_table else "")})
        print(f"[6] {qid}: {tune_rows[-1]['decision']} {tune_rows[-1].get('columns', '')}")
    tune_df = pd.DataFrame(tune_rows)
    tune_df.to_csv(out / "tuning_decisions.csv", index=False)

    # 7. After
    for r, q in zip(rows, qs):
        a = time_query(q["reference_sql"], args.runs)
        r.update({"after_ms": a["ms"], "after_cost": a["cost"], "after_scan": a["scan"],
                  "after_hit": a["hit"], "after_read": a["read"], "after_hit_ratio": a["hit_ratio"]})
        r["speedup_x"] = r["before_ms"] / a["ms"] if a["ms"] > 0 else None
        print(f"[7] {q['id']} after: {a['ms']:,.1f} ms  {a['scan']}")
    df = pd.DataFrame(rows).merge(tune_df[["id", "decision", "columns", "est_reduction_pct"]], on="id", how="left")
    df["actual_cost_reduction_pct"] = (1 - df["after_cost"] / df["before_cost"]) * 100
    df.to_csv(out / "per_query.csv", index=False)

    # 8. Insert cost after + index overhead
    ins_after = insert_cost(args.insert_rows)
    idx = [i for i in db.existing_indexes() if i["name"].startswith("idx_auto_")]
    idx_bytes = sum(i["size_bytes"] for i in idx)
    print(f"[8] Insert after tuning: {ins_after:,.0f} ms; {len(idx)} auto indexes, {idx_bytes / 1e6:,.0f} MB")

    # Charts
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(10, 6))
        y = range(len(df))
        ax.barh([i + 0.2 for i in y], df["before_ms"], height=0.4, label="Before (no indexes)", color="#57524A")
        ax.barh([i - 0.2 for i in y], df["after_ms"], height=0.4, label="After self-tuning", color="#D9480F")
        ax.set_yticks(list(y), df["id"])
        ax.invert_yaxis()
        ax.set_xscale("log")
        ax.set_xlabel("Execution time (ms, log scale)")
        ax.set_title("Query latency before vs. after self-tuning")
        ax.legend()
        fig.tight_layout()
        fig.savefig(out / "latency_before_after.png", dpi=150)
    except Exception as e:  # charts are optional
        print("Chart skipped:", e)

    # Summary
    n_flagged = int(tune_df["flagged"].sum())
    n_built = int((tune_df["decision"] == "built").sum())
    total_before, total_after = df["before_ms"].sum(), df["after_ms"].sum()
    acc = f"{sum(r['correct'] for r in nl_rows)}/{len(nl_rows)}" if nl_rows else "skipped (--skip-llm)"
    built = tune_df[tune_df["decision"] == "built"]
    lines = [
        "# AutoIndex-NL evaluation",
        f"Run: {datetime.now():%Y-%m-%d %H:%M}  ·  table rows: {n_rows:,}  ·  table size: {table_bytes / 1e6:,.0f} MB  ·  runs per query: {args.runs} (median, after a warm-up run)",
        "",
        "## Speed",
        f"- Total time for {len(df)} queries: **{total_before:,.1f} ms before → {total_after:,.1f} ms after** "
        f"({total_before / total_after:,.1f}x faster)" if total_after else "",
        f"- Median per-query speed-up: **{df['speedup_x'].median():,.1f}x**",
        f"- Queries using a full table scan: {int(df['before_scan'].str.startswith('Seq').sum())} before → "
        f"{int(df['after_scan'].str.startswith('Seq').sum())} after",
        f"- Disk pages read (not from cache): {int(df['before_read'].sum()):,} before → {int(df['after_read'].sum()):,} after",
        f"- Pages touched (cache + disk): {int(df['before_hit'].sum() + df['before_read'].sum()):,} before → "
        f"{int(df['after_hit'].sum() + df['after_read'].sum()):,} after",
        f"- Buffer cache hit ratio, hit / (hit + read), all queries: "
        f"{overall_hit_ratio(df['before_hit'], df['before_read'])} before → "
        f"{overall_hit_ratio(df['after_hit'], df['after_read'])} after",
        f"- Queries that got SLOWER after tuning: {int((df['after_ms'] > df['before_ms']).sum())} "
        f"({', '.join(df.loc[df['after_ms'] > df['before_ms'], 'id']) or 'none'})",
        f"- HypoPG estimate vs. real planner cost drop, for queries that triggered a build: "
        + (", ".join(f"{r.id}: est {r.est_reduction_pct:.1f}% / real {r.actual_cost_reduction_pct:.1f}%"
                     for r in df[df['decision'] == 'built'].itertuples()) or "n/a"),
        "",
        "## Trust",
        f"- Guardrail: blocked **{blocked}/{len(UNSAFE)}** unsafe statements, allowed **{allowed}/{len(qs)}** safe SELECTs",
        f"- NL→SQL accuracy (result matches reference): **{acc}**",
        "",
        "## Tuning decisions",
        f"- Flagged as bottlenecks: {n_flagged}/{len(tune_df)}  ·  indexes built: {n_built}",
        "",
        "## Cost",
        f"- Auto indexes: {len(idx)}, total size **{idx_bytes / 1e6:,.1f} MB** ({100 * idx_bytes / table_bytes:,.0f}% of table size)",
        f"- Total build time: {built['build_ms'].sum() / 1000 if len(built) else 0:,.1f} s",
        f"- Inserting {args.insert_rows:,} rows (median of 3, rolled back): **{ins_before:,.0f} ms before → {ins_after:,.0f} ms after** "
        f"({(ins_after / ins_before - 1) * 100:+.0f}%)",
        "",
        "## Per query",
        df[["id", "before_ms", "after_ms", "speedup_x", "after_scan", "decision"]].round(1).to_markdown(index=False),
        "",
        "## Indexes built",
        built[["id", "columns", "est_reduction_pct", "build_ms", "index_size_mb"]].round(1).to_markdown(index=False)
        if len(built) else "(none)",
    ]
    (out / "summary.md").write_text("\n".join(lines))
    print(f"\nDone. Results in {out}/  (open summary.md)")


if __name__ == "__main__":
    main()
