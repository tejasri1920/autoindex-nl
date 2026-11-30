"""Evaluation: before vs. after self-tuning, plus safety, accuracy and cost.

The hypotheses (H1-H4) and their support/reject rules are fixed in HYPOTHESES below,
written to results/<run>/hypotheses.md at the START of the run, before anything is measured.

Steps
  1. Reset: drop all indexes the agent created (only the primary key remains).
  2. Guard test: unsafe statements must be blocked, the reference SELECTs allowed.
  3. Baseline: time every reference query and every H2 sweep query (1 warm-up + N runs, median),
     and count how many rows each one's WHERE clause matches.
  4. Insert cost with 0 auto indexes (H3 starting point).
  5. NL accuracy (needs an API key): LLM SQL vs. reference SQL results, repeated R times.
  6. Tuning in two phases: (a) H2: the agent tunes the 1-week Texas sweep query, the sweep is
     re-measured with only that index, then all auto indexes are dropped; (b) H1/H3: from a clean start,
     the agent tunes the 15 questions in fixed order Q1..Q15 (LLM SQL from repeat 1 if it passed the
     guard, else reference SQL). After every index it builds, the insert cost is measured again (H3).
  7. After: time every reference query again.
  8. Index size / build time, charts, summary with a verdict per hypothesis.
Outputs go to results/<timestamp>/ (hypotheses.md, summary.md, CSVs, chart PNGs).

Usage:
  python evaluate.py                 # full run, uses the LLM
  python evaluate.py --skip-llm      # no API key needed (skips the accuracy step)
"""
import argparse
import json
import statistics
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pandas as pd
import sqlglot
from sqlglot import exp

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

# H2 selectivity sweep: one query shape (state filter + time window), made broader step by step.
# First the Texas time window grows (1 day .. 12 months = 10% of the table); then two wider points
# use 12 months for several states (the largest states by row count: ~25% and ~50% of the table).
# All points can use the same (state, timestamp) index.
SWEEP_SQL = ("SELECT MAX(customers_out) FROM county_outage_events "
             "WHERE state {states} AND timestamp >= '2025-01-01' AND timestamp < '{end}'")
_TX = "= 'Texas'"
_STATES_25 = "IN ('Texas', 'Virginia', 'Georgia', 'North Carolina')"
_STATES_50 = ("IN ('Texas', 'Virginia', 'Georgia', 'North Carolina', 'Florida', 'California', 'Ohio', "
              "'Pennsylvania', 'West Virginia', 'Michigan', 'Kentucky')")
SWEEP = [("S-1d", "TX 1 day", _TX, "2025-01-02"), ("S-1w", "TX 1 week", _TX, "2025-01-08"),
         ("S-1m", "TX 1 month", _TX, "2025-02-01"), ("S-3m", "TX 3 months", _TX, "2025-04-01"),
         ("S-6m", "TX 6 months", _TX, "2025-07-01"), ("S-12m", "TX 12 months", _TX, "2026-01-01"),
         ("S-4st", "4 states 12 months", _STATES_25, "2026-01-01"),
         ("S-11st", "11 states 12 months", _STATES_50, "2026-01-01")]
SWEEP_TUNE_ID = "S-1w"   # the agent tunes this sweep query itself before the sweep is re-measured

HYPOTHESES = """## Hypotheses (decided before the run; the rules below are applied automatically)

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
"""


def plan_type(p: profiler.Profile) -> str:
    """Short name of how the table was read: Seq Scan / Index Only Scan / Index Scan / Bitmap."""
    if p.seq_scan_on_table:
        return "Seq Scan"
    for t in ("Index Only Scan", "Index Scan", "Bitmap Heap Scan"):
        if t in p.node_types:
            return "Bitmap" if t == "Bitmap Heap Scan" else t
    return "other"


