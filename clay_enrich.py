#!/usr/bin/env python3
"""
STAGE 6 — clay_enrich.py

Adds account-level signals from Clay to the qualified leads: headcount, data
leadership (CDO), warehouse/tooling stack, existing data-quality tools, data
catalog and governance signals, and regulatory exposure.

    python clay_enrich.py ingest <clay_result.json> --kind employees|people|jobs
    python clay_enrich.py build

WHY TWO COMMANDS
Clay's tools run inside the Claude Code session (via MCP), not from a script, so
the pipeline cannot call Clay itself. The session fetches data from Clay; `ingest`
SANITIZES it (keeps job titles and posting text; drops every person's name,
LinkedIn URL and recruiter details, since only signals are needed) and merges it
into data/clay/store.json. `build` is plain local Python: it reads that store plus
the pipeline database and writes the `clay_enrichment` table and
data/output/qualified_leads_enriched.csv. Re-running either command is safe and
free; nothing here makes a network call.

HOW TO READ THE SIGNALS
"Found" is evidence. "Not found" is NOT proof of absence: people lookups return
only the ~10 most senior people, and job lookups return a sample of postings.
Every signal column is therefore paired with a note saying how much was seen.
"""

from __future__ import annotations

import csv
import json
import re
import sys

import common
from common import log

STORE = common.DATA_DIR / "clay" / "store.json"
DOMAINS = common.PROJECT_ROOT / "clay_domains.json"

# ─── Signal vocabularies ─────────────────────────────────────────────────────
# Matched with WORD BOUNDARIES. An early scan without them reported "Alation"
# (a data catalog) inside the word "escalation" in four unrelated job posts.
SIGNALS = {
    "warehouse": ["snowflake", "databricks", "bigquery", "redshift",
                  "synapse", "teradata"],
    "tooling": ["dbt", "airflow", "fivetran", "informatica", "talend",
                "matillion", "spark", "kafka", "power bi", "tableau", "looker"],
    "dq_tools": ["monte carlo", "great expectations", "soda", "anomalo",
                 "bigeye", "collibra dq", "datafold"],
    "catalog": ["collibra", "alation", "atlan", "data catalog", "purview",
                "unity catalog", "data lineage"],
}
DQ_LANGUAGE = re.compile(r"\bdata quality\b", re.I)
GOVERNANCE_TITLE = re.compile(
    r"data governance|data steward|chief data|\bcdo\b|head of data|"
    r"vp,? (?:of )?data|director,? (?:of )?data|chief analytics|master data", re.I)
CDO_TITLE = re.compile(r"chief data|\bcdo\b", re.I)


def _rx(term: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", re.I)


COMPILED = {cat: [(t, _rx(t)) for t in terms] for cat, terms in SIGNALS.items()}


def load_store() -> dict:
    return json.loads(STORE.read_text()) if STORE.exists() else {}


# ─── ingest ──────────────────────────────────────────────────────────────────

def ingest(path: str, kind: str) -> None:
    """Sanitize one Clay get-task-context result file into the local store."""
    raw = json.loads(open(path, encoding="utf-8").read())
    store = load_store()
    added = skipped = 0

    for ent in raw["entities"]:
        domain = ent["inputs"].get("Company Domain")
        enrich = next(iter(ent["enrichments"].values()))
        if enrich.get("state") != "completed" or not enrich.get("value"):
            skipped += 1                    # still running, or failed: ingest later
            continue
        value = json.loads(enrich["value"])
        rec = store.setdefault(domain, {})

        if kind == "employees":
            rec["employee_count"] = int(value["Employee Count"])

        elif kind == "people":
            # Clay varies the result key ("Find people at company (3)" appears
            # when a column is re-run) and returns {} when it finds nobody, so
            # match on the prefix and treat an empty result as "nothing returned".
            key = next((k for k in value if k.startswith("Find people at company")), None)
            block = value[key] if key else {"people": []}
            rec["people"] = {
                "sampled": len(block.get("people", [])),
                # Titles only. Names, LinkedIn URLs and locations are dropped.
                "titles": [p.get("jobTitle", "") for p in block.get("people", [])],
            }

        elif kind == "jobs":
            jobs = value["Find Open Jobs"]["jobs"]
            rec["jobs"] = {
                "total": int(value.get("Job Openings") or len(jobs)),
                # recruiter_data (personal data) is deliberately not kept.
                "postings": [{"title": j.get("title"), "url": j.get("url"),
                              "description": j.get("description") or ""}
                             for j in jobs],
            }
        added += 1

    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(store, indent=1))
    log.info("ingested %d %s records (%d not ready, skipped) -> %s",
             added, kind, skipped, STORE)


# ─── build ───────────────────────────────────────────────────────────────────

def regulatory_exposure(sic: str | None) -> str:
    """Rule-based and indicative only. Derived from the SIC code, costs nothing."""
    if not sic or not sic.isdigit():
        return "Standard"
    s = int(sic)
    if (6000 <= s <= 6499 or 2833 <= s <= 2836 or 3841 <= s <= 3845
            or 8000 <= s <= 8099 or 4900 <= s <= 4999):
        return "High"          # banks, insurers, pharma/biotech, devices, utilities
    if 2000 <= s <= 2199 or 1000 <= s <= 1499 or 4800 <= s <= 4899:
        return "Medium"        # FDA food/tobacco, mining, telecom
    return "Standard"


def scan_postings(postings: list[dict]) -> dict:
    """Keyword-scan job postings. Returns {category: {term: [posting titles]}}."""
    out = {cat: {} for cat in SIGNALS}
    dq_language = 0
    for p in postings:
        text = f"{p.get('title') or ''} {p.get('description') or ''}"
        for cat, pats in COMPILED.items():
            for term, rx in pats:
                if rx.search(text):
                    out[cat].setdefault(term, []).append(p.get("title"))
        if DQ_LANGUAGE.search(text):
            dq_language += 1
    return {"signals": out, "dq_language": dq_language}


