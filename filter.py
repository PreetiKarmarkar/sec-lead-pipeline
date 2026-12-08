#!/usr/bin/env python3
"""
STAGE 2 — filter.py

Pure Python. No API calls, no network. Reads `filings`, drops the records that
can never become leads, and writes the survivors to `filtered`.

    python filter.py
    python filter.py --limit 10

THE THREE DROP RULES

  1. SIC 6770 — blank-check companies (SPACs and shells). These file constantly,
     almost always disclose a material weakness, and have no data team, no data,
     and no budget. Dropped BY SIC CODE, never by name pattern. Matching on
     names containing "Trust" or "Capital" or "Holdings" would silently throw
     away banks and insurers, which are among the best prospects in this dataset
     — regulated, data-heavy, and under constant examiner pressure.

  2. No ticker — EDGAR's search omits the ticker parenthetical for companies
     with no listed security. No ticker means no public equity to research and,
     usually, no enterprise data team to sell to.

  3. Duplicates on (CIK, form type, fiscal period) — the same filing often
     appears several times because the phrase occurs in the main document AND in
     exhibits, and amended filings repeat their predecessor's period. Keep the
     latest filing date. Deduping on WEAKNESS TYPE deliberately does not happen
     here: that field does not exist until Stage 3 has read the filing. It
     happens in Stage 5.

WHAT IS DELIBERATELY *NOT* A DROP RULE

  Remediation. A company that has just remediated a material weakness is not a
  worse prospect — it is often a better one. The auditor is still watching, the
  finding is still in the file, the budget is already approved, and a company
  that had one control failure frequently has another. So instead of dropping
  these, we set a `mentions_remediation` flag and let Stage 3's fit score weigh
  it (a remediated weakness scores lower, but never zero).
"""

from __future__ import annotations

import re
import sys

import common
from common import log

# SIC 6770 = "Blank Checks". The single code that identifies shell companies.
SHELL_SIC_CODES = {"6770"}

# Whitespace-tolerant because EDGAR's HTML breaks words across lines: the text
# "remediation\nplan" is common, and a plain substring search would miss it.
REMEDIATION_RE = re.compile(
    r"\b(remediat\w+|remedial\s+(?:plan|action|measure)s?)\b",
    re.IGNORECASE,
)


def mentions_remediation(text_path: str | None) -> int:
    """
    Does this filing discuss remediation?

    A flag, not a filter. Returns 0 when the text is unavailable rather than
    failing the record — a missing download should not change a company's
    qualification.
    """
    if not text_path:
        return 0
    try:
        with open(text_path, encoding="utf-8") as fh:
            return 1 if REMEDIATION_RE.search(fh.read()) else 0
    except OSError:
        return 0


def record_drop(conn, accession: str, doc_name: str, rule: str, detail: str = "") -> None:
    """Record why a filing was dropped, so per-rule counts are auditable facts."""
    conn.execute(
        """
        INSERT INTO filter_drops (accession, doc_name, rule, detail, dropped_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (accession, doc_name, rule) DO UPDATE SET
            detail = excluded.detail, dropped_at = excluded.dropped_at
        """,
        (accession, doc_name, rule, detail, common.utcnow()),
    )


def main() -> int:
    parser = common.base_parser(__doc__)
    args = parser.parse_args()
    common.setup_logging(args.verbose)

    conn = common.db(args.db)

    with common.RunLogger(conn, "filter", args) as run:
        # `filtered` is a pure function of `filings`, so we rebuild it from
        # scratch. That is the simplest possible idempotency: the output depends
        # only on the current input, never on what a previous run left behind.
        conn.execute("DELETE FROM filtered")
        conn.execute("DELETE FROM filter_drops")
        conn.commit()

        rows = conn.execute(
            """
            SELECT accession, doc_name, cik, company_name, ticker, sic,
                   form_type, root_form, period_ending, filing_date, raw_text_path
            FROM filings
            ORDER BY filing_date DESC, accession DESC
            """
        ).fetchall()

        run.records_in = len(rows)
        log.info("read %d filings", len(rows))

        drops = {"sic_6770_shell": 0, "no_ticker": 0, "duplicate_period": 0}
        survivors = []

        # ── Rules 1 and 2: row-by-row rejections ────────────────────────────
        for row in rows:
            if (row["sic"] or "").strip() in SHELL_SIC_CODES:
                record_drop(conn, row["accession"], row["doc_name"],
                            "sic_6770_shell", f"SIC {row['sic']} ({row['company_name']})")
                drops["sic_6770_shell"] += 1
                continue

            if not (row["ticker"] or "").strip():
                record_drop(conn, row["accession"], row["doc_name"],
                            "no_ticker", row["company_name"] or "")
                drops["no_ticker"] += 1
                continue

            survivors.append(row)

        # ── Rule 3: dedupe on (CIK, form type, fiscal period) ───────────────
        #
        # Rows arrive sorted newest-first, so the first occurrence of each key is
        # the one to keep and everything after it is a duplicate. period_ending
        # is normalised to "" when null so two rows that both lack a period are
        # still recognised as the same key.
        seen: dict[tuple[str, str, str], str] = {}
        kept = []
        for row in survivors:
            key = (row["cik"], row["form_type"] or "", row["period_ending"] or "")
            if key in seen:
                record_drop(
                    conn, row["accession"], row["doc_name"], "duplicate_period",
                    f"superseded by {seen[key]} (same CIK/form/period)",
                )
                drops["duplicate_period"] += 1
                continue
            seen[key] = row["accession"]
            kept.append(row)

        if args.limit:
            kept = kept[: args.limit]
            log.info("--limit %d applied to survivors", args.limit)

        # ── Write survivors ─────────────────────────────────────────────────
        for row in kept:
            conn.execute(
                """
                INSERT INTO filtered (
                    accession, doc_name, cik, company_name, ticker, sic,
                    form_type, root_form, period_ending, filing_date,
                    mentions_remediation, filtered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (accession, doc_name) DO UPDATE SET
                    mentions_remediation = excluded.mentions_remediation,
                    filtered_at          = excluded.filtered_at
                """,
                (row["accession"], row["doc_name"], row["cik"], row["company_name"],
                 row["ticker"], row["sic"], row["form_type"], row["root_form"],
                 row["period_ending"], row["filing_date"],
                 mentions_remediation(row["raw_text_path"]), common.utcnow()),
            )
        conn.commit()
        run.records_out = len(kept)

        # ── Report ──────────────────────────────────────────────────────────
        log.info("")
        log.info("DROPPED")
        log.info("  SIC 6770 (blank-check shell)   %5d", drops["sic_6770_shell"])
        log.info("  no ticker                      %5d", drops["no_ticker"])
        log.info("  duplicate CIK/form/period      %5d", drops["duplicate_period"])
        log.info("  %-30s %5d", "total dropped", sum(drops.values()))
        log.info("SURVIVORS                        %5d", len(kept))

        remed = conn.execute(
            "SELECT SUM(mentions_remediation) n FROM filtered"
        ).fetchone()["n"] or 0
        log.info("")
        log.info("  of which mention remediation   %5d  (kept and flagged, not dropped)",
                 remed)

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