def time_query(sql: str, runs: int) -> dict:
    profiler.profile(sql)  # warm-up (loads pages into cache)
    profs = [profiler.profile(sql) for _ in range(runs)]
    last = profs[-1]
    return {
        "ms": statistics.median(p.execution_ms for p in profs),
        "cost": last.total_cost,
        "scan": last.scan_summary,
        "plan_type": plan_type(last),
        "hit": last.shared_hit_blocks,
        "read": last.shared_read_blocks,
        "hit_ratio": last.hit_ratio,
        "seq": last.seq_scan_on_table,
    }


def matched_rows(sql: str) -> int:
    """How many table rows the query's WHERE clause matches (its selectivity)."""
    where = sqlglot.parse_one(sql, read="postgres").find(exp.Where)
    cond = f" WHERE {where.this.sql(dialect='postgres')}" if where else ""
    _, rows = db.run_readonly(f"SELECT count(*) FROM {config.TABLE}{cond}")
    return int(rows[0][0])


def insert_cost(k: int, repeats: int = 3) -> dict:
    """Time to insert k rows (copied from the table) including index maintenance.
    Each attempt is rolled back, so the data does not change. Returns median, min and max (ms)."""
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
    return {"median": statistics.median(times), "min": min(times), "max": max(times)}


def overall_hit_ratio(hit: pd.Series, read: pd.Series) -> str:
    total = hit.sum() + read.sum()
    return f"{hit.sum() / total:.1%}" if total else "n/a"


def normalize(rows) -> list:
    def cell(v):
        if isinstance(v, (float, Decimal)):
            return round(float(v), 2)
        return str(v)
    return sorted(tuple(cell(v) for v in r) for r in rows)


def _relaxed_cell(v) -> str:
    """Value used by the relaxed metric: numbers rounded to 2 decimals, time zones converted to UTC."""
    if isinstance(v, datetime):
        if v.tzinfo is not None:
            v = v.astimezone(timezone.utc).replace(tzinfo=None)
        return v.isoformat(sep=" ")
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return str(round(float(v), 2))
    return str(v)


def relaxed_match(got_rows, ref_rows) -> bool:
    """RELAXED accuracy (defined after run 1): same number of rows as the reference AND every
    reference row's values appear together in one row of the LLM result (extra columns allowed)."""
    if len(got_rows) != len(ref_rows):
        return False
    got = [Counter(_relaxed_cell(v) for v in r) for r in got_rows]
    for ref in ref_rows:
        need = Counter(_relaxed_cell(v) for v in ref)
        if not any(all(g[k] >= n for k, n in need.items()) for g in got):
            return False
    return True


