#!/usr/bin/env python3
"""
STAGE 4 — enrich.py

For every company where Stage 3 found a data-related weakness, fetch company
metadata and annual revenue from EDGAR, and flag regulated industries as
high priority.

    python enrich.py
    python enrich.py --limit 10

No LLM calls here — this stage is free, it just makes more SEC requests.

TWO ENDPOINTS, TWO DIFFERENT JOBS

  Submissions (data.sec.gov/submissions/CIK##########.json)
    Industry description, state, fiscal year end, exchange. No size data here —
    that is what companyfacts is for.

  Companyfacts (data.sec.gov/api/xbrl/companyfacts/CIK##########.json)
    Every XBRL fact the company has ever reported. We only want one thing out
    of it: the most recent ANNUAL revenue figure. Verified live against real
    company data (JPMorgan, CIK 0000019617) that this requires two things a
    naive implementation gets wrong:
      1. "Most recent value" is not "most recent annual value" — the array mixes
         quarters and years, so we filter on duration (end - start >= 11 months)
         before taking the latest one.
      2. Not every company reports "Revenues". Banks report interest income
         instead: JPMorgan has no RevenueFromContractWithCustomerExcluding...
         tag at all, and its InterestAndDividendIncomeOperating values are
         stale (last annual point: 2011) but present. We try three tags in
         order and record which one actually produced the number, so a bank's
         missing "revenue" doesn't read as a data problem in the CSV.

Revenue is left NULL, never a failure, when none of the three tags has an
annual value — a lead should never be dropped over a missing financial fact.
"""

from __future__ import annotations

import json
import sys
from datetime import date

import common
from common import log

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

# Tried in this order; the first tag with a usable annual value wins.
# Verified live: JPMorgan has Revenues but not tag #2, and has a stale-but-
# present tag #3. Tag #4 was added after a real production run turned up
# BayFirst Financial Corp (SIC 6022, a community bank) reporting under
# "InterestIncomeOperating" rather than "InterestAndDividendIncomeOperating" —
# both are valid US-GAAP interest-income tags and different banks pick
# different ones depending on filer software / XBRL taxonomy version.
REVENUE_TAGS = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "InterestAndDividendIncomeOperating",   # banks report this instead of revenue
    "InterestIncomeOperating",              # ...or this — same concept, different tag
]

# SIC ranges that mean "regulated industry, examiner pressure, sells well to us":
# banking/finance, insurance, healthcare, and pharma (which the plan's own
# probe turned up as SIC 2836, biologicals — grouped with the 283x pharma range).
REGULATED_SIC_RANGES = [
    (6000, 6299),   # depository & non-depository credit institutions, banks
    (6300, 6499),   # insurance
    (8000, 8099),   # health services
    (2830, 2839),   # pharmaceutical preparations & biological products
]


def is_regulated(sic: str | None) -> bool:
    if not sic or not sic.isdigit():
        return False
    code = int(sic)
    return any(lo <= code <= hi for lo, hi in REGULATED_SIC_RANGES)


def annual_points(fact_units: list[dict], min_months: int = 11) -> list[dict]:
    """
    Filter a companyfacts unit array down to annual (10-K, full-year duration)
    data points, sorted oldest to newest.

    This is the check that a naive "take the last item" implementation misses:
    the array interleaves quarterly (10-Q) and annual (10-K) values, and taking
    the literal last entry usually returns a quarter's revenue mislabeled as the
    year's.
    """
    out = []
    for pt in fact_units:
        if pt.get("form") not in ("10-K", "10-K/A"):
            continue
        start, end = pt.get("start"), pt.get("end")
        if not start or not end:
            continue
        try:
            s, e = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError:
            continue
        months = (e.year - s.year) * 12 + (e.month - s.month)
        if months >= min_months:
            out.append(pt)
    out.sort(key=lambda p: p["end"])
    return out


def fetch_revenue(cik: str) -> tuple[float | None, str | None, str | None, str | None]:
    """
    Returns (value, tag_used, period_end, unit). All None if no tag yields a
    usable annual figure — a normal, non-fatal outcome for e.g. small companies
    that haven't filed a 10-K with XBRL yet.
    """
    try:
        resp = common.sec_get(COMPANYFACTS_URL.format(cik=cik))
    except common.SECError as exc:
        log.debug("companyfacts fetch failed for CIK %s: %s", cik, exc)
        return None, None, None, None

    facts = resp.json().get("facts", {}).get("us-gaap", {})

    for tag in REVENUE_TAGS:
        entry = facts.get(tag)
        if not entry:
            continue
        units = entry.get("units", {})
        # USD is by far the common case; fall back to whatever unit is present
        # rather than assuming USD and silently finding nothing.
        unit_key = "USD" if "USD" in units else next(iter(units), None)
        if not unit_key:
            continue
        points = annual_points(units[unit_key])
        if points:
            latest = points[-1]
            return float(latest["val"]), tag, latest["end"], unit_key

    return None, None, None, None


