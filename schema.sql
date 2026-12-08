-- ============================================================================
-- SEC Material-Weakness Lead Pipeline — database schema
--
-- One SQLite file holds every stage's output. Each stage writes its own table
-- and reads the previous stage's, so you can run any stage alone, inspect the
-- database between stages, and re-run a stage without touching the others.
--
-- IDEMPOTENCY: every table has a natural primary key and every stage writes
-- with INSERT ... ON CONFLICT DO UPDATE. Re-running a stage updates rows in
-- place instead of appending duplicates. This file is applied on every
-- connection (CREATE TABLE IF NOT EXISTS), so there is no separate migration
-- or setup step to forget.
-- ============================================================================


-- ─── Stage 1: collect.py ────────────────────────────────────────────────────

-- One row per (filing, document).
--
-- Why the key is (accession, doc_name) and not just accession: a single filing
-- can contain several documents that mention "material weakness" — the 10-K
-- body plus an exhibit, say. EDGAR's full-text search returns one hit per
-- DOCUMENT, not per filing, and its `_id` field is literally
-- "<accession>:<filename>". Using that same pair as our key means re-running
-- collect.py maps each search hit onto exactly one row, every time.
CREATE TABLE IF NOT EXISTS filings (
    accession       TEXT NOT NULL,   -- '0001731122-26-001164'
    doc_name        TEXT NOT NULL,   -- 'e7887_10ka.htm' (from the _id field)
    cik             TEXT NOT NULL,   -- zero-padded to 10 chars, EDGAR's own format
    company_name    TEXT,
    ticker          TEXT,            -- parsed out of display_names; NULL if none
    all_tickers     TEXT,            -- JSON array — some companies list share classes
    sic             TEXT,            -- comes back in the SEARCH response, so Stage 2
                                     -- can filter shells with zero API calls
    form_type       TEXT,            -- '10-K/A' — the exact form
    root_form       TEXT,            -- '10-K'   — the family it belongs to
    items           TEXT,            -- JSON array of 8-K item codes. '4.02' means
                                     -- "non-reliance on previously issued financial
                                     -- statements" = a restatement = strong signal.
    filing_date     TEXT,            -- YYYY-MM-DD
    period_ending   TEXT,            -- fiscal period the filing covers
    filing_url      TEXT,            -- absolute URL to the document itself
    index_url       TEXT,            -- the filing's index page, for a human to open
    is_primary_doc  INTEGER,         -- 1 when EDGAR's `sequence` == 1.
                                     -- For 8-Ks the weakness language often lives in
                                     -- an exhibit (sequence > 1), so we keep the
                                     -- matched document and record which it was.
    raw_text_path   TEXT,            -- data/raw/<accession>_<doc>.txt
    text_chars      INTEGER,
    download_status TEXT,            -- 'pending' | 'ok' | 'failed'
    download_error  TEXT,
    query_month     TEXT,            -- '2026-08' — which query window found this.
                                     -- Provenance: lets you spot a month that under-
                                     -- returned without re-running everything.
    first_seen_at   TEXT,
    updated_at      TEXT,
    PRIMARY KEY (accession, doc_name)
);

CREATE INDEX IF NOT EXISTS idx_filings_cik  ON filings (cik);
CREATE INDEX IF NOT EXISTS idx_filings_sic  ON filings (sic);
CREATE INDEX IF NOT EXISTS idx_filings_dl   ON filings (download_status);


-- A ledger of every full-text-search window we queried.
--
-- Two jobs. First, it stores the per-month hit counts (the logging requirement).
-- Second, it makes collect.py resumable: a window marked completed=1 is skipped
-- on a re-run, so a Ctrl-C halfway through twelve months does not cost you the
-- months already done.
CREATE TABLE IF NOT EXISTS fts_queries (
    form          TEXT NOT NULL,     -- '10-K' | '8-K'
    window_label  TEXT NOT NULL,     -- '2026-08', or '2026-08-w2' when sub-split
    start_date    TEXT,
    end_date      TEXT,
    total_hits    INTEGER,           -- hits.total.value, as EDGAR reported it
    rows_captured INTEGER,           -- how many we actually paged through
    pages_fetched INTEGER,
    truncated     INTEGER DEFAULT 0, -- 1 = hit the 10k result-window cap even after
                                     -- splitting. Means results WERE lost; investigate.
    completed     INTEGER DEFAULT 0,
    fetched_at    TEXT,
    PRIMARY KEY (form, window_label)
);


