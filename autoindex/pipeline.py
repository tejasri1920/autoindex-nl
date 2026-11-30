"""The closed loop: question -> SQL -> guard -> run + profile -> tune."""
from dataclasses import dataclass, field
from . import db, guard, nl2sql, profiler, tuner


@dataclass
class RunResult:
    question: str | None
    sql: str
    allowed: bool
    guard_reason: str
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    profile: profiler.Profile | None = None
    tuning: tuner.TuneResult | None = None
    error: str | None = None


def run_sql(sql: str, question: str | None = None, auto_tune: bool = True) -> RunResult:
    g = guard.check(sql)                                   # Stage 2
    res = RunResult(question, sql, g.allowed, g.reason)
    if not g.allowed:
        return res
    try:
        res.columns, res.rows = db.run_readonly(g.sql)     # results for the user
        res.profile = profiler.profile(g.sql)              # Stage 3
        if auto_tune and res.profile.is_bottleneck:        # Stage 4
            res.tuning = tuner.tune(g.sql)
    except Exception as e:  # show the error in the app instead of crashing
        res.error = f"{type(e).__name__}: {e}"
    return res


def ask(question: str, auto_tune: bool = True) -> RunResult:
    try:
        sql = nl2sql.to_sql(question)                      # Stage 1
    except Exception as e:
        return RunResult(question, "", False, "", error=f"LLM error: {type(e).__name__}: {e}")
    return run_sql(sql, question, auto_tune)
