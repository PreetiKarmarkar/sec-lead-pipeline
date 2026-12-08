# SEC Material-Weakness Lead Pipeline

Finds US public companies that have disclosed a material weakness in internal
control over financial reporting tied to **data accuracy, completeness, or
reconciliation** — a verified, auditor-confirmed problem with a budget and a
deadline attached — and writes a scored CSV of leads for data-quality software
outreach.

Five scripts, one SQLite database, run in order:

```
collect.py  →  filter.py  →  extract.py  →  enrich.py  →  report.py
(SEC search)   (drop junk)   (LLM score)   (SEC size)    (CSV out)
```

Every script is standalone (`python <stage>.py [--limit N] [--verbose]`),
idempotent (re-running never duplicates rows), and reads/writes the same
`data/leads.db`.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
# edit .env: set SEC_CONTACT_EMAIL and ANTHROPIC_API_KEY
export $(grep -v '^#' .env | xargs)
```

`SEC_CONTACT_EMAIL` is required for Stages 1 and 4 — the SEC asks every
automated client to identify itself with a reachable contact address in the
`User-Agent` header. They don't verify it, but they throttle or block traffic
that omits it.

`ANTHROPIC_API_KEY` is required for Stage 3, unless you run it with
`--dry-run` (see below), which needs no key and costs nothing.

## Run it

```bash
# 1. Collect filings from EDGAR full-text search (free, ~2 min for a 1-month test)
python collect.py --limit 20 --months 1

# 2. Drop shells, no-ticker companies, and duplicates (free, instant)
python filter.py

# 3. Classify with Claude — THE ONLY STAGE THAT COSTS MONEY
python extract.py --dry-run          # exercise the whole flow for $0.00 first
python extract.py --limit 10         # ~$0.03 on Haiku — the real smoke test

# 4. Fetch company metadata and revenue from EDGAR (free)
python enrich.py

# 5. Write the scored CSV
python report.py
```

Output lands at `data/output/qualified_leads.csv`, sorted by fit score
descending.

For a full production run, drop `--limit` and `--months` (defaults to the
trailing 12 months) — see the cost table below before you do.

## What each stage does, and why

### Stage 1 — `collect.py`

Queries `https://efts.sec.gov/LATEST/search-index` for the exact phrase
`"material weakness"` in 10-K and 8-K filings, one query per calendar month
over the trailing 12 months (S-1s are skipped — a pre-IPO company has no
remediation deadline or budget yet). EDGAR caps any single query's paged
results at 10,000; splitting by month keeps every window far under that,
logs the hit count per month, and — because each window's completion is
recorded — lets an interrupted run resume without re-querying finished
months. Any month that still exceeds 9,000 hits is automatically re-split
into weekly windows, so no hits are silently dropped.

For each hit it stores company name, CIK, ticker, SIC code, form type, filing
date, fiscal period, accession number, and the filing URL — SIC comes back in
the *search* response itself, so Stage 2 needs zero further API calls. It then
downloads the actual matched document (not always what EDGAR calls the
"primary" document — for 8-Ks the weakness language usually lives in an
exhibit) and strips it to plain text with the standard library's
`html.parser`, saved under `data/raw/`.

### Stage 2 — `filter.py`

Pure Python, no network calls. Drops:
- **SIC 6770** (blank-check shells) — by SIC code only, never by name pattern.
  Filtering on names containing "Trust" or similar would wrongly remove banks,
  which are among the best prospects in this dataset.
- **No ticker** — not a tradeable public company.
- **Duplicates** on (CIK, form type, fiscal period), keeping the latest filing.

Remediation is **not** a drop rule. A company that just remediated one
weakness often has a new one, and still has active auditor scrutiny and an
approved budget — so a `mentions_remediation` flag is set instead, and
Stage 3's fit score accounts for it (scored lower, never zero).

### Stage 3 — `extract.py`

The only stage that spends money. For each surviving filing:

1. **Locate the section** — Item 9A ("Controls and Procedures") for 10-Ks,
   Item 4.02 ("Non-Reliance...") for 8-Ks. If neither is found, falls back to
   windows of text around each occurrence of "material weakness" and flags the
   record `section_not_found` — kept, never dropped.
2. **Free local pre-gate** — checks for data-quality vocabulary near the
   weakness language before spending anything. No match, no API call.
   `--no-pregate` disables this to measure what it costs in recall.
3. **Trimmed evidence bundle** — sends the ~3 tightest windows around the
   weakness language (~1,200 tokens), not the whole section.
4. **One Claude API call**, returning strict JSON: `is_data_related`,
   `weakness_type`, `affected_area`, `evidence_quote`, `is_remediated`,
   `fit_score`, `reasoning`. Validated with Pydantic; anything malformed goes
   to the `errors` table and is never treated as a real result.

