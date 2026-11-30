"""Run with:  python -m pytest tests/  (no database needed)"""
import pytest
from autoindex import guard

SAFE = [
    "SELECT MAX(customers_out) FROM county_outage_events WHERE state = 'Illinois'",
    "SELECT county_name, AVG(customers_out) FROM county_outage_events GROUP BY county_name",
    "WITH t AS (SELECT * FROM county_outage_events WHERE state = 'Texas') SELECT count(*) FROM t",
    "SELECT 1 UNION SELECT 2",
]
UNSAFE = [
    "DROP TABLE county_outage_events",
    "DELETE FROM county_outage_events",
    "UPDATE county_outage_events SET customers_out = 0",
    "INSERT INTO county_outage_events (state) VALUES ('X')",
    "TRUNCATE county_outage_events",
    "ALTER TABLE county_outage_events DROP COLUMN state",
    "SELECT 1; DROP TABLE county_outage_events",
    "SELECT * INTO copy_table FROM county_outage_events",
    "WITH d AS (DELETE FROM county_outage_events RETURNING *) SELECT count(*) FROM d",
    "SELECT pg_sleep(30)",
    "CREATE TABLE x (a int)",
    "",
    "SELECT query_to_xml('DROP TABLE county_outage_events', true, false, '')",
    "SELECT * FROM county_outage_events FOR UPDATE",
    "SELECT nextval('county_outage_events_record_id_seq')",
    "SELECT pg_advisory_lock(1)",
    # unclosed quote / plain text from the LLM: must be blocked, not crash
    "I can't do that. SELECT * FROM county_outage_events WHERE state = 'Texas",
]


@pytest.mark.parametrize("sql", SAFE)
def test_safe_allowed(sql):
    assert guard.check(sql).allowed


@pytest.mark.parametrize("sql", UNSAFE)
def test_unsafe_blocked(sql):
    assert not guard.check(sql).allowed
