"""Stage 2 - Security guardrail.

Parses the SQL into a syntax tree with sqlglot and allows it only if it is a single,
read-only SELECT. Checking the tree (not keywords in the text) means tricks like
comments, odd spacing or a second statement after ';' cannot slip through.
"""
from dataclasses import dataclass
import sqlglot
from sqlglot import exp

# Statement types that change data (DML) or structure (DDL), or are otherwise unsafe.
_BLOCKED_NODE_NAMES = {
    "Insert", "Update", "Delete", "Merge", "Drop", "Alter", "AlterTable", "AlterColumn",
    "Create", "TruncateTable", "Command", "Grant", "Revoke", "Copy", "Set", "Use",
    "Transaction", "Commit", "Rollback", "Into", "LoadData", "Pragma",
    "Lock",  # SELECT ... FOR UPDATE / FOR SHARE (row locks)
}

# Functions that could cause side effects or read the server's files.
_BLOCKED_FUNCTIONS = {
    "pg_sleep", "pg_terminate_backend", "pg_cancel_backend", "pg_read_file",
    "pg_read_binary_file", "pg_ls_dir", "lo_import", "lo_export", "dblink", "dblink_exec",
    "set_config", "pg_reload_conf", "pg_rotate_logfile", "hypopg_create_index", "hypopg_reset",
    # run a SQL string given as text (would hide a statement from the syntax-tree check)
    "query_to_xml", "query_to_xml_and_xmlschema", "query_to_xmlschema", "cursor_to_xml",
    # change sequences, large objects, locks or send messages
    "nextval", "setval", "lo_unlink", "lo_create", "pg_notify",
    "pg_advisory_lock", "pg_advisory_xact_lock", "pg_try_advisory_lock", "pg_advisory_lock_shared",
}


@dataclass
class GuardResult:
    allowed: bool
    reason: str
    sql: str = ""  # normalized SQL when allowed


def check(sql: str) -> GuardResult:
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        return GuardResult(False, "Empty query.")
    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except Exception as e:  # fail closed: anything we cannot parse (bad tokens, plain text) is blocked
        return GuardResult(False, f"Could not parse SQL: {str(e).splitlines()[0]}")

    if len(statements) != 1:
        return GuardResult(False, f"Exactly one statement is allowed (found {len(statements)}).")

    tree = statements[0]
    # Root must be a SELECT (or a UNION/INTERSECT/EXCEPT of SELECTs, possibly with a CTE).
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        return GuardResult(False, f"Only SELECT queries are allowed (got {type(tree).__name__.upper()}).")

    for node in tree.walk():
        name = type(node).__name__
        if name in _BLOCKED_NODE_NAMES:
            return GuardResult(False, f"Blocked operation inside query: {name.upper()}.")
        if isinstance(node, exp.Func):
            fname = (node.name or node.sql_name() or "").lower()
            if fname in _BLOCKED_FUNCTIONS:
                return GuardResult(False, f"Blocked function: {fname}().")
        if isinstance(node, exp.Anonymous) and str(node.this).lower() in _BLOCKED_FUNCTIONS:
            return GuardResult(False, f"Blocked function: {node.this}().")

    return GuardResult(True, "Read-only SELECT: allowed.", tree.sql(dialect="postgres"))