-- ─── Stage 2: filter.py ─────────────────────────────────────────────────────

-- Survivors of the three drop rules.
--
-- This table is a pure function of `filings`, so filter.py rebuilds it from
-- scratch each run rather than upserting. That is the simplest possible
-- idempotency: the output depends only on the input, never on what was here
-- before.
CREATE TABLE IF NOT EXISTS filtered (
    accession            TEXT NOT NULL,
    doc_name             TEXT NOT NULL,
    cik                  TEXT,
    company_name         TEXT,
    ticker               TEXT,
    sic                  TEXT,
    form_type            TEXT,
    root_form            TEXT,
    period_ending        TEXT,
    filing_date          TEXT,
    mentions_remediation INTEGER,    -- A FLAG, NOT A DROP RULE. A company that just
                                     -- remediated one weakness often has a new one,
                                     -- and still has auditor pressure and budget.
                                     -- Stage 3's fit score accounts for it instead.
    filtered_at          TEXT,
    PRIMARY KEY (accession, doc_name)
);


-- Every record that was dropped, and the rule that dropped it.
--
-- Per-rule drop counts are a GROUP BY over this table rather than a counter
-- someone incremented by hand — so the numbers in the Stage 5 funnel can never
-- drift out of sync with reality. It also means a filter that is too aggressive
-- is auditable after the fact instead of invisible.
CREATE TABLE IF NOT EXISTS filter_drops (
    accession  TEXT NOT NULL,
    doc_name   TEXT NOT NULL,
    rule       TEXT NOT NULL,   -- 'sic_6770_shell' | 'no_ticker' | 'duplicate_period'
    detail     TEXT,            -- human-readable: which row won the dedupe, etc.
    dropped_at TEXT,
    PRIMARY KEY (accession, doc_name, rule)
);


-- ─── Stage 3: extract.py ────────────────────────────────────────────────────

-- One row per (document, model).
--
-- `model` is part of the PRIMARY KEY on purpose. Running Sonnet and then Haiku
-- over the same filings produces two rows side by side, each with its own token
-- counts, cost and verdict — which is exactly what you need to compare cost and
-- accuracy with a single self-join. If model were a plain column, the second run
-- would overwrite the first and the comparison would be impossible.
CREATE TABLE IF NOT EXISTS extracted (
    accession         TEXT NOT NULL,
    doc_name          TEXT NOT NULL,
    model             TEXT NOT NULL,  -- 'claude-haiku-4-5' | 'claude-sonnet-5' | 'dryrun'

    -- How we found the text we sent to the model
    section_source    TEXT,           -- 'item_9a' | 'item_4_02' | 'keyword_window'
    section_not_found INTEGER,        -- 1 = fell back to keyword windows. Kept and
                                      -- flagged, never dropped.
    section_chars     INTEGER,
    bundle_chars      INTEGER,        -- size of what we actually sent (cost driver)

    -- Local pre-gate. 0 means we rejected it for free and made NO API call.
    pregate_pass      INTEGER,
    pregate_terms     TEXT,           -- which data-quality terms matched, for tuning

    -- The model's verdict
    is_data_related   INTEGER,
    weakness_type     TEXT,           -- data accuracy | data completeness |
                                      -- reconciliation | system access | staffing |
                                      -- process | other
    affected_area     TEXT,           -- revenue | inventory | regulatory reporting |
                                      -- financial close | other
    evidence_quote    TEXT,           -- under 25 words, verbatim from the filing
    is_remediated     INTEGER,
    fit_score         INTEGER,        -- 0-100
    reasoning         TEXT,

    -- Cost accounting, recorded per call so the budget is measured, not guessed
    input_tokens      INTEGER,
    output_tokens     INTEGER,
    cost_usd          REAL,
    latency_ms        INTEGER,
    extracted_at      TEXT,
    PRIMARY KEY (accession, doc_name, model)
);

