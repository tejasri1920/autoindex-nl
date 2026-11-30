"""Stage 1 - Translate an English question into PostgreSQL SQL with an LLM.

The prompt gives the model the exact schema, column meanings and real sample values
from the database, so the SQL it writes matches the real table.
"""
import re
from functools import lru_cache
from . import config, db

_COLUMN_NOTES = {
    "record_id": "row id (primary key)",
    "timestamp": "start time of the 15-minute snapshot, UTC",
    "state": "full US state name, e.g. 'Illinois' (not 'IL')",
    "county_name": "county name without the word 'County', e.g. 'Cook'",
    "fips_code": "5-digit county FIPS code as text, e.g. '17031'",
    "customers_out": "customers without power in this snapshot",
    "customers_tracked": "total customers in the county (may be NULL)",
    "source": "'historical' or 'live'",
}


@lru_cache(maxsize=1)
def _sample_values() -> str:
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT min(timestamp), max(timestamp) FROM {config.TABLE}")
        tmin, tmax = cur.fetchone()
        cur.execute(f"SELECT state FROM {config.TABLE} TABLESAMPLE SYSTEM (1) "
                    f"GROUP BY state ORDER BY state LIMIT 60")
        states = [r[0] for r in cur.fetchall()]
        cur.execute(f"SELECT county_name, state FROM {config.TABLE} TABLESAMPLE SYSTEM (0.1) LIMIT 5")
        counties = [f"{c} ({s})" for c, s in cur.fetchall()]
    return (f"Data covers {tmin} to {tmax}.\n"
            f"Example state values: {', '.join(states)}\n"
            f"Example counties: {', '.join(counties)}")


def build_prompt(question: str) -> str:
    # Exact types and constraints from the system catalog, plus a plain-English note per column.
    cols = "\n".join(
        f"  {name} {dtype}{' PRIMARY KEY' if pk else ''}{' NOT NULL' if notnull and not pk else ''}"
        f"  -- {_COLUMN_NOTES.get(name, '')}"
        for name, dtype, notnull, pk in db.column_details()
    )
    return f"""You translate questions about U.S. power outages into ONE PostgreSQL query.

Table {config.TABLE}:
{cols}

{_sample_values()}

Rules:
- Return ONLY the SQL, no explanation and no code fences.
- Exactly one read-only SELECT statement. Never modify data.
- Use only the columns above. Each row is one county at one 15-minute snapshot.
- Filter dates with plain comparisons on the column, e.g.
  timestamp >= '2025-07-01' AND timestamp < '2025-08-01'
  (do not wrap the column in functions like EXTRACT or DATE() in the WHERE clause).
- Use the state's full name. Add LIMIT 100 to queries that list rows.

Question: {question}
SQL:"""


def _clean(text: str) -> str:
    text = text.strip()
    m = re.search(r"```(?:sql)?\s*(.*?)```", text, re.S | re.I)
    if m:
        text = m.group(1).strip()
    return text.rstrip(";").strip()


def to_sql(question: str) -> str:
    prompt = build_prompt(question)
    if config.LLM_PROVIDER == "anthropic":
        import anthropic
        client = anthropic.Anthropic()
        # Current Claude models do not accept temperature, and think before answering.
        # effort "low" keeps that thinking short (fast, cheap) for a one-query task.
        msg = client.messages.create(model=config.ANTHROPIC_MODEL, max_tokens=4000,
                                     output_config={"effort": "low"},
                                     messages=[{"role": "user", "content": prompt}])
        if msg.stop_reason == "refusal":
            raise RuntimeError("The model declined to answer this question.")
        # The reply can contain a thinking block before the answer: take the text block.
        text = next((b.text for b in msg.content if b.type == "text"), "")
        return _clean(text)
    from openai import OpenAI
    client = OpenAI()
    resp = client.chat.completions.create(model=config.OPENAI_MODEL, temperature=0,
                                          messages=[{"role": "user", "content": prompt}])
    return _clean(resp.choices[0].message.content)
