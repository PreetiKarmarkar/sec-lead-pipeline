#!/usr/bin/env python3
"""
STAGE 5 — report.py

Join everything, dedupe, and write the final scored CSV.

    python report.py
    python report.py --model claude-haiku-4-5 --min-score 50

DEDUPE HAPPENS HERE, NOT EARLIER
Stage 2 dedupes on (CIK, form type, fiscal period) — the filing level. This
stage dedupes on (CIK, weakness_type) — the LEAD level, keeping the highest fit
score. That distinction matters: the same company can file a 10-K AND an 8-K in
the same year both describing the same underlying reconciliation problem, and
you want ONE row on your list for that company/weakness pair, carrying its best
evidence, not two.

Nothing here mutates the database. Re-running just regenerates the CSV.
"""

from __future__ import annotations

import csv
import sys

import common
from common import log

CSV_COLUMNS = [
    "company_name", "ticker", "industry", "revenue", "revenue_tag",
    "weakness_type", "affected_area", "evidence_quote", "mentions_remediation",
    "is_remediated", "fit_score", "priority_flag", "filing_date", "filing_url",
]


def pick_default_model(conn) -> str | None:
    """
    When --model is not given, report on whichever model has the most rows —
    almost always the one you actually ran a full pass with, as opposed to a
    handful of comparison records from a different model.
    """
    row = conn.execute(
        "SELECT model, COUNT(*) c FROM extracted GROUP BY model ORDER BY c DESC LIMIT 1"
    ).fetchone()
    return row["model"] if row else None


def build_leads(conn, model: str, min_score: int) -> list[dict]:
    """
    The core query: join filtered + extracted + enriched, restrict to
    data-related hits from one model, dedupe to one row per (CIK, weakness
    type) keeping the best-scoring filing.
    """
    # filing_url lives on `filings`, not `filtered` — filtered only stores the
    # columns Stage 2's drop rules need, so we join back to filings for it.
    rows = conn.execute(
        """
        SELECT
            f.cik, f.company_name, f.ticker, f.filing_date, fi.filing_url,
            f.mentions_remediation,
            e.weakness_type, e.affected_area, e.evidence_quote,
            e.is_remediated, e.fit_score,
            en.sic_description AS industry, en.revenue, en.revenue_tag,
            en.priority_flag
        FROM filtered f
        JOIN filings fi ON fi.accession = f.accession AND fi.doc_name = f.doc_name
        JOIN extracted e ON e.accession = f.accession AND e.doc_name = f.doc_name
        LEFT JOIN enriched en ON en.cik = f.cik
        WHERE e.model = ? AND e.is_data_related = 1 AND e.fit_score >= ?
        ORDER BY e.fit_score DESC, f.filing_date DESC
        """,
        (model, min_score),
    ).fetchall()

    # Dedupe on (cik, weakness_type), keeping the first row seen — rows already
    # arrive sorted by fit_score DESC, filing_date DESC, so the first occurrence
    # of a key is exactly the one we want to keep.
    seen: set[tuple[str, str]] = set()
    leads = []
    for r in rows:
        key = (r["cik"], r["weakness_type"])
        if key in seen:
            continue
        seen.add(key)
        leads.append(dict(r))

    return leads