CREATE INDEX IF NOT EXISTS idx_extracted_related
    ON extracted (is_data_related, model);


-- ─── Errors (any stage) ─────────────────────────────────────────────────────

-- Malformed model responses, failed downloads and API errors land here and stop.
-- Nothing in this table flows into the report. The raw response is preserved so
-- a bad JSON response can be diagnosed after the run instead of being lost to a
-- log line that scrolled past.
CREATE TABLE IF NOT EXISTS errors (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    stage        TEXT,
    accession    TEXT,
    doc_name     TEXT,
    model        TEXT,
    error_type   TEXT,   -- json_decode | pydantic_validation | api_error |
                         -- download_failed | no_text | http_error
    message      TEXT,
    raw_response TEXT,
    occurred_at  TEXT
);


-- ─── Stage 4: enrich.py ─────────────────────────────────────────────────────

-- Company-level metadata, keyed on CIK rather than on filing.
--
-- Metadata is a property of the COMPANY, not of a filing. Keying on CIK means a
-- company appearing in three filings is fetched once — fewer SEC requests, and
-- idempotency for free.
CREATE TABLE IF NOT EXISTS enriched (
    cik                TEXT PRIMARY KEY,
    company_name       TEXT,
    sic                TEXT,
    sic_description    TEXT,          -- 'State Commercial Banks'
    state              TEXT,          -- state of incorporation, falling back to the
                                      -- business address (incorporation is sometimes
                                      -- an empty string in real responses)
    fiscal_year_end    TEXT,          -- 'MMDD', e.g. '0930'
    exchange           TEXT,
    tickers            TEXT,          -- JSON array

    revenue            REAL,          -- NULL is a VALID outcome, not a failure
    revenue_tag        TEXT,          -- which us-gaap tag produced the number
    revenue_period_end TEXT,
    revenue_unit       TEXT,          -- 'USD'

    is_regulated       INTEGER,
    priority_flag      TEXT,          -- 'high' | 'standard'
    enriched_at        TEXT
);


-- ─── Cross-cutting: run log ─────────────────────────────────────────────────

-- One row per script invocation. Makes the Stage 5 funnel a query over recorded
-- facts rather than numbers tallied in memory, and keeps a permanent record of
-- cumulative LLM spend so "how much have I spent so far?" is answerable at any
-- time with one SELECT.
CREATE TABLE IF NOT EXISTS runs (
    run_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    stage       TEXT,
    started_at  TEXT,
    finished_at TEXT,
    args_json   TEXT,
    records_in  INTEGER,
    records_out INTEGER,
    cost_usd    REAL DEFAULT 0,
    status      TEXT,    -- 'ok' | 'failed' | 'stopped_max_spend'
    notes       TEXT
);


-- ─── Stage 6: clay_enrich.py ────────────────────────────────────────────────

-- Account-level signals gathered through Clay, keyed on CIK like `enriched`.
-- Every signal carries its own confidence note: "not found" in this table means
-- "not seen in what was sampled", never "the company does not have it".
CREATE TABLE IF NOT EXISTS clay_enrichment (
    cik                 TEXT PRIMARY KEY,
    company_name        TEXT,
    domain              TEXT,
    domain_confidence   TEXT,    -- 'verified' | 'bot-walled' | 'unresolved'
    headcount           INTEGER,
    cdo_title           TEXT,    -- exact title text only, no person data
    governance_titles   TEXT,    -- JSON array of titles
    people_sampled      INTEGER, -- how many senior people Clay returned (max 10)
    warehouse_signals   TEXT,    -- JSON {tool: [posting titles]}
    tooling_signals     TEXT,
    dq_tool_signals     TEXT,
    catalog_signals     TEXT,
    dq_language_count   INTEGER, -- postings that merely mention "data quality"
    postings_sampled    INTEGER,
    postings_total      INTEGER,
    regulatory_exposure TEXT,    -- 'High' | 'Medium' | 'Standard' (rule-based, SIC)
    built_at            TEXT
);


-- ─── Stage 7: classify.py ───────────────────────────────────────────────────