def fetch_submission_metadata(cik: str) -> dict:
    resp = common.sec_get(SUBMISSIONS_URL.format(cik=cik))
    data = resp.json()

    # Verified live: stateOfIncorporation can be an empty string on a real
    # company, so we fall back to the business address's state.
    state = (data.get("stateOfIncorporation") or "").strip()
    if not state:
        state = (data.get("addresses", {}).get("business", {}) or {}).get(
            "stateOrCountry", ""
        )

    exchanges = data.get("exchanges") or []
    tickers = data.get("tickers") or []

    return {
        "company_name": data.get("name"),
        "sic": data.get("sic"),
        "sic_description": data.get("sicDescription"),
        "state": state or None,
        "fiscal_year_end": data.get("fiscalYearEnd"),
        "exchange": exchanges[0] if exchanges else None,
        "tickers": json.dumps(tickers) if tickers else None,
    }


def upsert_enriched(conn, cik: str, meta: dict, revenue: tuple) -> None:
    value, tag, period_end, unit = revenue
    conn.execute(
        """
        INSERT INTO enriched (
            cik, company_name, sic, sic_description, state, fiscal_year_end,
            exchange, tickers, revenue, revenue_tag, revenue_period_end,
            revenue_unit, is_regulated, priority_flag, enriched_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT (cik) DO UPDATE SET
            company_name=excluded.company_name, sic=excluded.sic,
            sic_description=excluded.sic_description, state=excluded.state,
            fiscal_year_end=excluded.fiscal_year_end, exchange=excluded.exchange,
            tickers=excluded.tickers, revenue=excluded.revenue,
            revenue_tag=excluded.revenue_tag,
            revenue_period_end=excluded.revenue_period_end,
            revenue_unit=excluded.revenue_unit, is_regulated=excluded.is_regulated,
            priority_flag=excluded.priority_flag, enriched_at=excluded.enriched_at
        """,
        (cik, meta["company_name"], meta["sic"], meta["sic_description"],
         meta["state"], meta["fiscal_year_end"], meta["exchange"], meta["tickers"],
         value, tag, period_end, unit,
         int(is_regulated(meta["sic"])),
         "high" if is_regulated(meta["sic"]) else "standard",
         common.utcnow()),
    )
    conn.commit()


def main() -> int:
    parser = common.base_parser(__doc__)
    parser.add_argument("--refresh", action="store_true",
                        help="re-fetch companies already enriched")
    parser.add_argument("--model", default=None,
                        help="only enrich companies whose Stage 3 verdict came "
                             "from this model (default: any model)")
    args = parser.parse_args()

    common.setup_logging(args.verbose)
    common.sec_contact_email()

    conn = common.db(args.db)

    with common.RunLogger(conn, "enrich", args) as run:
        query = """
            SELECT DISTINCT f.cik
            FROM extracted e
            JOIN filtered f ON f.accession = e.accession AND f.doc_name = e.doc_name
            WHERE e.is_data_related = 1
        """
        params: list = []
        if args.model:
            query += " AND e.model = ?"
            params.append(args.model)
        query += " ORDER BY f.cik"

        ciks = [r["cik"] for r in conn.execute(query, params)]

        if not args.refresh:
            already = {
                r["cik"] for r in conn.execute("SELECT cik FROM enriched")
            }
            before = len(ciks)
            ciks = [c for c in ciks if c not in already]
            if before != len(ciks):
                log.info("skipping %d already enriched (use --refresh to redo)",
                         before - len(ciks))

        if args.limit:
            ciks = ciks[: args.limit]

        run.records_in = len(ciks)
        log.info("enriching %d companies", len(ciks))

        ok, revenue_found, regulated, failed = 0, 0, 0, 0
        for i, cik in enumerate(ciks, 1):
            try:
                meta = fetch_submission_metadata(cik)
            except common.SECError as exc:
                common.log_error(conn, "enrich", "http_error", str(exc), accession=cik)
                failed += 1
                continue

            revenue = fetch_revenue(cik)
            upsert_enriched(conn, cik, meta, revenue)

            ok += 1
            if revenue[0] is not None:
                revenue_found += 1
            if is_regulated(meta["sic"]):
                regulated += 1

            if i % 25 == 0:
                log.info("  [%d/%d] enriched", i, len(ciks))

        run.records_out = ok

        log.info("")
        log.info("STAGE 4 RESULTS")
        log.info("  companies enriched          %5d", ok)
        log.info("  revenue found                %5d  (%d null)",
                 revenue_found, ok - revenue_found)
        log.info("  high-priority (regulated)    %5d", regulated)
        log.info("  failed lookups               %5d", failed)

        if ok:
            log.info("")
            log.info("  revenue tag usage:")
            for r in conn.execute(
                "SELECT revenue_tag, COUNT(*) c FROM enriched "
                "WHERE revenue_tag IS NOT NULL GROUP BY revenue_tag ORDER BY c DESC"
            ):
                log.info("    %-55s %5d", r["revenue_tag"], r["c"])

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
