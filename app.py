"""Streamlit front end.  Run:  streamlit run app.py"""
import pandas as pd
import streamlit as st

from autoindex import db, pipeline

st.set_page_config(page_title="AutoIndex-NL", layout="wide")
st.title("AutoIndex-NL")
st.caption("Ask about U.S. power outages in plain English. The database tunes its own indexes as you go.")

with st.sidebar:
    mode = st.radio("Input", ["Ask in English", "Write SQL"], help="'Write SQL' works without an API key.")
    auto_tune = st.checkbox("Self-tuning on", value=True)
    st.divider()
    st.subheader("Indexes on the table")
    for idx in db.existing_indexes():
        st.write(f"`{idx['name']}` ({', '.join(idx['columns'])}) · {idx['size_bytes'] / 1e6:,.1f} MB")
    if st.button("Reset: drop auto indexes"):
        dropped = db.drop_auto_indexes()
        st.success(f"Dropped {len(dropped)} index(es).")
        st.rerun()

examples = [
    "What was the peak number of customers without power in Cook County, Illinois during July 2025?",
    "What was the largest single-county outage in Florida during September 2025?",
    "How many snapshots in Texas had more than 10,000 customers out?",
]

if mode == "Ask in English":
    question = st.text_input("Your question", placeholder=examples[0])
    st.caption("Examples: " + " · ".join(f"“{e}”" for e in examples))
    go = st.button("Ask", type="primary")
    if go and question:
        with st.spinner("Translating, checking, running and profiling..."):
            st.session_state["res"] = pipeline.ask(question, auto_tune)
else:
    sql_in = st.text_area("SQL", height=120, value=(
        "SELECT MAX(customers_out) FROM county_outage_events\n"
        "WHERE state = 'Illinois' AND county_name = 'Cook'\n"
        "  AND timestamp >= '2025-07-01' AND timestamp < '2025-08-01'"))
    if st.button("Run", type="primary"):
        with st.spinner("Checking, running and profiling..."):
            st.session_state["res"] = pipeline.run_sql(sql_in, auto_tune=auto_tune)

res = st.session_state.get("res")
if res:
    if res.sql:
        st.subheader("1 · SQL")
        st.code(res.sql, language="sql")
    st.subheader("2 · Safety check")
    if res.allowed:
        st.success(res.guard_reason)
    elif res.guard_reason:
        st.error(f"Blocked: {res.guard_reason}")
    if res.error:
        st.error(res.error)

    if res.allowed and res.profile:
        st.subheader("3 · Results")
        st.dataframe(pd.DataFrame(res.rows, columns=res.columns), width="stretch")

        p = res.profile
        st.subheader("4 · Performance profile")
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Execution time", f"{p.execution_ms:,.1f} ms")
        c2.metric("Planner cost", f"{p.total_cost:,.0f}")
        c3.metric("Pages in PostgreSQL's cache", f"{p.shared_hit_blocks:,}")
        c4.metric("Pages not in PostgreSQL's cache", f"{p.shared_read_blocks:,}")
        c5.metric("Cache hit ratio", "n/a" if p.hit_ratio is None else f"{p.hit_ratio:.1%}")
        st.write(f"**Scan:** {p.scan_summary}  ·  **Verdict:** {p.reason}")
        with st.expander("Full EXPLAIN plan (JSON)"):
            st.json(p.plan)

        st.subheader("5 · Tuning agent")
        t = res.tuning
        if t is None:
            st.info("Not a bottleneck, so no tuning needed." if not p.is_bottleneck else "Self-tuning is off.")
        else:
            st.write(f"**Candidate index columns:** {', '.join(t.columns) or 'none'}")
            if t.est_cost_before is not None:
                st.write(f"**HypoPG test:** estimated cost {t.est_cost_before:,.0f} → {t.est_cost_after:,.0f} "
                         f"({t.est_reduction_pct:.0f}% lower)")
            if t.decision == "built":
                st.success(f"Built `{t.index_name}` in {t.build_ms / 1000:,.1f} s "
                           f"({t.index_size_bytes / 1e6:,.1f} MB). Run the question again to see the speed-up.")
            else:
                st.warning(f"{t.decision.capitalize()}: {t.reason}")

with st.expander("Tuning log (last 20 decisions)"):
    with db.connect() as conn:
        log = pd.read_sql("SELECT logged_at, decision, candidate_columns, est_reduction_pct, index_name, "
                          "round(build_ms) AS build_ms, reason FROM autoindex_log ORDER BY id DESC LIMIT 20", conn)
    st.dataframe(log, width="stretch")
