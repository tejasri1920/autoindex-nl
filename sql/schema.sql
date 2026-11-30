-- AutoIndex-NL schema
-- Run once on an empty database: psql -d outages -f sql/schema.sql

CREATE EXTENSION IF NOT EXISTS hypopg;

-- Main table. On purpose, ONLY the primary key is indexed: the tuning agent adds the rest.
-- Columns follow the ORNL EAGLE-I county outage files (fips_code, county, state,
-- customers_out, run_start_time). customers_tracked comes from MCC.csv (customers per county).
-- utility_name is not in the historical files, so it is left out of this version.
CREATE TABLE IF NOT EXISTS county_outage_events (
    record_id          BIGSERIAL PRIMARY KEY,
    timestamp          TIMESTAMPTZ  NOT NULL,      -- start of the 15-minute collection run (UTC)
    state              VARCHAR(50)  NOT NULL,      -- full state name, e.g. 'Illinois'
    county_name        VARCHAR(100) NOT NULL,      -- e.g. 'Cook'
    fips_code          VARCHAR(5)   NOT NULL,      -- 5-digit county FIPS code, e.g. '17031'
    customers_out      INTEGER      NOT NULL,      -- customers without power in this snapshot
    customers_tracked  INTEGER,                    -- total customers in the county (from MCC.csv)
    source             VARCHAR(12)  NOT NULL DEFAULT 'historical'
);

-- Log of every decision the tuning agent makes (used by the app and the evaluation).
CREATE TABLE IF NOT EXISTS autoindex_log (
    id                 BIGSERIAL PRIMARY KEY,
    logged_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    query_sql          TEXT        NOT NULL,
    candidate_columns  TEXT,
    est_cost_before    DOUBLE PRECISION,
    est_cost_after     DOUBLE PRECISION,
    est_reduction_pct  DOUBLE PRECISION,
    decision           TEXT        NOT NULL,   -- built / rejected / skipped
    reason             TEXT,
    index_name         TEXT,
    build_ms           DOUBLE PRECISION,
    index_size_bytes   BIGINT
);
