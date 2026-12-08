"""
leads.py — the one place that assembles "a lead" for Stages 7-9 and the showcase.

Not a pipeline stage. Like common.py, it exists so four scripts do not each carry
their own copy of the same join and slowly drift apart.

A lead is ONE company: its best data-related finding (highest fit score, newest
filing as the tiebreak) joined with the SEC enrichment (Stage 4) and the Clay
signals (Stage 6). The result matches the rows of qualified_leads.csv.
"""

from __future__ import annotations

import json
import sqlite3

DEFAULT_EXTRACT_MODEL = "claude-haiku-4-5"


def _json(value):
    """Signals are stored as JSON text. Tolerate NULL and junk rather than crash."""
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def load_leads(conn: sqlite3.Connection, model: str = DEFAULT_EXTRACT_MODEL) -> list[dict]:
    rows = conn.execute(
        """
        SELECT f.cik, f.company_name, f.ticker, f.sic, f.form_type, f.root_form,
               f.filing_date, fi.filing_url, e.accession, e.doc_name,
               e.weakness_type, e.affected_area, e.evidence_quote,
               e.is_remediated, e.fit_score, e.reasoning AS extract_reasoning,
               en.sic_description AS industry, en.revenue, en.priority_flag,
               ce.domain, ce.domain_confidence, ce.headcount, ce.cdo_title,
               ce.people_sampled, ce.warehouse_signals, ce.tooling_signals,
               ce.dq_tool_signals, ce.catalog_signals, ce.regulatory_exposure
        FROM extracted e
        JOIN filtered f  ON f.accession = e.accession AND f.doc_name = e.doc_name
        JOIN filings  fi ON fi.accession = e.accession AND fi.doc_name = e.doc_name
        LEFT JOIN enriched en        ON en.cik = f.cik
        LEFT JOIN clay_enrichment ce ON ce.cik = f.cik
        WHERE e.model = ? AND e.is_data_related = 1
        ORDER BY e.fit_score DESC, f.filing_date DESC, f.accession DESC
        """,
        (model,),
    ).fetchall()

    # Rows arrive best-first, so the first row seen per CIK is the lead's best
    # finding. Later rows for the same company are weaker or older duplicates.
    seen: set[str] = set()
    leads: list[dict] = []
    for r in rows:
        if r["cik"] in seen:
            continue
        seen.add(r["cik"])
        d = dict(r)
        for key in ("warehouse_signals", "tooling_signals", "dq_tool_signals",
                    "catalog_signals"):
            d[key] = _json(d.get(key))
        leads.append(d)
    return leads