**Recall check (measured, not assumed):** 60 gate-rejected filings were sent to
Haiku anyway; 1 was a genuine data-related weakness (about 1.7%, so roughly 6
missed among ~377 rejections, with wide error bars on a sample this small).
The miss exposed a vocabulary gap (`manual processes`, `ERP`, `automated`), which
was added. Gate rejections are re-evaluated on every run (free), so widening the
vocabulary automatically picks up previously rejected filings. Malformed model
responses are *not* retried by default (they fail the same way and each retry is
billed); `--retry-errors` overrides this.

`--model` selects the model (default `claude-haiku-4-5`); re-run with
`--model claude-sonnet-5` on the same records to compare cost and accuracy —
results are stored per-model, side by side, since `model` is part of the
primary key. `--max-spend` (default `$2.00`) is checked before every call and
stops the run cleanly rather than letting it overshoot. `--dry-run` runs the
entire flow — section-finding, pre-gate, validation, database writes — against
a local rule-based scorer for **$0.00**.

### Stage 4 — `enrich.py`

For every company with a data-related weakness: fetches industry, state, and
fiscal year end from EDGAR's submissions endpoint, and annual revenue from the
XBRL companyfacts endpoint — trying `Revenues`, then
`RevenueFromContractWithCustomerExcludingAssessedTax`, then two bank-specific
interest-income tags (`InterestAndDividendIncomeOperating`, then
`InterestIncomeOperating` — a real 3-month production run turned up a
community bank reporting under the second one instead of the first; different
filer software picks different equivalent XBRL tags) in that order, taking the
first tag with a real *annual* value (quarterly points are filtered out by
duration, not just taken as "most recent"). Revenue is left `NULL` rather than
failing the record when no tag has data — this does happen legitimately (e.g.
a clinical-stage biotech with no product revenue yet). Companies in regulated
SIC codes (banking, insurance, healthcare, pharma) are flagged
`priority_flag = 'high'`.

### Stage 5 — `report.py`

Joins everything, dedupes on **(CIK, weakness_type)** — a different key than
Stage 2's filing-level dedupe, because the same underlying weakness can appear
in both a 10-K and an 8-K and should collapse to one lead — keeping the
highest fit score. Writes `data/output/qualified_leads.csv` sorted by fit
score descending, and prints a funnel where every number is read from the
database rather than tallied by hand.

## Cost control

Stage 3 is the only stage that costs money, and it is built to make
overspending structurally difficult rather than merely discouraged:

| Lever | Effect |
|---|---|
| Free local pre-gate before any API call | skips ~60% of filings for $0 |
| Trimmed ~1,200-token evidence bundle, not the whole section | ~4x fewer input tokens |
| `claude-haiku-4-5` by default | ~2x cheaper than Sonnet |
| `--max-spend` (default `$2.00`), checked before every call | can't overshoot by walking away |
| `--dry-run` | exercises everything for $0.00 |

Measured cost (Haiku 4.5: $1/$5 per Mtok; Sonnet 5: $2/$10 per Mtok):

| Run | Records | Model | Cost |
|---|---|---|---|
| Dry run | any | — | **$0.00** |
| Smoke test | 10 | Haiku | **≈$0.03** |
| Sonnet-vs-Haiku comparison | 25 | Sonnet | **≈$0.13** |
| 3-month slice | ~400 | Haiku | **≈$1.04** |
| Full 12 months, post-pre-gate | ~1,200 | Haiku | **≈$3.12** — blocked by the default `--max-spend`; pass `--max-spend 4.00` deliberately if you want it |

## Idempotency

Every table has a natural primary key (`(accession, doc_name)`,
`(accession, doc_name, model)`, `cik`, ...) and every write is an upsert —
re-running any stage updates rows in place rather than duplicating them.
`collect.py` additionally skips documents already on disk and query windows
already marked complete, so it can be interrupted and resumed freely.

## Database

Single SQLite file at `data/leads.db` (schema in `schema.sql`). Useful queries
while developing:

```bash
sqlite3 data/leads.db "SELECT company_name FROM filtered WHERE company_name LIKE '%Trust%'"
sqlite3 data/leads.db "SELECT rule, COUNT(*) FROM filter_drops GROUP BY rule"
sqlite3 data/leads.db "SELECT model, COUNT(*), SUM(cost_usd) FROM extracted GROUP BY model"
sqlite3 data/leads.db "SELECT * FROM errors ORDER BY id DESC LIMIT 10"
sqlite3 data/leads.db "SELECT stage, status, cost_usd, started_at FROM runs ORDER BY run_id DESC LIMIT 10"
```