def auto_index_count() -> int:
    return sum(1 for i in db.existing_indexes() if i["name"].startswith("idx_auto_"))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--insert-rows", type=int, default=20000)
    ap.add_argument("--nl-repeats", type=int, default=3, help="times to run the NL->SQL accuracy test")
    ap.add_argument("--skip-llm", action="store_true")
    ap.add_argument("--questions", default=str(ROOT / "eval" / "questions.json"))
    args = ap.parse_args()

    started = datetime.now()
    out = ROOT / "results" / started.strftime("%Y%m%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    # Written first, before any measurement.
    (out / "hypotheses.md").write_text(f"Written at run start: {started:%Y-%m-%d %H:%M:%S}\n\n" + HYPOTHESES,
                                       encoding="utf-8")
    qs = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    sweep = [{"id": sid, "width": w, "sql": SWEEP_SQL.format(states=st, end=end)} for sid, w, st, end in SWEEP]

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

    # 3. Baseline (no auto indexes): the 15 questions and the H2 sweep
    rows = []
    for q in qs:
        b = time_query(q["reference_sql"], args.runs)
        m = matched_rows(q["reference_sql"])
        rows.append({"id": q["id"], "question": q["question"], "rows_matched": m, "pct_matched": 100 * m / n_rows,
                     "before_ms": b["ms"], "before_cost": b["cost"], "before_scan": b["scan"],
                     "before_plan": b["plan_type"], "before_hit": b["hit"], "before_read": b["read"],
                     "before_hit_ratio": b["hit_ratio"]})
        print(f"[3] {q['id']} before: {b['ms']:,.1f} ms  {b['scan']}  ({100 * m / n_rows:.3f}% of rows)")
    sweep_rows = []
    for s in sweep:
        b = time_query(s["sql"], args.runs)
        m = matched_rows(s["sql"])
        sweep_rows.append({"id": s["id"], "width": s["width"], "sql": s["sql"], "rows_matched": m,
                           "pct_matched": 100 * m / n_rows, "before_ms": b["ms"], "before_cost": b["cost"],
                           "before_plan": b["plan_type"], "before_scan": b["scan"],
                           "before_hit": b["hit"], "before_read": b["read"]})
        print(f"[3] {s['id']} ({s['width']}) before: {b['ms']:,.1f} ms  {b['plan_type']}  ({100 * m / n_rows:.3f}% of rows)")

    # 4. Insert cost with 0 auto indexes (H3 point 0)
    ins0 = insert_cost(args.insert_rows)
    insert_curve = [{"n_auto_indexes": 0, "after_building": "(none)", "insert_ms": ins0["median"],
                     "min_ms": ins0["min"], "max_ms": ins0["max"], "auto_index_mb": 0.0}]
    print(f"[4] Insert {args.insert_rows:,} rows with 0 auto indexes: {ins0['median']:,.0f} ms "
          f"(runs {ins0['min']:,.0f}-{ins0['max']:,.0f})")

    # 5. NL accuracy, repeated (temperature cannot be fixed on current Claude models)
    workload = {q["id"]: q["reference_sql"] for q in qs}
    nl_rows, acc_per_repeat, relaxed_per_repeat = [], [], []
    if not args.skip_llm:
        ref_cache = {}
        for rep in range(1, args.nl_repeats + 1):
            n_correct = n_relaxed = 0
            for q in qs:
                rec = {"repeat": rep, "id": q["id"], "question": q["question"], "generated_sql": "",
                       "guard": "", "correct": False, "relaxed_correct": False, "error": ""}
                try:
                    sql = nl2sql.to_sql(q["question"])
                    rec["generated_sql"] = sql
                    g = guard.check(sql)
                    rec["guard"] = "allowed" if g.allowed else f"blocked: {g.reason}"
                    if g.allowed:
                        _, got = db.run_readonly(g.sql, max_rows=100000)
                        if q["id"] not in ref_cache:
                            ref_cache[q["id"]] = db.run_readonly(q["reference_sql"], max_rows=100000)[1]
                        rec["correct"] = normalize(got) == normalize(ref_cache[q["id"]])   # strict (headline)
                        rec["relaxed_correct"] = relaxed_match(got, ref_cache[q["id"]])    # relaxed
                        if rep == 1:
                            workload[q["id"]] = g.sql   # the agent tunes what the LLM actually wrote
                except Exception as e:
                    rec["error"] = f"{type(e).__name__}: {e}"
                n_correct += rec["correct"]
                n_relaxed += rec["relaxed_correct"]
                nl_rows.append(rec)
                print(f"[5] repeat {rep} {q['id']} NL->SQL strict={rec['correct']} relaxed={rec['relaxed_correct']} "
                      f"{rec['error'][:80]}")
            acc_per_repeat.append(n_correct)
            relaxed_per_repeat.append(n_relaxed)
        pd.DataFrame(nl_rows).to_csv(out / "nl_results.csv", index=False)

    # 6. Tuning, in two separate phases (run 1 mixed them; see summary.md):
    #    6a (H2): the agent tunes the 1-week sweep query; the sweep is re-measured with only that index;
    #             then ALL auto indexes are dropped again.
    #    6b (H1, H3): from a clean start, the agent tunes the 15 questions in fixed order (Q1..Q15).
    #             After every index that gets built, the insert cost is measured again (H3).
    workload_order = [q["id"] for q in qs]
    tune_items = [(SWEEP_TUNE_ID, next(s["sql"] for s in sweep if s["id"] == SWEEP_TUNE_ID))]
    tune_items += [(qid, workload[qid]) for qid in workload_order]
    tune_rows = []
    for qid, sql in tune_items:
        in_sweep_phase = qid == SWEEP_TUNE_ID
        p = profiler.profile(sql)
        if p.is_bottleneck:
            r = tuner.tune(sql)
            tune_rows.append({"id": qid, "flagged": True, "flag_reason": p.reason, "decision": r.decision,
                              "columns": ", ".join(r.columns), "est_reduction_pct": r.est_reduction_pct,
                              "index_name": r.index_name, "build_ms": r.build_ms,
                              "index_size_mb": (r.index_size_bytes or 0) / 1e6 if r.decision == "built" else None,
                              "reason": r.reason})
            if r.decision == "built" and not in_sweep_phase:
                ins = insert_cost(args.insert_rows)
                idx_mb = sum(i["size_bytes"] for i in db.existing_indexes()
                             if i["name"].startswith("idx_auto_")) / 1e6
                insert_curve.append({"n_auto_indexes": auto_index_count(), "after_building": r.index_name,
                                     "insert_ms": ins["median"], "min_ms": ins["min"], "max_ms": ins["max"],
                                     "auto_index_mb": idx_mb})
                print(f"[6]   insert with {insert_curve[-1]['n_auto_indexes']} auto indexes: {ins['median']:,.0f} ms")
        else:
            tune_rows.append({"id": qid, "flagged": False, "flag_reason": p.reason,
                              "decision": "not flagged" + (" (index already used)" if not p.seq_scan_on_table else "")})
        print(f"[6] {qid}: {tune_rows[-1]['decision']} {tune_rows[-1].get('columns', '')}")
        if qid == SWEEP_TUNE_ID:
            # H2: re-measure the sweep NOW, while the only auto index is the one tuned for the
            # 1-week sweep query, so every point tests that matching index (or a Seq Scan).
            for s in sweep_rows:
                a = time_query(s["sql"], args.runs)
                s.update({"after_ms": a["ms"], "after_cost": a["cost"], "after_plan": a["plan_type"],
                          "after_scan": a["scan"], "after_hit": a["hit"], "after_read": a["read"],
                          "auto_indexes_present": ", ".join(i["name"] for i in db.existing_indexes()
                                                            if i["name"].startswith("idx_auto_"))})
                s["speedup_x"] = s["before_ms"] / a["ms"] if a["ms"] > 0 else None
                print(f"[6]   sweep {s['id']} after: {a['ms']:,.1f} ms  {a['scan']}")
            # End of the H2 phase: back to a clean start (only the primary key) for the H1 workload.
            dropped_after_sweep = db.drop_auto_indexes()
            print(f"[6] Reset after H2 sweep: dropped {dropped_after_sweep}; now tuning Q1..Q15 from a clean start")
    tune_df = pd.DataFrame(tune_rows)
    for col in ("columns", "est_reduction_pct", "index_name", "build_ms", "index_size_mb"):
        if col not in tune_df:
            tune_df[col] = None
    tune_df.to_csv(out / "tuning_decisions.csv", index=False)
    ins_df = pd.DataFrame(insert_curve)
    ins_df.to_csv(out / "insert_cost_curve.csv", index=False)

    # 7. After
    for r, q in zip(rows, qs):
        a = time_query(q["reference_sql"], args.runs)
        r.update({"after_ms": a["ms"], "after_cost": a["cost"], "after_scan": a["scan"], "after_plan": a["plan_type"],
                  "after_hit": a["hit"], "after_read": a["read"], "after_hit_ratio": a["hit_ratio"]})
        r["speedup_x"] = r["before_ms"] / a["ms"] if a["ms"] > 0 else None
        print(f"[7] {q['id']} after: {a['ms']:,.1f} ms  {a['scan']}")
    df = pd.DataFrame(rows).merge(tune_df[["id", "decision", "columns", "est_reduction_pct"]], on="id", how="left")
    df["actual_cost_reduction_pct"] = (1 - df["after_cost"] / df["before_cost"]) * 100
    df.to_csv(out / "per_query.csv", index=False)

    sw = pd.DataFrame(sweep_rows)   # sweep "after" was measured in step 6, right after tuning S-1w.merge(tune_df[["id", "decision", "est_reduction_pct"]], on="id", how="left")
    sw.to_csv(out / "sweep_h2.csv", index=False)

    # 8. Index overhead
    idx = [i for i in db.existing_indexes() if i["name"].startswith("idx_auto_")]
    idx_bytes = sum(i["size_bytes"] for i in idx)
    print(f"[8] {len(idx)} auto indexes, {idx_bytes / 1e6:,.0f} MB")

    # ---- Hypothesis verdicts (rules from HYPOTHESES) ----
    # H1
    sel = df[df["pct_matched"] < 1.0]
    h1_median = sel["speedup_x"].median() if len(sel) else float("nan")
    h1_slower = sel.loc[sel["after_ms"] > sel["before_ms"], "id"].tolist()
    if len(sel) and h1_median >= 10 and not h1_slower:
        h1 = "SUPPORTED"
    elif len(sel) and h1_median < 2:
        h1 = "REJECTED"
    else:
        h1 = "PARTLY SUPPORTED"
    # H2
    pts = pd.concat([df[["id", "pct_matched", "speedup_x"]], sw[["id", "pct_matched", "speedup_x"]]])
    h2_rho = pts["pct_matched"].rank().corr(pts["speedup_x"].rank())   # Spearman = correlation of ranks
    widest = sw.iloc[-1]
    widest_ok = widest["speedup_x"] <= 1.5 or widest["after_plan"] == "Seq Scan"
    h2 = "SUPPORTED" if h2_rho < 0 and widest_ok else ("REJECTED" if h2_rho >= 0 else "PARTLY SUPPORTED")
    # H3
    n_pts = len(ins_df)
    if n_pts >= 2:
        xs, ys = ins_df["n_auto_indexes"].tolist(), ins_df["insert_ms"].tolist()
        mx, my = statistics.mean(xs), statistics.mean(ys)
        h3_slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
        noise = ins0["max"] - ins0["min"]
        increase = ys[-1] - ys[0]
        h3 = "SUPPORTED" if h3_slope > 0 and increase > noise else ("REJECTED" if increase <= noise else "PARTLY SUPPORTED")
    else:
        h3_slope, noise, increase, h3 = float("nan"), float("nan"), float("nan"), "NOT TESTABLE (no index built)"
    # H4: queries that triggered a build -> estimated cost drop vs measured latency drop
    allpts = pd.concat([df[["id", "before_ms", "after_ms"]], sw[["id", "before_ms", "after_ms"]]])
    h4 = tune_df[tune_df["decision"] == "built"][["id", "index_name", "est_reduction_pct"]].merge(allpts, on="id")
    h4["measured_drop_pct"] = (1 - h4["after_ms"] / h4["before_ms"]) * 100
    h4_mad = (h4["est_reduction_pct"] - h4["measured_drop_pct"]).abs().mean() if len(h4) else float("nan")
    h4.to_csv(out / "hypopg_vs_measured_h4.csv", index=False)

    # ---- Charts ----
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        # H1: before vs after per query
        fig, ax = plt.subplots(figsize=(10, 6))
        y = range(len(df))
        ax.barh([i + 0.2 for i in y], df["before_ms"], height=0.4, label="Before (no indexes)", color="#57524A")
        ax.barh([i - 0.2 for i in y], df["after_ms"], height=0.4, label="After self-tuning", color="#D9480F")
        ax.set_yticks(list(y), df["id"])
        ax.invert_yaxis()
        ax.set_xscale("log")
        ax.set_xlabel("Execution time (ms, log scale)")
        ax.set_title("H1: query latency before vs. after self-tuning")
        ax.legend()
        fig.tight_layout()
        fig.savefig(out / "latency_before_after.png", dpi=150)
        plt.close(fig)

        # H2: selectivity sweep, plan type marked at every point
        markers = {"Seq Scan": "s", "Index Scan": "o", "Index Only Scan": "D", "Bitmap": "^", "other": "x"}
        fig, ax = plt.subplots(figsize=(10, 6))
        ax.plot(sw["pct_matched"], sw["before_ms"], color="#57524A", label="Before (no indexes)")
        ax.plot(sw["pct_matched"], sw["after_ms"], color="#D9480F", label="After self-tuning")
        for col, color in (("before", "#57524A"), ("after", "#D9480F")):
            for ptype, grp in sw.groupby(f"{col}_plan"):
                ax.scatter(grp["pct_matched"], grp[f"{col}_ms"], marker=markers.get(ptype, "x"), s=70,
                           color=color, zorder=3)
        for _, s in sw.iterrows():
            ax.annotate(f"{s['width']}\n{s['after_plan']}", (s["pct_matched"], s["after_ms"]),
                        textcoords="offset points", xytext=(0, -26), ha="center", fontsize=8)
        for ptype, mk in markers.items():
            if ptype in set(sw["before_plan"]) | set(sw["after_plan"]):
                ax.scatter([], [], marker=mk, color="gray", label=f"plan: {ptype}")
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xlabel("Rows matched by the filter (% of table, log scale)")
        ax.set_ylabel("Execution time (ms, log scale)")
        ax.set_title("H2: MAX(customers_out), filter widened from Texas 1 day to 11 states 12 months")
        ax.legend(fontsize=8)
        fig.tight_layout()
        fig.savefig(out / "h2_selectivity_sweep.png", dpi=150)
        plt.close(fig)

        # H3: insert time vs number of indexes
        fig, ax = plt.subplots(figsize=(8, 5))
        ax.errorbar(ins_df["n_auto_indexes"], ins_df["insert_ms"],
                    yerr=[ins_df["insert_ms"] - ins_df["min_ms"], ins_df["max_ms"] - ins_df["insert_ms"]],
                    marker="o", color="#D9480F", capsize=4)
        ax.set_xticks(ins_df["n_auto_indexes"])
        ax.set_xlabel("Number of auto-built indexes on the table")
        ax.set_ylabel(f"Time to insert {args.insert_rows:,} rows (ms, median of 3; bars = min-max)")
        ax.set_title(f"H3: insert cost vs. number of indexes ({n_pts} data points)")
        ax.set_ylim(bottom=0)
        fig.tight_layout()
        fig.savefig(out / "h3_insert_cost.png", dpi=150)
        plt.close(fig)

        # H4: HypoPG estimate vs measured
        if len(h4):
            fig, ax = plt.subplots(figsize=(6, 6))
            ax.scatter(h4["est_reduction_pct"], h4["measured_drop_pct"], color="#D9480F", s=60)
            for _, r in h4.iterrows():
                ax.annotate(r["id"], (r["est_reduction_pct"], r["measured_drop_pct"]),
                            textcoords="offset points", xytext=(5, 5), fontsize=8)
            ax.plot([0, 100], [0, 100], linestyle="--", color="gray", label="y = x (perfect estimate)")
            ax.set_xlim(0, 105)
            ax.set_ylim(min(0, h4["measured_drop_pct"].min() - 5), 105)
            ax.set_xlabel("HypoPG estimated cost drop (%)")
            ax.set_ylabel("Measured latency drop (%)")
            ax.set_title("H4: HypoPG estimate vs. measured result")
            ax.legend()
            fig.tight_layout()
            fig.savefig(out / "h4_hypopg_vs_measured.png", dpi=150)
            plt.close(fig)
    except Exception as e:  # charts are optional
        print("Chart skipped:", e)

    # ---- Summary ----
    n_flagged = int(tune_df["flagged"].sum())
    n_built = int((tune_df["decision"] == "built").sum())
    total_before, total_after = df["before_ms"].sum(), df["after_ms"].sum()
    def acc_text(per_repeat: list[int]) -> str:
        n_q = len(qs)
        return (f"mean **{statistics.mean(per_repeat):.1f}/{n_q}** ({100 * statistics.mean(per_repeat) / n_q:.0f}%), "
                f"range {min(per_repeat)}-{max(per_repeat)} over {len(per_repeat)} repeats "
                f"(per repeat: {', '.join(map(str, per_repeat))})")
    if acc_per_repeat:
        acc, acc_relaxed = acc_text(acc_per_repeat), acc_text(relaxed_per_repeat)
        nl_df = pd.DataFrame(nl_rows)
        mark = lambda s: "".join("✓" if v else "✗" for v in s)   # one mark per repeat
        nl_table = (nl_df.groupby("id", sort=False)
                    .agg(strict=("correct", mark), relaxed=("relaxed_correct", mark))
                    .reset_index().to_markdown(index=False))
    else:
        acc = acc_relaxed = "skipped (--skip-llm)"
        nl_table = "(skipped)"
    built = tune_df[tune_df["decision"] == "built"]
    ins_last = insert_curve[-1]
    lines = [
        "# AutoIndex-NL evaluation",
        f"Run: {started:%Y-%m-%d %H:%M}  ·  table rows: {n_rows:,}  ·  table size: {table_bytes / 1e6:,.0f} MB  ·  "
        f"runs per query: {args.runs} (median, after a warm-up run)",
        "",
        HYPOTHESES,
        "## Procedure (run 2)",
        "- Run 1 (results/20261130_144559) mixed the experiments: the H2 sweep index was still present while the H1",
        "  workload was tuned, so most questions used it and were never flagged. Run 2 separates the phases:",
        f"- Phase H2: the agent tuned {SWEEP_TUNE_ID}; the sweep was re-measured with only that index; then all auto "
        f"indexes were dropped ({', '.join(dropped_after_sweep) or 'none'}).",
        f"- Phase H1/H3: from a clean start (primary key only), the agent tuned the questions in this fixed order: "
        f"{', '.join(workload_order)} (SQL written by the LLM in NL repeat 1 where it passed the guard, otherwise the "
        f"reference SQL).",
        "- The agent's rule is unchanged: it only reacts to a Seq Scan with cost > 5,000 or time > 150 ms.",
        "",
        "## Results per hypothesis",
        f"- **H1: {h1}.** {len(sel)} of {len(df)} queries match < 1% of rows; their median speed-up is "
        f"**{h1_median:,.1f}x**; slower after tuning: {', '.join(h1_slower) or 'none'}.",
        f"- **H2: {h2}.** Spearman rank correlation (% matched vs. speed-up, {len(pts)} queries) = **{h2_rho:+.2f}**. "
        f"Widest sweep window ({widest['width']}, {widest['pct_matched']:.2f}% of rows): speed-up "
        f"{widest['speedup_x']:,.2f}x, plan after tuning: {widest['after_plan']}.",
        f"- **H3: {h3}.** {n_pts} data points (0 to {int(ins_df['n_auto_indexes'].max())} auto indexes). "
        f"Insert time {ins0['median']:,.0f} ms → {ins_last['insert_ms']:,.0f} ms "
        f"(slope {h3_slope:,.1f} ms per extra index; noise at 0 indexes {noise:,.0f} ms).",
        f"- **H4 (descriptive):** {len(h4)} builds; mean |estimated − measured| = **{h4_mad:,.1f} percentage points**.",
        "",
        "## H2 sweep (which plan / index each point used)",
        sw[["id", "width", "rows_matched", "pct_matched", "before_ms", "after_ms", "speedup_x", "before_plan",
            "after_plan", "after_scan", "auto_indexes_present"]].round(3).to_markdown(index=False),
        "",
        "## H3 insert cost after each index",
        ins_df.round(1).to_markdown(index=False),
        "",
        "## H4 HypoPG estimate vs. measured",
        h4.round(1).to_markdown(index=False) if len(h4) else "(no builds)",
        "",
        "## Speed (15 questions)",
        f"- Total time for {len(df)} queries: **{total_before:,.1f} ms before → {total_after:,.1f} ms after** "
        f"({total_before / total_after:,.1f}x faster)" if total_after else "",
        f"- Median per-query speed-up: **{df['speedup_x'].median():,.1f}x**",
        f"- Queries using a full table scan: {int((df['before_plan'] == 'Seq Scan').sum())} before → "
        f"{int((df['after_plan'] == 'Seq Scan').sum())} after",
        f"- Pages not in PostgreSQL's cache: {int(df['before_read'].sum()):,} before → {int(df['after_read'].sum()):,} after",
        f"- Pages touched (in + not in PostgreSQL's cache): {int(df['before_hit'].sum() + df['before_read'].sum()):,} before → "
        f"{int(df['after_hit'].sum() + df['after_read'].sum()):,} after",
        f"- Buffer cache hit ratio, hit / (hit + read), all queries: "
        f"{overall_hit_ratio(df['before_hit'], df['before_read'])} before → "
        f"{overall_hit_ratio(df['after_hit'], df['after_read'])} after",
        f"- Queries that got SLOWER after tuning: {int((df['after_ms'] > df['before_ms']).sum())} "
        f"({', '.join(df.loc[df['after_ms'] > df['before_ms'], 'id']) or 'none'})",
        f"- HypoPG estimate vs. planner cost with the real index, for queries that triggered a build: "
        + (", ".join(f"{r.id}: est {r.est_reduction_pct:.1f}% / planner {r.actual_cost_reduction_pct:.1f}%"
                     for r in df[df['decision'] == 'built'].itertuples()) or "n/a"),
        "",
        "## Trust",
        f"- Guardrail: blocked **{blocked}/{len(UNSAFE)}** unsafe statements, allowed **{allowed}/{len(qs)}** safe SELECTs",
        f"- NL→SQL accuracy, STRICT (headline; result exactly equals the reference): {acc}",
        f"- NL→SQL accuracy, RELAXED (defined after run 1: same number of rows, and every reference row's values "
        f"appear together in one row of the LLM result; extra columns allowed; times compared in UTC): {acc_relaxed}",
        "",
        "NL→SQL per question (one mark per repeat):",
        "",
        nl_table,
        "",
        "## Tuning decisions",
        f"- Flagged as bottlenecks: {n_flagged}/{len(tune_df)}  ·  indexes built: {n_built}",
        "",
        "## Cost",
        f"- Auto indexes: {len(idx)}, total size **{idx_bytes / 1e6:,.1f} MB** ({100 * idx_bytes / table_bytes:,.0f}% of table size)",
        f"- Total build time: {built['build_ms'].sum() / 1000 if len(built) else 0:,.1f} s",
        f"- Inserting {args.insert_rows:,} rows (median of 3, rolled back): **{ins0['median']:,.0f} ms with 0 auto indexes → "
        f"{ins_last['insert_ms']:,.0f} ms with {ins_last['n_auto_indexes']}** ({(ins_last['insert_ms'] / ins0['median'] - 1) * 100:+.0f}%)",
        "",
        "## Per query",
        df[["id", "pct_matched", "before_ms", "after_ms", "speedup_x", "after_scan", "decision"]].round(3)
        .to_markdown(index=False),
        "",
        "## Indexes built",
        built[["id", "columns", "est_reduction_pct", "build_ms", "index_size_mb"]].round(1).to_markdown(index=False)
        if len(built) else "(none)",
    ]
    (out / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"\nDone. Results in {out}/  (open summary.md)")


if __name__ == "__main__":
    main()
