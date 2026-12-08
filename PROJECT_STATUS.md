# Project Status: SEC Material-Weakness Lead Pipeline

**Status as of 2026-09-24: BUILT AND VERIFIED. Test scope complete. Not yet run at full scale.**

## What this project is (30 seconds)
Public companies must tell the SEC when their financial controls have a serious flaw
("material weakness"). When that flaw is about **bad, missing, or unreconciled data**,
the company has a proven problem, an auditor watching, and money to fix it. That is
exactly who buys data-quality software. This tool finds those companies automatically
and ranks them.

## How it works (five steps, run in order)
1. **Collect:** search SEC filings (10-K, 8-K) for "material weakness"; save each one.
2. **Filter:** drop shell companies, companies with no stock ticker, and duplicates.
3. **Extract:** an AI model (Claude) reads the weakness and scores how well it fits.
4. **Enrich:** look up each company's industry and revenue from the SEC. Flag banks,
   insurers, and healthcare as high priority.
5. **Report:** one ranked spreadsheet: `data/output/qualified_leads.csv`.

## Results of the test run (last 3 months of filings)
| Step | Result |
|---|---|
| Filings collected | 585 |
| Dropped (shells 32, no ticker 26, duplicates 36) | 94 |
| Survivors | 491 |
| Rejected by free local check (no AI cost) | 375 |
| Sent to AI | 82 |
| AI judged data-related | 16 |
| **Qualified leads in the spreadsheet** | **15** |
| Total AI spend | **$0.21** of the $5 credit |

Top leads: N-able (85), U.S. Global Investors, Anavex, BayFirst Financial (a bank),
all 78.

## Is the project done?
**The build is done. The scope you asked for is done.** Every stage runs on real data,
and re-running everything changes nothing and costs nothing (tested).

**What has NOT been done, on purpose:** the full 12-month scan. Only 3 months were run.
Estimated cost for 12 months: roughly $0.65 to $1.00 (based on measured cost), well
under your $3 limit, and the tool stops itself at $2.00 unless told otherwise.

## Problems found and fixed during testing
- AI invented a "quote" not in the filing -> now every quote is checked against the source.
- Settings that crash the Sonnet model -> now applied per model.
- A bank's revenue came back blank -> added the alternate accounting tag banks use.
- Re-running doubled error records and re-billed failed calls -> fixed, verified identical.
- Free filter missed a real lead (about 1.7% miss rate measured) -> vocabulary widened.

## Known limits (honest list)
- The AI's judgment is not perfect: on one filing Haiku and Sonnet disagreed, and
  Sonnet (about 3x the cost) was right. Treat scores as a ranked shortlist, not verdicts.
- About 1.6% of filings listing several weaknesses are set aside as errors, because the
  spec asks for one weakness per filing.
- Free filter misses roughly 1 to 2% of real leads (small sample, wide error bars).
- 8-K filings often lack the expected section, so the tool reads the text around the
  phrase instead. This is normal, and it is flagged in the data.

## What is left for YOU (nothing blocks you; all optional)
1. **Rotate your API key** (about 30 seconds, console.anthropic.com). It was pasted
   into chat, so treat it as exposed.
2. **Decide: run the full 12 months?** Say "run 12 months" and I will.
3. **Decide: capture multi-weakness filings?** Today they go to the errors table.
   I can split each into its own lead row.
4. **Open the CSV** and sanity-check the top 5 against your own sales judgment. That
   is the real test of whether the scoring matches what you would call a good lead.
5. **Optional:** `git init` the folder so `.gitignore` protects your `.env` file.

## What is left for ME
Nothing required. Optional: investigate why some Item 9A sections hit the 60,000-character
cap (did not affect any result found so far).


## Update: Clay enrichment (Stage 6)
Added headcount, data leadership, stack/tool signals, and regulatory exposure for the
15 leads (`data/output/qualified_leads_enriched.csv`). Used 44 Clay runs (8 pilot, 36
core) plus one small search; no dollar figure, because the Clay connection does not
expose prices.
- **Solid:** headcount (14 of 15), regulatory exposure (rule-based from SIC), industry.
- **Thin:** one Chief Data Officer found (BayFirst); stack evidence on 4 of 15, mostly
  BI tools (Power BI, Tableau), one Snowflake mention (N-able).
- **Not collected:** data team size for all companies. Needs Clay's people-search field
  names, or paid AI research on the top leads.
- **Gaps:** Intelligent Bio Solutions has no verified domain; Lesaka and Ispire returned
  no people or postings.


## Update: Stages 7-9 and the showcase (superseded by 'Final state' below)
**Built and tested:** `classify.py`, `review.py`, `route.py`, `build_showcase.py`, `run_all.py`,
plus the shared `leads.py`. Tested end to end with `--dry-run` on a copy of the database:
two full runs gave identical results; review decisions survive re-runs; the privacy scan,
the opener checker and the contact role-picker each reject bad input when tested directly;
the showcase page's code runs without errors and opens a detail panel for every lead.

**Showcase bug fixed:** the page showed an empty shell (blank funnel, tables, dates; nothing clickable) in
viewers that do not run JavaScript, because all content was drawn by script. It is now rendered on the server;
JavaScript only adds extras. `check_showcase.py` verifies it in real headless Chrome with JavaScript on and off,
and at phone width (screenshots in `prototype/_check/`). Verified on a dry-run build; the real `index.html`
still waits on a working API key.


## Final state: Stages 7-9 and the showcase (run on real data, 2026-12-07)
**Done:** classify, review, route and the showcase all ran for real. `prototype/index.html` is built and passes
`check_showcase.py` in real headless Chrome (JavaScript on and off, plus phone width). A full `run_all.py` re-run is
identical and free. LLM spend for the whole project: **$0.27** of the $5 credit.

| Step | Result |
|---|---|
| Classify (Haiku, then Sonnet if under 0.9) | All 15 leads escalated to Sonnet; Sonnet changed Haiku's answer on 5 |
| Review bar | Lowered to 0.7 (saved setting, REVIEW_THRESHOLD): 10 auto-approved, 5 held for you |
| Routed | 10 leads: 6 enterprise, 4 mid-market, each with a drafted opener |
| Contacts | 4 of 10 roles found (Clay). Apollo's people search is blocked on the Free plan, so 6 stay blank. |

**Needs your decision:** 5 leads are held at 0.60 confidence: Anavex (fit 78), USA Rare Earth, Aviat, Intelligent Bio
Solutions, Car-Mart. Run `python review.py --list`, decide each with `review.py --set <CIK> ...`, then `python run_all.py`.
Approving Anavex would add a contact lookup, since it would enter the top 5 by fit score.

**Quality flags (not fixed, your call):** two approved leads look like Stage 3 false positives.
Karbon-X's quote is about accounting resources and review procedures (a staffing/process weakness, not data);
Valvoline's quote is a cost line in an earnings release, not a data weakness. Consider
`python review.py --set <CIK> skip` for both.

**Security:** the API key was pasted into chat twice. Rotate it when the project is done.
