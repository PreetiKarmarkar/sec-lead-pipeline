#!/usr/bin/env python3
"""
STAGE 8 — review.py

A human checkpoint for the leads the classifier was not sure about.

    python review.py                              # refresh the queue
    python review.py --list                       # show what needs a decision
    python review.py --list --all                 # show every lead and its status
    python review.py --set <CIK> enterprise       # approve as enterprise
    python review.py --set <CIK> mid_market       # approve as mid-market
    python review.py --set <CIK> skip             # drop the lead from routing
    python review.py --clear <CIK>                # take a decision back

THE RULES
  - A lead whose FINAL confidence (after any Sonnet re-check) is at or above the
    review bar (common.REVIEW_THRESHOLD, default 0.7) passes through automatically.
  - Anything below is flagged needs_review with the reason, and is held back
    from Stage 9 until you decide.
  - Your decision always overrides the classifier, and it survives re-runs of
    classify.py and of this script. Refreshing the queue never erases a decision.

This stage makes no API calls and costs nothing.
"""

from __future__ import annotations

import sys

import common
from common import log

VALID = ("enterprise", "mid_market", "skip")


def reason_for(row, threshold: float) -> str:
    """Say WHY a lead is flagged, in a form a person can act on."""
    parts = [f"final confidence {row['confidence']:.2f} is below {threshold:.2f}"]
    if row["escalated"]:
        h = f"Haiku said {row['haiku_category']} ({row['haiku_confidence']:.2f})"
        if row["sonnet_category"]:
            s = f"Sonnet said {row['sonnet_category']} ({row['sonnet_confidence']:.2f})"
            tail = ("they disagree" if row["haiku_category"] != row["sonnet_category"]
                    else "they agree but neither is sure")
            parts.append(f"{h}, then {s}; {tail}")
        else:
            parts.append(f"{h}; the Sonnet re-check did not return a valid answer")
    return "; ".join(parts)


def refresh(conn, threshold: float) -> tuple[int, int]:
    """
    Rebuild the queue from `classified`, keeping every existing decision.

    One row per classified lead, flagged or not, so the showcase can say how many
    passed automatically as well as how many needed a person.
    """
    rows = conn.execute("SELECT * FROM classified").fetchall()
    flagged = 0
    for r in rows:
        needs = int(r["confidence"] < threshold)
        flagged += needs
        reason = reason_for(r, threshold) if needs else "auto-approved: confidence at or above threshold"
        # ON CONFLICT updates everything EXCEPT decision/decided_at: a human's
        # choice is never overwritten by a refresh.
        conn.execute(
            """
            INSERT INTO review_queue (cik, needs_review, reason, final_confidence,
                                      classifier_category)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (cik) DO UPDATE SET
                needs_review = excluded.needs_review, reason = excluded.reason,
                final_confidence = excluded.final_confidence,
                classifier_category = excluded.classifier_category
            """,
            (r["cik"], needs, reason, r["confidence"], r["category"]))
    # A lead removed from `classified` should not linger in the queue.
    conn.execute("DELETE FROM review_queue WHERE cik NOT IN (SELECT cik FROM classified)")
    conn.commit()
    return len(rows), flagged


def show(conn, include_all: bool) -> None:
    rows = conn.execute(
        "SELECT v.*, c.haiku_confidence, c.escalated FROM v_lead_status v "
        "JOIN classified c ON c.cik = v.cik ORDER BY v.confidence ASC, v.company_name"
    ).fetchall()
    shown = [r for r in rows if include_all or r["status"] == "pending_review"]

    if not shown:
        log.info("nothing waiting for review." if not include_all else "no leads classified yet.")
        return
    log.info("%-12s %-30s %-10s %-5s %s", "CIK", "COMPANY", "AS", "CONF", "STATUS / REASON")
    for r in shown:
        status = r["status"] + (f" ({r['decision']})" if r["decision"] else "")
        log.info("%-12s %-30s %-10s %.2f  %s", r["cik"], r["company_name"][:30],
                 r["effective_category"], r["confidence"], status)
        if r["status"] == "pending_review":
            log.info("%-12s   why: %s", "", r["reason"])


def main() -> int:
    parser = common.base_parser(__doc__)
    parser.add_argument("--list", action="store_true", help="show leads waiting for review")
    parser.add_argument("--all", action="store_true", help="with --list: show every lead")
    parser.add_argument("--set", nargs=2, metavar=("CIK", "DECISION"),
                        help="enterprise | mid_market | skip")
    parser.add_argument("--clear", metavar="CIK", help="remove a manual decision")
    parser.add_argument("--threshold", type=float, default=common.REVIEW_THRESHOLD,
                        help=f"flag leads below this final confidence (default {common.REVIEW_THRESHOLD}, "
                             "from REVIEW_THRESHOLD)")
    args = parser.parse_args()

    common.setup_logging(args.verbose)
    conn = common.db(args.db)

    with common.RunLogger(conn, "review", args) as run:
        total, flagged = refresh(conn, args.threshold)
        run.records_in, run.records_out = total, total - flagged
        log.info("%d leads: %d passed automatically, %d flagged for review",
                 total, total - flagged, flagged)

        if args.set:
            cik, decision = args.set
            cik = cik.zfill(10)
            if decision not in VALID:
                log.error("decision must be one of: %s", ", ".join(VALID))
                return 2
            cur = conn.execute(
                "UPDATE review_queue SET decision = ?, decided_at = ? WHERE cik = ?",
                (decision, common.utcnow(), cik))
            conn.commit()
            if cur.rowcount == 0:
                log.error("no classified lead with CIK %s (run --list --all to see CIKs)", cik)
                return 2
            log.info("recorded: %s -> %s", cik, decision)

        if args.clear:
            conn.execute("UPDATE review_queue SET decision = NULL, decided_at = NULL "
                         "WHERE cik = ?", (args.clear.zfill(10),))
            conn.commit()
            log.info("cleared decision for %s", args.clear.zfill(10))

        if args.list or args.all:
            show(conn, include_all=args.all)

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