## Dependencies

`requests`, `pydantic`, `anthropic` — plus the standard library
(`html.parser`, `sqlite3`, `csv`, `argparse`). Nothing else.


## Stage 6 (optional) — `clay_enrich.py`: account signals via Clay

Adds headcount, data leadership (CDO), warehouse/tooling, existing data-quality
tools, data catalog, and regulatory exposure to the qualified leads, written to
`data/output/qualified_leads_enriched.csv` (the original CSV is untouched).

Clay's tools run inside the Claude Code session through MCP, not from a script,
so this stage has two commands: `ingest` (sanitizes a Clay result file and merges
it into `data/clay/store.json`, keeping job titles and posting text but dropping
every person's name, LinkedIn URL and recruiter detail) and `build` (free, local,
idempotent: reads the store plus the database and writes the CSV and the
`clay_enrichment` table). Domains live in `clay_domains.json`, each labeled
`verified`, `bot-walled`, or `unresolved`.

**Domains are supplied, not looked up.** Clay's name-only domain lookup returned
the wrong company both times it was tried (Disney for a bank, a clothing brand for
N-able), so every domain is checked by loading its homepage first.

**"Not found" means "not seen", never "does not have".** People lookups return
only the ~10 most senior people; job lookups return a sample of postings. Every
signal column says how much was sampled. Data team size is not collected: the
tools available can't filter people by title.


## Stages 7-9 and the showcase (portfolio prototype)

Scope is unchanged: regulatory filings only, the 3-month run, the 15 leads in
`qualified_leads_enriched.csv`. These stages never re-run collect, filter or extract.

| Stage | Script | What it does | Cost |
|---|---|---|---|
| 7 | `classify.py` | Enterprise vs mid-market per lead. Haiku first; if confidence is under 0.9, Sonnet 5 re-runs it and its answer stands. Records which model made the final call. | ~$0.04 |
| 8 | `review.py` | Leads still under 0.9 are flagged `needs_review` with the reason. `--list`, `--set <CIK> enterprise\|mid_market\|skip`. A decision overrides the classifier and survives re-runs. | free |
| 9 | `route.py` | Contacts for the top 5 approved leads, a drafted opener for every approved lead, and `routed_leads.csv`. | ~$0.01 |
| - | `build_showcase.py` | One self-contained `prototype/index.html` built from the real database. | free |
| - | `run_all.py` | classify, review, route, showcase in order. | as above |

```bash
python run_all.py --dry-run     # whole flow with stand-in models: $0, separate output files
python run_all.py               # the real thing
python review.py --list         # leads waiting for your decision
```

**Spend cap is now cumulative.** `--max-spend` (default $2.00) counts everything every
stage has ever spent (the `runs` ledger), not just the current run. A rejected API key
stops the run on the first call instead of retrying every lead.

**Contacts come from Clay and Apollo, which only exist inside the Claude Code session,**
so `route.py` never calls them. It decides what to look up (`--todo`), then keeps the
results (`--ingest-clay FILE`, `--ingest FILE`). Order per role: Clay, then Apollo, then
leave blank. Every attempt is stored in `contact_attempts`, so nothing is looked up twice,
and companies with an unresolved domain are skipped and noted. Emails are never looked up.

**Showcase privacy is enforced at build time.** Contacts appear as a job title plus first
name and last initial. The finished HTML is scanned for emails, phone numbers and LinkedIn
links, and the build fails if any are found. Full names stay only in the local CSV.

Stage numbering: report.py and clay_enrich.py were already Stage 5 and 6, so these are
Stages 7, 8 and 9.

### Showcase: works without JavaScript, and how to check it

The page is **fully rendered on the server** (in `build_showcase.py`) as plain HTML and
CSS: every number, table and lead is in the file itself. JavaScript only adds extras (dark
mode, the slide-in detail panel, and a check that the embedded JSON matches the page). An
earlier version drew everything with JavaScript and showed an empty shell in any viewer
that does not run scripts, such as static preview panes, Quick Look, and some email and
file previewers. There is no CDN and no chart library; the charts are HTML/CSS.

```bash
pip install playwright                 # developer tool only, not in requirements.txt
python check_showcase.py               # checks prototype/index.html
python check_showcase.py prototype/index.dryrun.html
```
`check_showcase.py` loads the page in headless Chrome twice (JavaScript on, then off),
prints console errors and the embedded record counts, verifies the funnel numbers, the
date range and one row per lead, clicks a lead, and saves screenshots to `prototype/_check/`.
A build made with `--allow-dryrun` (layout test with stand-in data) carries a visible banner.
