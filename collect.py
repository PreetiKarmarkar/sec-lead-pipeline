#!/usr/bin/env python3
"""
STAGE 1 — collect.py

Query EDGAR full-text search for the exact phrase "material weakness" in 10-K
and 8-K filings over the last 12 months, store one row per matching document,
then download each document and save it as plain text under data/raw/.

    python collect.py --limit 10 --months 1     # test on a small slice first
    python collect.py                           # the full 12 months

WHY THE MONTHLY SPLIT
The phrase "material weakness" appears in most 10-Ks — usually in the boilerplate
that says the company did NOT find one. Twelve months of 10-Ks is ~4,200 hits,
and EDGAR's search caps any single query at 10,000 results (from + size <= 10000,
verified against the live API). One query for the whole year would work today but
sits close enough to the cap to be fragile, and it would tell you nothing about
where the hits fall. Querying month by month keeps every window far under the
cap, gives you the per-month hit counts, and — because each window is recorded
in `fts_queries` — lets an interrupted run resume where it stopped.

If a month somehow exceeds 9,000 hits, it is automatically re-queried as weekly
windows. That is what makes "no hits are lost" a property of the design rather
than a hope.

WHICH DOCUMENT WE DOWNLOAD
EDGAR's search returns one hit per DOCUMENT, and its `_id` is "<accession>:<file>"
— the file that actually contains the phrase. That is what we download. For 8-Ks
the material-weakness language usually lives in an exhibit rather than in the
one-page 8-K body, so fetching the nominal "primary document" would systematically
throw away the evidence. We store `is_primary_doc` so the distinction is visible.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date, timedelta

import common
from common import log

# ─────────────────────────────────────────────────────────────────────────────
# EDGAR full-text search
#
# Endpoint and response shape verified live against the SEC API, not recalled.
# A hit looks like:
#   {"_id": "0001731122-26-001164:e7887_10ka.htm",
#    "_source": {"ciks": ["0001314052"],
#                "display_names": ["ANAVEX LIFE SCIENCES CORP.  (AVXL)  (CIK 0001314052)"],
#                "sics": ["2836"], "form": "10-K/A", "root_forms": ["10-K"],
#                "adsh": "0001731122-26-001164", "file_date": "2026-08-28",
#                "period_ending": "2025-09-30", "sequence": 1, "items": []}}
# ─────────────────────────────────────────────────────────────────────────────

FTS_URL = "https://efts.sec.gov/LATEST/search-index"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"

# The phrase goes to EDGAR wrapped in quotes so it is matched as an exact phrase
# rather than as the two words "material" and "weakness" appearing anywhere.
SEARCH_PHRASE = '"material weakness"'

PAGE_SIZE = 100          # EDGAR's page size; not configurable on this endpoint
MAX_FROM = 9900          # from + size <= 10000, so the last usable offset is 9900
SPLIT_THRESHOLD = 9000   # above this in one window, re-query it weekly

# Forms to search. S-1s are deliberately excluded: a company still going public
# has no audit history, no remediation deadline, and no budget line yet.
DEFAULT_FORMS = ["10-K", "8-K"]

# "NAME  (TICKER)  (CIK 0001234567)". Companies without a listed ticker simply
# omit the first parenthetical, which is exactly the signal Stage 2 filters on.
_TICKER_RE = re.compile(r"\(([A-Z0-9.\-]+(?:,\s*[A-Z0-9.\-]+)*)\)\s*\(CIK", re.I)


def month_windows(months: int, today: date | None = None) -> list[tuple[str, str, str]]:
    """
    Build (label, start, end) windows covering the last `months` calendar months,
    oldest first. The most recent window ends today.
    """
    today = today or date.today()
    windows: list[tuple[str, str, str]] = []

    # Walk back month by month from the current month.
    year, month = today.year, today.month
    for _ in range(months):
        start = date(year, month, 1)
        # First day of the following month, minus one day = last day of this one.
        nxt = date(year + (month == 12), (month % 12) + 1, 1)
        end = min(nxt - timedelta(days=1), today)
        windows.append((f"{year:04d}-{month:02d}", start.isoformat(), end.isoformat()))
        month -= 1
        if month == 0:
            year, month = year - 1, 12

    return list(reversed(windows))


def week_windows(label: str, start: str, end: str) -> list[tuple[str, str, str]]:
    """Split one window into 7-day sub-windows, for months too dense to page through."""
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    out, i, cur = [], 1, s
    while cur <= e:
        stop = min(cur + timedelta(days=6), e)
        out.append((f"{label}-w{i}", cur.isoformat(), stop.isoformat()))
        cur, i = stop + timedelta(days=1), i + 1
    return out


def parse_hit(hit: dict, query_label: str) -> dict | None:
    """
    Turn one raw search hit into a `filings` row.

    Returns None for a hit we cannot key — malformed entries exist in EDGAR's
    index and are not worth failing a whole month over.
    """
    src = hit.get("_source", {})

    # "_id" is "<accession>:<filename>". Both halves are needed: the accession
    # identifies the filing, the filename identifies which document matched.
    raw_id = hit.get("_id", "")
    if ":" not in raw_id:
        return None
    accession, doc_name = raw_id.split(":", 1)
    if not accession or not doc_name:
        return None

    ciks = src.get("ciks") or []
    if not ciks:
        return None
    cik = str(ciks[0]).zfill(10)

    # display_names: "ANAVEX LIFE SCIENCES CORP.  (AVXL)  (CIK 0001314052)"
    display = (src.get("display_names") or [""])[0]
    company_name = re.split(r"\s{2,}\(", display)[0].strip() or None

    tickers: list[str] = []
    m = _TICKER_RE.search(display)
    if m:
        tickers = [t.strip().upper() for t in m.group(1).split(",") if t.strip()]

    sics = src.get("sics") or []
    root_forms = src.get("root_forms") or []

    # Accession with dashes stripped is the directory name in the Archives path.
    acc_nodash = accession.replace("-", "")
    cik_int = str(int(cik))  # Archives paths use the unpadded CIK

    return {
        "accession": accession,
        "doc_name": doc_name,
        "cik": cik,
        "company_name": company_name,
        "ticker": tickers[0] if tickers else None,
        "all_tickers": json.dumps(tickers) if tickers else None,
        "sic": str(sics[0]) if sics else None,
        "form_type": src.get("form"),
        "root_form": root_forms[0] if root_forms else src.get("form"),
        "items": json.dumps(src.get("items") or []),
        "filing_date": src.get("file_date"),
        "period_ending": src.get("period_ending"),
        "filing_url": f"{ARCHIVES}/{cik_int}/{acc_nodash}/{doc_name}",
        "index_url": f"{ARCHIVES}/{cik_int}/{acc_nodash}/{accession}-index.htm",
        "is_primary_doc": 1 if src.get("sequence") == 1 else 0,
        "query_month": query_label,
    }


def upsert_filing(conn, row: dict) -> None:
    """
    Insert or update one filing row.

    ON CONFLICT DO UPDATE is what makes re-running collect.py a no-op rather than
    a source of duplicates. Note that the download columns are deliberately NOT
    touched here — a re-collected row keeps whatever text it already has.
    """
    conn.execute(
        """
        INSERT INTO filings (
            accession, doc_name, cik, company_name, ticker, all_tickers, sic,
            form_type, root_form, items, filing_date, period_ending,
            filing_url, index_url, is_primary_doc, query_month,
            download_status, first_seen_at, updated_at
        ) VALUES (
            :accession, :doc_name, :cik, :company_name, :ticker, :all_tickers, :sic,
            :form_type, :root_form, :items, :filing_date, :period_ending,
            :filing_url, :index_url, :is_primary_doc, :query_month,
            'pending', :now, :now
        )
        ON CONFLICT (accession, doc_name) DO UPDATE SET
            cik            = excluded.cik,
            company_name   = excluded.company_name,
            ticker         = excluded.ticker,
            all_tickers    = excluded.all_tickers,
            sic            = excluded.sic,
            form_type      = excluded.form_type,
            root_form      = excluded.root_form,
            items          = excluded.items,
            filing_date    = excluded.filing_date,
            period_ending  = excluded.period_ending,
            filing_url     = excluded.filing_url,
            index_url      = excluded.index_url,
            is_primary_doc = excluded.is_primary_doc,
            updated_at     = excluded.updated_at
        """,
        {**row, "now": common.utcnow()},
    )


def search_window(conn, form: str, label: str, start: str, end: str,
                  hard_limit: int | None = None) -> int:
    """
    Query one (form, date-window) pair, paging until exhausted, and upsert the rows.

    Returns the number of hits captured.
    """
    params = {
        "q": SEARCH_PHRASE,
        "forms": form,
        "startdt": start,
        "enddt": end,
        "from": 0,
    }

    resp = common.sec_get(FTS_URL, params=params)
    payload = resp.json()
    total = int(payload.get("hits", {}).get("total", {}).get("value", 0))

    # The per-month hit count you asked to see.
    log.info("  %-5s %-12s %s..%s  hits=%d", form, label, start, end, total)

    # Too dense to page through safely: split into weeks and recurse.
    if total > SPLIT_THRESHOLD:
        log.warning(
            "  %s %s has %d hits (> %d) — splitting into weekly windows so none are lost",
            form, label, total, SPLIT_THRESHOLD,
        )
        captured = 0
        for wlabel, wstart, wend in week_windows(label, start, end):
            captured += search_window(conn, form, wlabel, wstart, wend, hard_limit)
            if hard_limit and captured >= hard_limit:
                break
        return captured

    captured, pages = 0, 0
    offset = 0
    while offset <= MAX_FROM:
        if pages > 0:  # page 0 is already in hand from the count query above
            params["from"] = offset
            payload = common.sec_get(FTS_URL, params=params).json()

        hits = payload.get("hits", {}).get("hits", [])
        if not hits:
            break

        for hit in hits:
            row = parse_hit(hit, label)
            if row is None:
                continue
            upsert_filing(conn, row)
            captured += 1
            if hard_limit and captured >= hard_limit:
                break

        conn.commit()
        pages += 1

        if hard_limit and captured >= hard_limit:
            break
        offset += PAGE_SIZE
        if offset >= total:
            break

    truncated = 1 if total > MAX_FROM + PAGE_SIZE else 0
    if truncated:
        log.error(
            "  %s %s: %d hits exceeds the %d result cap — SOME HITS WERE LOST",
            form, label, total, MAX_FROM + PAGE_SIZE,
        )

    # Only mark the window complete if we actually paged through all of it. A run
    # cut short by --limit must NOT be recorded as done, or the next full run
    # would skip the window and silently lose the rest of its hits.
    complete = 0 if (hard_limit is not None and captured >= hard_limit
                     and captured < total) else 1

    conn.execute(
        """
        INSERT INTO fts_queries (form, window_label, start_date, end_date,
                                 total_hits, rows_captured, pages_fetched,
                                 truncated, completed, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (form, window_label) DO UPDATE SET
            total_hits    = excluded.total_hits,
            rows_captured = excluded.rows_captured,
            pages_fetched = excluded.pages_fetched,
            truncated     = excluded.truncated,
            -- never downgrade a completed window back to incomplete
            completed     = MAX(fts_queries.completed, excluded.completed),
            fetched_at    = excluded.fetched_at
        """,
        (form, label, start, end, total, captured, pages, truncated,
         complete, common.utcnow()),
    )
    conn.commit()
    return captured


def download_pending(conn, limit: int | None = None) -> tuple[int, int]:
    """
    Download every filing document we do not already have on disk.

    Separated from the search phase so that a failure here never costs you the
    search results, and so a re-run only fetches what is genuinely missing —
    which is what makes the stage resumable after a Ctrl-C.
    """
    common.ensure_dirs()

    rows = conn.execute(
        """
        SELECT accession, doc_name, filing_url, raw_text_path
        FROM filings
        WHERE download_status != 'ok' OR raw_text_path IS NULL
        ORDER BY filing_date DESC
        """
    ).fetchall()

    if limit:
        rows = rows[:limit]

    ok, failed = 0, 0
    for i, row in enumerate(rows, 1):
        # Filename is flat and deterministic, so the same document always maps to
        # the same path and we can tell at a glance what is already downloaded.
        safe_doc = re.sub(r"[^A-Za-z0-9._-]", "_", row["doc_name"])
        path = common.RAW_DIR / f"{row['accession']}_{safe_doc}.txt"

        if path.exists() and path.stat().st_size > 0:
            conn.execute(
                "UPDATE filings SET raw_text_path=?, text_chars=?, download_status='ok' "
                "WHERE accession=? AND doc_name=?",
                (str(path), path.stat().st_size, row["accession"], row["doc_name"]),
            )
            conn.commit()
            ok += 1
            continue

        try:
            text = common.fetch_document_text(row["filing_url"])
            if not text.strip():
                raise common.SECError("document produced no text")
            path.write_text(text, encoding="utf-8")
            conn.execute(
                "UPDATE filings SET raw_text_path=?, text_chars=?, "
                "download_status='ok', download_error=NULL, updated_at=? "
                "WHERE accession=? AND doc_name=?",
                (str(path), len(text), common.utcnow(),
                 row["accession"], row["doc_name"]),
            )
            ok += 1
        except Exception as exc:  # noqa: BLE001 — one bad document must not stop the run
            conn.execute(
                "UPDATE filings SET download_status='failed', download_error=?, "
                "updated_at=? WHERE accession=? AND doc_name=?",
                (str(exc)[:500], common.utcnow(), row["accession"], row["doc_name"]),
            )
            common.log_error(
                conn, "collect", "download_failed", str(exc),
                accession=row["accession"], doc_name=row["doc_name"],
            )
            failed += 1

        conn.commit()
        if i % 25 == 0:
            log.info("  downloaded %d/%d (%d failed)", i, len(rows), failed)

    return ok, failed


def main() -> int:
    parser = common.base_parser(__doc__)
    parser.add_argument("--months", type=int, default=12,
                        help="how many months back to search (default: 12)")
    parser.add_argument("--forms", default=",".join(DEFAULT_FORMS),
                        help="comma-separated form types (default: 10-K,8-K)")
    parser.add_argument("--skip-download", action="store_true",
                        help="search and store metadata only, download nothing")
    parser.add_argument("--skip-search", action="store_true",
                        help="download pending documents only, run no searches")
    parser.add_argument("--recollect", action="store_true",
                        help="re-query windows already marked complete")
    args = parser.parse_args()

    common.setup_logging(args.verbose)
    common.ensure_dirs()
    common.sec_contact_email()  # fail fast and loudly if it is not set

    conn = common.db(args.db)
    forms = [f.strip() for f in args.forms.split(",") if f.strip()]

    with common.RunLogger(conn, "collect", args) as run:
        if not args.skip_search:
            windows = month_windows(args.months)
            log.info(
                "searching %s for %s across %d month(s): %s..%s",
                ", ".join(forms), SEARCH_PHRASE, args.months,
                windows[0][1], windows[-1][2],
            )

            total_captured = 0
            for form in forms:
                for label, start, end in windows:
                    if not args.recollect:
                        done = conn.execute(
                            "SELECT completed FROM fts_queries "
                            "WHERE form=? AND window_label=?",
                            (form, label),
                        ).fetchone()
                        if done and done["completed"]:
                            log.info("  %-5s %-12s already collected, skipping",
                                     form, label)
                            continue

                    remaining = (args.limit - total_captured) if args.limit else None
                    total_captured += search_window(
                        conn, form, label, start, end, hard_limit=remaining
                    )

                    if args.limit and total_captured >= args.limit:
                        log.info("reached --limit %d, stopping search", args.limit)
                        break
                if args.limit and total_captured >= args.limit:
                    break

            log.info("search complete: %d hits captured this run", total_captured)

        if not args.skip_download:
            log.info("downloading filing documents...")
            ok, failed = download_pending(conn, limit=args.limit)
            log.info("downloads: %d ok, %d failed", ok, failed)

        run.records_in = conn.execute("SELECT COUNT(*) c FROM filings").fetchone()["c"]
        run.records_out = conn.execute(
            "SELECT COUNT(*) c FROM filings WHERE download_status='ok'"
        ).fetchone()["c"]

    # A compact end-of-stage summary of what is now in the database.
    log.info("")
    log.info("FILINGS IN DATABASE")
    for r in conn.execute(
        "SELECT root_form, COUNT(*) c, SUM(download_status='ok') dl "
        "FROM filings GROUP BY root_form ORDER BY c DESC"
    ):
        log.info("  %-8s %5d filings, %d downloaded", r["root_form"], r["c"], r["dl"])

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