def note(found: dict, sampled: int, total: int) -> str:
    """Human-readable evidence string. Silence is reported as unknown, not as no."""
    if found:
        parts = [f"{t} ({len(v)} post{'s' if len(v) > 1 else ''})"
                 for t, v in sorted(found.items())]
        return "; ".join(parts)
    if sampled == 0:
        return "unknown (no postings returned)"
    return f"none seen in {sampled} of {total} postings (unknown, not proof of absence)"


def build() -> None:
    store = load_store()
    domains = json.loads(DOMAINS.read_text())
    conn = common.db()
    leads = {r["ticker"]: r for r in csv.DictReader(
        open(common.OUTPUT_DIR / "qualified_leads.csv", encoding="utf-8"))}

    rows = []
    for cik, meta in domains.items():
        en = conn.execute(
            "SELECT company_name, sic, sic_description FROM enriched WHERE cik = ?",
            (cik,)).fetchone()
        if not en:
            continue
        rec = store.get(meta.get("domain") or "", {})
        titles = (rec.get("people") or {}).get("titles", [])
        jobs = rec.get("jobs") or {}
        postings = jobs.get("postings", [])
        scan = scan_postings(postings)
        sig = scan["signals"]
        gov = [t for t in titles if GOVERNANCE_TITLE.search(t or "")]
        cdo = next((t for t in titles if CDO_TITLE.search(t or "")), None)

        rows.append({
            "cik": cik, "company_name": en["company_name"],
            "domain": meta.get("domain"),
            "domain_confidence": meta.get("confidence", "unresolved"),
            "headcount": rec.get("employee_count"),
            "cdo_title": cdo,
            "governance_titles": json.dumps(gov),
            "people_sampled": (rec.get("people") or {}).get("sampled"),
            "warehouse_signals": json.dumps(sig["warehouse"]),
            "tooling_signals": json.dumps(sig["tooling"]),
            "dq_tool_signals": json.dumps(sig["dq_tools"]),
            "catalog_signals": json.dumps(sig["catalog"]),
            "dq_language_count": scan["dq_language"],
            "postings_sampled": len(postings),
            "postings_total": jobs.get("total"),
            "regulatory_exposure": regulatory_exposure(en["sic"]),
            "industry": en["sic_description"],
            "_sampled_people": bool(titles),
            "_postings": postings, "_sig": sig,
        })

    conn.execute("DELETE FROM clay_enrichment")        # pure function of the store
    for r in rows:
        cols = [c for c in r if not c.startswith("_") and c != "industry"]
        conn.execute(
            f"INSERT INTO clay_enrichment ({','.join(cols)}, built_at) "
            f"VALUES ({','.join('?' * len(cols))}, ?)",
            [r[c] for c in cols] + [common.utcnow()])
    conn.commit()

    out_cols = ["company_name", "ticker", "fit_score", "weakness_type", "domain",
                "domain_confidence", "industry", "regulatory_exposure",
                "headcount", "headcount_source", "data_leadership",
                "warehouse", "tooling", "existing_dq_tools", "data_catalog",
                "data_quality_language", "data_team_size", "stack_evidence_note",
                "evidence_quote", "filing_url"]
    path = common.OUTPUT_DIR / "qualified_leads_enriched.csv"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=out_cols)
        w.writeheader()
        for r in rows:
            lead = next((l for t, l in leads.items()
                         if l["company_name"].lower()[:12] == r["company_name"].lower()[:12]),
                        {})
            sampled, total = r["postings_sampled"], r["postings_total"] or 0
            sig = r["_sig"]
            w.writerow({
                "company_name": r["company_name"], "ticker": lead.get("ticker", ""),
                "fit_score": lead.get("fit_score", ""),
                "weakness_type": lead.get("weakness_type", ""),
                "domain": r["domain"] or "",
                "domain_confidence": r["domain_confidence"],
                "industry": r["industry"], "regulatory_exposure": r["regulatory_exposure"],
                "headcount": r["headcount"] if r["headcount"] is not None else "",
                "headcount_source": "Clay employee count" if r["headcount"] else "not collected",
                "data_leadership": (f"{r['cdo_title']} (found)" if r["cdo_title"]
                                    else ("none among top "
                                          f"{r['people_sampled']} senior people (unknown)"
                                          if r["_sampled_people"] else "not collected")),
                "warehouse": note(sig["warehouse"], sampled, total),
                "tooling": note(sig["tooling"], sampled, total),
                "existing_dq_tools": note(sig["dq_tools"], sampled, total),
                "data_catalog": note(sig["catalog"], sampled, total),
                "data_quality_language": f"{r['dq_language_count']} of {sampled} postings",
                "data_team_size": "not collected",
                "stack_evidence_note": (f"{sampled} of {total} open postings sampled"
                                        if sampled else "no postings available"),
                "evidence_quote": lead.get("evidence_quote", ""),
                "filing_url": lead.get("filing_url", ""),
            })
    log.info("wrote %d rows to %s and the clay_enrichment table", len(rows), path)
    conn.close()


def main() -> int:
    p = common.base_parser(__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest")
    i.add_argument("path")
    i.add_argument("--kind", choices=["employees", "people", "jobs"], required=True)
    sub.add_parser("build")
    args = p.parse_args()
    common.setup_logging(args.verbose)
    common.ensure_dirs()
    (ingest(args.path, args.kind) if args.cmd == "ingest" else build())
    return 0


if __name__ == "__main__":
    sys.exit(main())
