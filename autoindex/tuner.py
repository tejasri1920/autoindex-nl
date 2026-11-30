"""Stage 4 - The tuning agent.

For a query flagged as a bottleneck:
  1. Propose: read the WHERE/JOIN columns from the SQL syntax tree and design a
     composite B-Tree index (equality columns first, one range column last).
  2. Test: create it as a HYPOTHETICAL index with HypoPG (planner memory only: no disk,
     no locks) and compare the planner's estimated cost with and without it.
  3. Decide: if the estimated cost drops by more than 50%, build the real index with
     CREATE INDEX CONCURRENTLY (other users can keep reading). Otherwise discard it.
Every decision is written to the autoindex_log table.
"""
import time
from dataclasses import dataclass, field
import sqlglot
from sqlglot import exp
from . import config, db

_EQUALITY = (exp.EQ, exp.In)
_RANGE = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)


@dataclass
class TuneResult:
    decision: str                       # built / rejected / skipped
    reason: str
    columns: list[str] = field(default_factory=list)
    est_cost_before: float | None = None
    est_cost_after: float | None = None
    est_reduction_pct: float | None = None
    index_name: str | None = None
    build_ms: float | None = None
    index_size_bytes: int | None = None


def _bare_column(node, valid: set[str]) -> str | None:
    """Return the column name if node is a plain column of our table (not inside a function)."""
    if isinstance(node, exp.Column) and node.name.lower() in valid:
        return node.name.lower()
    return None


def candidate_columns(sql: str) -> tuple[list[str], list[str]]:
    """Return (equality_columns, range_columns) found in WHERE and JOIN conditions."""
    valid = {c for c, _ in db.table_columns()} - {"record_id"}
    tree = sqlglot.parse_one(sql, read="postgres")
    eq_cols, range_cols = [], []

    conditions = [w.this for w in tree.find_all(exp.Where)]
    conditions += [j.args["on"] for j in tree.find_all(exp.Join) if j.args.get("on")]

    for cond in conditions:
        for node in cond.walk():
            if isinstance(node, _EQUALITY):
                for side in (node.this, node.args.get("expression")):
                    col = _bare_column(side, valid)
                    if col and col not in eq_cols:
                        eq_cols.append(col)
            elif isinstance(node, _RANGE):
                for side in (node.this, node.args.get("expression")):
                    col = _bare_column(side, valid)
                    if col and col not in range_cols:
                        range_cols.append(col)
    range_cols = [c for c in range_cols if c not in eq_cols]
    return eq_cols, range_cols


def design_index(sql: str) -> list[str]:
    """Composite B-Tree key: equality columns first, then ONE range column (max 3 columns).
    Columns after a range column cannot narrow a B-Tree search, so only one range column is used."""
    eq_cols, range_cols = candidate_columns(sql)
    cols = eq_cols[:2] if range_cols else eq_cols[:3]
    if range_cols:
        cols = cols + [range_cols[0]]
    return cols


def _covered(cols: list[str]) -> str | None:
    """Name of an existing index whose leading columns already match the candidate."""
    for idx in db.existing_indexes():
        if idx["columns"][: len(cols)] == cols:
            return idx["name"]
    return None


def _index_name(cols: list[str]) -> str:
    return ("idx_auto_" + "_".join(cols))[:63]


def _log(sql: str, r: TuneResult) -> None:
    with db.connect(autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO autoindex_log (query_sql, candidate_columns, est_cost_before,
               est_cost_after, est_reduction_pct, decision, reason, index_name, build_ms,
               index_size_bytes) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (sql, ", ".join(r.columns) or None, r.est_cost_before, r.est_cost_after,
             r.est_reduction_pct, r.decision, r.reason, r.index_name, r.build_ms,
             r.index_size_bytes),
        )


def _plan_cost(cur, sql: str) -> tuple[float, dict]:
    cur.execute(f"EXPLAIN (FORMAT JSON) {sql}")
    plan = cur.fetchone()[0]
    plan = plan[0] if isinstance(plan, list) else plan
    return float(plan["Plan"]["Total Cost"]), plan


def _uses_index(plan_node: dict, name_part: str) -> bool:
    if name_part in (plan_node.get("Index Name") or ""):
        return True
    return any(_uses_index(c, name_part) for c in plan_node.get("Plans", []) or [])


def tune(sql: str, build: bool = True, log: bool = True) -> TuneResult:
    cols = design_index(sql)
    if not cols:
        r = TuneResult("skipped", "No plain column filters to index (e.g. no WHERE clause, "
                                  "or columns are wrapped in functions).")
        if log:
            _log(sql, r)
        return r

    existing = _covered(cols)
    if existing:
        r = TuneResult("skipped", f"Already covered by index {existing}.", cols, index_name=existing)
        if log:
            _log(sql, r)
        return r

    col_list = ", ".join(cols)
    # HypoPG indexes live only in this session, so test on ONE connection.
    with db.connect(autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT hypopg_reset()")
        cost_before, _ = _plan_cost(cur, sql)
        cur.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s)",
                    (f"CREATE INDEX ON {config.TABLE} USING btree ({col_list})",))
        _, hypo_name = cur.fetchone()
        cost_after, plan_after = _plan_cost(cur, sql)
        used = _uses_index(plan_after["Plan"], hypo_name)
        cur.execute("SELECT hypopg_reset()")

    reduction = (1 - cost_after / cost_before) if cost_before > 0 else 0.0
    r = TuneResult("rejected", "", cols, cost_before, cost_after, round(reduction * 100, 1))

    if not used:
        r.reason = "Planner would not use this index."
    elif reduction <= config.MIN_REDUCTION:
        r.reason = (f"Estimated cost drop {reduction:.0%} is not above "
                    f"{config.MIN_REDUCTION:.0%}; discarded.")
    elif not build:
        r.decision, r.reason = "approved", f"Estimated cost drop {reduction:.0%} (build skipped)."
    else:
        name = _index_name(cols)
        t0 = time.perf_counter()
        with db.connect(autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" '
                        f"ON {config.TABLE} USING btree ({col_list})")
            cur.execute("SELECT pg_relation_size(%s::regclass)", (name,))
            size = cur.fetchone()[0]
        r.decision = "built"
        r.reason = f"Estimated cost drop {reduction:.0%} > {config.MIN_REDUCTION:.0%}."
        r.index_name, r.build_ms, r.index_size_bytes = name, (time.perf_counter() - t0) * 1000, size

    if log:
        _log(sql, r)
    return r
