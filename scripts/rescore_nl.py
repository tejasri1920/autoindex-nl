"""Re-score a saved NL->SQL run with both metrics (strict and relaxed), without new LLM calls.

It re-runs each saved, guard-approved SQL query and compares it with the reference answer.
Usage: python scripts/rescore_nl.py results/20261130_144559
Writes <run>/nl_rescored.csv and prints a per-question table.
"""
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from autoindex import db, guard  # noqa: E402
from evaluate import normalize, relaxed_match  # noqa: E402


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")   # Windows console: allow the check marks
    run = Path(sys.argv[1])
    nl = pd.read_csv(run / "nl_results.csv").fillna("")
    refs = {q["id"]: q["reference_sql"] for q in json.loads((ROOT / "eval" / "questions.json").read_text(encoding="utf-8"))}
    ref_rows = {qid: db.run_readonly(sql, max_rows=100000)[1] for qid, sql in refs.items()}
    strict, relaxed = [], []
    for r in nl.itertuples():
        g = guard.check(r.generated_sql)
        if not g.allowed:
            strict.append(False), relaxed.append(False)
            continue
        got = db.run_readonly(g.sql, max_rows=100000)[1]
        strict.append(normalize(got) == normalize(ref_rows[r.id]))
        relaxed.append(relaxed_match(got, ref_rows[r.id]))
    nl["strict_rescored"], nl["relaxed_correct"] = strict, relaxed
    nl.to_csv(run / "nl_rescored.csv", index=False)
    mark = lambda s: "".join("✓" if v else "✗" for v in s)
    table = nl.groupby("id", sort=False).agg(strict=("strict_rescored", mark), relaxed=("relaxed_correct", mark))
    print(table.to_markdown())
    per_rep = nl.groupby("repeat")[["strict_rescored", "relaxed_correct"]].sum()
    print(per_rep.to_markdown())


if __name__ == "__main__":
    main()