-- One row per lead (CIK). The two-tier routing is recorded in full so the cost
-- and the disagreement between tiers can be reported without re-running anything.
CREATE TABLE IF NOT EXISTS classified (
    cik               TEXT PRIMARY KEY,
    company_name      TEXT,
    category          TEXT,    -- FINAL answer: 'enterprise' | 'mid_market'
    confidence        REAL,    -- confidence of the final answer
    reasoning         TEXT,
    final_model       TEXT,    -- which model made the final call
    haiku_category    TEXT,
    haiku_confidence  REAL,
    haiku_reasoning   TEXT,
    sonnet_category   TEXT,    -- NULL when the lead never escalated
    sonnet_confidence REAL,
    escalated         INTEGER, -- 1 = Haiku was below the threshold, Sonnet re-ran it
    haiku_in_tok      INTEGER, haiku_out_tok  INTEGER, haiku_cost  REAL,
    sonnet_in_tok     INTEGER, sonnet_out_tok INTEGER, sonnet_cost REAL,
    classified_at     TEXT
);

-- ─── Stage 8: review.py ─────────────────────────────────────────────────────

-- One row per classified lead. needs_review=1 means the final confidence is
-- below the threshold. `decision` is the human override: it beats the classifier.
CREATE TABLE IF NOT EXISTS review_queue (
    cik                 TEXT PRIMARY KEY,
    needs_review        INTEGER,
    reason              TEXT,
    final_confidence    REAL,
    classifier_category TEXT,
    decision            TEXT,    -- 'enterprise' | 'mid_market' | 'skip' | NULL
    decided_at          TEXT
);

-- The single place that answers "is this lead approved, and as what?".
-- A manual decision overrides the classifier; 'skip' removes the lead; a flagged
-- lead with no decision is held back; a lead with no review row yet is held back.
CREATE VIEW IF NOT EXISTS v_lead_status AS
SELECT c.cik, c.company_name, c.confidence, c.final_model, c.category AS classifier_category,
       CASE WHEN r.decision IN ('enterprise','mid_market') THEN r.decision
            ELSE c.category END AS effective_category,
       CASE WHEN r.decision = 'skip'                          THEN 'skipped'
            WHEN r.decision IN ('enterprise','mid_market')    THEN 'approved_manual'
            WHEN COALESCE(r.needs_review, 1) = 0              THEN 'approved_auto'
            ELSE 'pending_review' END AS status,
       COALESCE(r.needs_review, 1) AS needs_review,
       r.reason, r.decision
FROM classified c LEFT JOIN review_queue r ON r.cik = c.cik;

-- ─── Stage 9: route.py ──────────────────────────────────────────────────────

-- Contacts are found in the Claude session (Clay, then Apollo) and ingested here.
-- Only names, titles and LinkedIn URLs are stored. Emails are never requested.
CREATE TABLE IF NOT EXISTS contacts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    cik          TEXT NOT NULL,
    role         TEXT NOT NULL,   -- 'finance_owner' (CFO/Controller) | 'data_buyer'
    name         TEXT,
    title        TEXT,
    linkedin_url TEXT,
    email        TEXT,            -- stays NULL: emails are not looked up
    source       TEXT,            -- 'clay' | 'apollo'
    name_masked  INTEGER DEFAULT 0,
    found_at     TEXT,
    UNIQUE (cik, role)
);

-- Every lookup attempt, including skips, so reruns never re-spend credits and the
-- showcase can report coverage honestly.
CREATE TABLE IF NOT EXISTS contact_attempts (
    cik          TEXT NOT NULL,
    role         TEXT NOT NULL,
    source       TEXT NOT NULL,   -- 'clay' | 'apollo' | 'none'
    outcome      TEXT,            -- 'found' | 'not_found' | 'skipped_no_domain'
    note         TEXT,
    attempted_at TEXT,
    PRIMARY KEY (cik, role, source)
);

CREATE TABLE IF NOT EXISTS openers (
    cik        TEXT PRIMARY KEY,
    opener     TEXT,
    category   TEXT,
    model      TEXT,
    word_count INTEGER,
    in_tok     INTEGER,
    out_tok    INTEGER,
    cost_usd   REAL,
    created_at TEXT
);
