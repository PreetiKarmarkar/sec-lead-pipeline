#!/usr/bin/env python3
"""
run_all.py — runs the post-extraction stages in order, then builds the showcase:

    classify.py  ->  review.py  ->  route.py  ->  build_showcase.py

    python run_all.py                # the real thing (spends a few cents)
    python run_all.py --dry-run      # stand-in models, no cost, writes a separate page
    python run_all.py --limit 3      # only the first 3 leads
    python run_all.py --db copy.db   # work on a copy of the database

It deliberately does NOT run collect, filter, extract, enrich or clay_enrich:
those hit the SEC and Clay, and the extract stage is the one that costs real
money. Re-run those yourself when you want fresh data.

It also makes no Clay or Apollo calls. Contact lookups happen in the Claude Code
session (see route.py --todo / --ingest-clay), so a leads list with no contacts
yet still routes: the opener and CSV are produced, the contacts column stays empty.

Every stage is idempotent, so running this twice changes nothing and costs nothing
the second time. It stops at the first stage that fails.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time

import common
from common import log

HERE = common.PROJECT_ROOT


def run_stage(name: str, script: str, extra: list[str]) -> int:
    log.info("")
    log.info(">>> %s", name)
    started = time.time()
    proc = subprocess.run([sys.executable, str(HERE / script), *extra], cwd=HERE)
    log.info("<<< %s finished in %.1fs (exit %d)", name, time.time() - started, proc.returncode)
    return proc.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="stand-in models, no cost")
    ap.add_argument("--limit", type=int, default=None, help="process at most N leads per stage")
    ap.add_argument("--db", default=None, help="database path (default: data/leads.db)")
    ap.add_argument("--max-spend", type=float, default=None, help="cumulative project spend cap in dollars")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()
    common.setup_logging(args.verbose)

    shared = (["--db", args.db] if args.db else []) + (["-v"] if args.verbose else [])
    limit = ["--limit", str(args.limit)] if args.limit else []
    cap = ["--max-spend", str(args.max_spend)] if args.max_spend is not None else []
    dry = ["--dry-run"] if args.dry_run else []

    plan = [
        ("Stage 7  classify", "classify.py", dry + limit + cap + shared),
        ("Stage 8  review",   "review.py",   shared),
        ("Stage 9  route",    "route.py",    dry + limit + cap + shared),
        ("Showcase",          "build_showcase.py",
         shared + (["--allow-dryrun", "--out", "prototype/index.dryrun.html"] if args.dry_run else [])),
    ]

    for name, script, extra in plan:
        code = run_stage(name, script, extra)
        if code != 0:
            log.error("stopped: %s failed (exit %d)", name, code)
            return code

    conn = common.db(args.db)
    pending = conn.execute("SELECT COUNT(*) FROM v_lead_status WHERE status='pending_review'").fetchone()[0]
    if pending:
        log.warning("%d lead(s) are waiting for your decision and were held out of routing. "
                    "Run: python review.py --list", pending)
    log.info("")
    log.info("done. LLM spend so far across the whole project: $%.4f", common.spend_total(conn))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