def write_csv(leads: list[dict], path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for lead in leads:
            writer.writerow(
                {
                    "company_name": lead["company_name"],
                    "ticker": lead["ticker"],
                    "industry": lead["industry"] or "",
                    "revenue": f"{lead['revenue']:.0f}" if lead["revenue"] else "",
                    "revenue_tag": lead["revenue_tag"] or "",
                    "weakness_type": lead["weakness_type"],
                    "affected_area": lead["affected_area"],
                    "evidence_quote": lead["evidence_quote"],
                    "mentions_remediation": bool(lead["mentions_remediation"]),
                    "is_remediated": bool(lead["is_remediated"]),
                    "fit_score": lead["fit_score"],
                    "priority_flag": lead["priority_flag"] or "standard",
                    "filing_date": lead["filing_date"],
                    "filing_url": lead["filing_url"],
                }
            )


def print_funnel(conn, model: str, leads_count: int, dupes_dropped: int) -> None:
    """
    Every number here is a query against tables written by earlier stages —
    never a value tallied by hand — so the funnel can never drift out of sync
    with what actually happened.
    """
    filings = conn.execute("SELECT COUNT(*) c FROM filings").fetchone()["c"]

    drop_rows = conn.execute(
        "SELECT rule, COUNT(*) c FROM filter_drops GROUP BY rule"
    ).fetchall()
    drops = {r["rule"]: r["c"] for r in drop_rows}
    survivors = conn.execute("SELECT COUNT(*) c FROM filtered").fetchone()["c"]

    ext = conn.execute(
        """
        SELECT
            SUM(pregate_pass = 0) AS gated,
            SUM(pregate_pass = 1) AS called,
            SUM(is_data_related = 1) AS related,
            COALESCE(SUM(cost_usd), 0) AS cost
        FROM extracted WHERE model = ?
        """,
        (model,),
    ).fetchone()
    errors = conn.execute(
        "SELECT COUNT(*) c FROM errors WHERE stage = 'extract' AND model = ?",
        (model,),
    ).fetchone()["c"]

    enriched_n = conn.execute("SELECT COUNT(*) c FROM enriched").fetchone()["c"]
    rev_found = conn.execute(
        "SELECT COUNT(*) c FROM enriched WHERE revenue IS NOT NULL"
    ).fetchone()["c"]
    high_priority = conn.execute(
        "SELECT COUNT(*) c FROM enriched WHERE priority_flag = 'high'"
    ).fetchone()["c"]

    log.info("")
    log.info("FUNNEL  (model: %s)", model)
    log.info("  Stage 1  filings collected                    %6d", filings)
    log.info("  Stage 2  dropped: SIC 6770 shell               %6d",
             drops.get("sic_6770_shell", 0))
    log.info("           dropped: no ticker                    %6d",
             drops.get("no_ticker", 0))
    log.info("           dropped: duplicate CIK/form/period     %6d",
             drops.get("duplicate_period", 0))
    log.info("           survivors                              %6d", survivors)
    log.info("  Stage 3  pre-gate rejected (free, no API call)  %6d", ext["gated"] or 0)
    log.info("           classified by %-20s      %6d  ($%.4f)",
             model, ext["called"] or 0, ext["cost"] or 0.0)
    log.info("           malformed -> errors                     %6d", errors)
    log.info("           is_data_related = true                  %6d", ext["related"] or 0)
    log.info("  Stage 4  companies enriched                     %6d", enriched_n)
    log.info("           revenue found                          %6d  (%d null)",
             rev_found, enriched_n - rev_found)
    log.info("           high-priority (regulated)               %6d", high_priority)
    log.info("  Stage 5  deduped on CIK + weakness type          %6d", -dupes_dropped)
    log.info("  QUALIFIED LEADS                                 %6d", leads_count)


def main() -> int:
    parser = common.base_parser(__doc__)
    parser.add_argument("--model", default=None,
                        help="which Stage 3 model's results to report on "
                             "(default: whichever has the most rows)")
    parser.add_argument("--min-score", type=int, default=0,
                        help="drop leads below this fit score (default: 0)")
    parser.add_argument("--output", default=None,
                        help="CSV path (default: data/output/qualified_leads.csv)")
    args = parser.parse_args()

    common.setup_logging(args.verbose)
    common.ensure_dirs()
    conn = common.db(args.db)

    with common.RunLogger(conn, "report", args) as run:
        model = args.model or pick_default_model(conn)
        if not model:
            log.error("no rows in `extracted` yet — run extract.py first")
            conn.close()
            return 1

        pre_dedupe = conn.execute(
            "SELECT COUNT(*) c FROM extracted "
            "WHERE model = ? AND is_data_related = 1 AND fit_score >= ?",
            (model, args.min_score),
        ).fetchone()["c"]

        leads = build_leads(conn, model, args.min_score)
        if args.limit:
            leads = leads[: args.limit]

        run.records_in = pre_dedupe
        run.records_out = len(leads)

        out_path = common.OUTPUT_DIR / "qualified_leads.csv"
        if args.output:
            out_path = common.PROJECT_ROOT / args.output
        write_csv(leads, out_path)

        print_funnel(conn, model, len(leads), pre_dedupe - len(leads))
        log.info("")
        log.info("wrote %d leads to %s", len(leads), out_path)

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
