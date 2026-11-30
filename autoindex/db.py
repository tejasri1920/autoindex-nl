"""Database helpers.

Two kinds of connections:
  * read-only: runs user queries inside a READ ONLY transaction with a timeout
    (a second safety layer behind the sqlglot guard).
  * admin (autocommit): used only by the tuning agent, for HypoPG and CREATE INDEX CONCURRENTLY.
"""
import json
import psycopg
from . import config


def connect(autocommit: bool = False) -> psycopg.Connection:
    return psycopg.connect(config.DATABASE_URL, autocommit=autocommit)


def run_readonly(sql: str, max_rows: int = config.MAX_RESULT_ROWS):
    """Run a (guarded) SELECT in a read-only transaction. Returns (columns, rows)."""
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(config.STATEMENT_TIMEOUT_MS)}")
        # Server-side cursor: only max_rows rows are sent to Python, so a query like
        # SELECT * on 25M rows cannot fill the app's memory.
        with conn.cursor(name="user_query") as cur:
            cur.execute(sql)
            cols = [d.name for d in cur.description] if cur.description else []
            rows = cur.fetchmany(max_rows) if cur.description else []
        conn.rollback()
    return cols, rows


def explain(sql: str, analyze: bool = True) -> dict:
    """Return the JSON plan of a query.

    analyze=True  -> EXPLAIN (ANALYZE, BUFFERS): the query really runs; actual times.
    analyze=False -> plain EXPLAIN: estimates only (needed for HypoPG, which only
                     affects the planner, not execution).
    """
    opts = "ANALYZE, BUFFERS, FORMAT JSON" if analyze else "FORMAT JSON"
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(config.STATEMENT_TIMEOUT_MS)}")
            cur.execute(f"EXPLAIN ({opts}) {sql}")
            plan = cur.fetchone()[0]
        conn.rollback()
    if isinstance(plan, str):
        plan = json.loads(plan)
    return plan[0]


def table_columns(table: str = config.TABLE) -> list[tuple[str, str]]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = %s ORDER BY ordinal_position", (table,))
        return cur.fetchall()


def column_details(table: str = config.TABLE) -> list[tuple[str, str, bool, bool]]:
    """(name, exact type, NOT NULL?, primary key?) for each column, from the system catalog."""
    q = """
    SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
           EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = a.attrelid
                   AND i.indisprimary AND a.attnum = ANY(i.indkey))
    FROM pg_attribute a
    WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
    ORDER BY a.attnum
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute(q, (table,))
        return cur.fetchall()


def existing_indexes(table: str = config.TABLE) -> list[dict]:
    """Real indexes on the table: name, ordered column list, size."""
    q = """
    SELECT i.relname,
           array_agg(a.attname ORDER BY k.ord) AS cols,
           pg_relation_size(i.oid) AS size_bytes
    FROM pg_index x
    JOIN pg_class t ON t.oid = x.indrelid
    JOIN pg_class i ON i.oid = x.indexrelid
    CROSS JOIN LATERAL unnest(x.indkey) WITH ORDINALITY AS k(attnum, ord)
    JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
    WHERE t.relname = %s
      AND x.indisvalid          -- ignore broken indexes left by a failed CREATE INDEX CONCURRENTLY
    GROUP BY i.relname, i.oid
    ORDER BY i.relname
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute(q, (table,))
        return [{"name": r[0], "columns": list(r[1]), "size_bytes": r[2]} for r in cur.fetchall()]


def drop_auto_indexes(table: str = config.TABLE) -> list[str]:
    """Drop every index the agent created (names start with idx_auto_). For resets/evaluation."""
    dropped = []
    with connect(autocommit=True) as conn, conn.cursor() as cur:
        for idx in existing_indexes(table):
            if idx["name"].startswith("idx_auto_"):
                cur.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{idx["name"]}"')
                dropped.append(idx["name"])
    return dropped
