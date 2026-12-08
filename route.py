#!/usr/bin/env python3
"""
STAGE 9 — route.py

Takes the APPROVED leads (auto-approved or approved by you in review.py) and
prepares them for outreach: who to contact, and what to say first.

    python route.py                       # openers + data/output/routed_leads.csv
    python route.py --dry-run             # same flow, stand-in openers, $0
    python route.py --todo                # which contact lookups are still needed
    python route.py --ingest-clay FILE    # save Clay "Find People" results
    python route.py --ingest FILE         # save contact records (e.g. from Apollo)

PART A — CONTACTS (top 5 approved leads by fit score only)
Two roles per company: the person who owns the audit fix (CFO or Controller) and
the likely buyer (Chief Data Officer or head of data / data platform).

Clay and Apollo are reached through the Claude Code session, not from a script, so
the lookups happen there. This script decides WHAT to look up (--todo), keeps the
results (--ingest-*), and never makes the calls itself, which is also why
run_all.py can run it without spending any credits.

Lookup order per role: Clay first; if Clay did not return that role, Apollo; if
both miss, the field stays empty and we move on. Every attempt is recorded in
`contact_attempts`, so re-running never repeats a lookup that already happened.
Companies with an unresolved domain are skipped and the skip is recorded.

PRIVACY: only name, title and LinkedIn URL are stored. Emails are never looked up
and never exported.

PART B — OPENERS
One Haiku call per approved lead drafts a first line. Rules: under 40 words, refers
to the company's own filing, uses only facts we gave it, plain friendly language,
no product pitch. Enterprise leads are framed around the audit and remediation
timeline; mid-market leads around catching data issues early. A local check rejects
any opener that invents a number or sounds like a pitch (rejects go to `errors`).
"""

from __future__ import annotations

import csv
import json
import re
import sys

import common
import extract
import leads as leadlib
from common import log

HAIKU = "claude-haiku-4-5-20251001"
TOP_N_CONTACTS = 5
ROLES = ("finance_owner", "data_buyer")

# Title patterns, in priority order: the first pattern that matches wins, so a CFO
# is preferred over a Controller, and a Chief Data Officer over a data director.
ROLE_PATTERNS = {
    "finance_owner": [
        r"chief financial officer|\bcfo\b",
        r"\bcontroller\b|\bcomptroller\b|principal accounting officer|chief accounting officer",
    ],
    "data_buyer": [
        r"chief data|\bcdo\b|chief analytics",
        r"head of data|(vp|vice president|director)\b.{0,20}\bdata\b|data platform|"
        r"data engineering|head of analytics",
    ],
}
ROLE_LABEL = {"finance_owner": "CFO or Controller",
              "data_buyer": "Chief Data Officer / Head of Data / Data Platform"}


def pick_role(people: list[dict], role: str) -> dict | None:
    """Best person for a role from a list of {title,...}. Ignores 'former' titles."""
    for pattern in ROLE_PATTERNS[role]:
        rx = re.compile(pattern, re.I)
        for p in people:
            title = p.get("title") or ""
            if rx.search(title) and not re.search(r"\b(former|ex-|retired|interim)\b", title, re.I):
                return p
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Approved leads, and the contact lookup plan
# ─────────────────────────────────────────────────────────────────────────────

def approved_leads(conn) -> list[dict]:
    """Approved = auto-approved (>=0.9) or approved by a person. Best fit first."""
    status = {r["cik"]: dict(r) for r in conn.execute("SELECT * FROM v_lead_status")}
    out = []
    for lead in leadlib.load_leads(conn):
        s = status.get(lead["cik"])
        if s and s["status"] in ("approved_auto", "approved_manual"):
            lead.update(category=s["effective_category"], confidence=s["confidence"],
                        final_model=s["final_model"], needs_review=s["needs_review"],
                        review_status=s["status"])
            out.append(lead)
    return out


def next_step(conn, cik: str, role: str) -> str:
    """'done' | 'clay' | 'apollo' for one (company, role)."""
    if conn.execute("SELECT 1 FROM contacts WHERE cik=? AND role=?", (cik, role)).fetchone():
        return "done"
    tried = {r["source"]: r["outcome"] for r in conn.execute(
        "SELECT source, outcome FROM contact_attempts WHERE cik=? AND role=?", (cik, role))}
    if "none" in tried:
        return "done"                                   # skipped (e.g. no domain)
    if "clay" not in tried:
        return "clay"
    if "apollo" not in tried:
        return "apollo"
    return "done"                                       # both tried, both missed


def record_attempt(conn, cik, role, source, outcome, note=""):
    conn.execute(
        """INSERT INTO contact_attempts (cik, role, source, outcome, note, attempted_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT (cik, role, source) DO UPDATE SET
               outcome=excluded.outcome, note=excluded.note,
               attempted_at=excluded.attempted_at""",
        (cik, role, source, outcome, note, common.utcnow()))


def todo(conn, top_n: int) -> list[dict]:
    """What still needs looking up, for the top N approved leads by fit score."""
    plan = []
    for lead in sorted(approved_leads(conn), key=lambda l: -l["fit_score"])[:top_n]:
        domain = lead.get("domain")
        if not domain or lead.get("domain_confidence") == "unresolved":
            for role in ROLES:
                record_attempt(conn, lead["cik"], role, "none", "skipped_no_domain",
                               "domain unresolved; contact lookup skipped")
            conn.commit()
            plan.append({"cik": lead["cik"], "company": lead["company_name"],
                         "skipped": "no verified domain"})
            continue
        needs = {role: next_step(conn, lead["cik"], role) for role in ROLES}
        plan.append({"cik": lead["cik"], "company": lead["company_name"],
                     "domain": domain, "fit_score": lead["fit_score"],
                     "next": needs,
                     "titles": {r: ROLE_LABEL[r] for r in ROLES}})
    return plan


# ─────────────────────────────────────────────────────────────────────────────
# Ingest
# ─────────────────────────────────────────────────────────────────────────────

def save_contact(conn, cik, role, source, person: dict) -> None:
    conn.execute(
        """INSERT INTO contacts (cik, role, name, title, linkedin_url, source,
                                 name_masked, found_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT (cik, role) DO UPDATE SET
               name=excluded.name, title=excluded.title,
               linkedin_url=excluded.linkedin_url, source=excluded.source,
               name_masked=excluded.name_masked, found_at=excluded.found_at""",
        (cik, role, person.get("name"), person.get("title"), person.get("linkedin_url"),
         source, int(bool(person.get("name_masked"))), common.utcnow()))
    record_attempt(conn, cik, role, source, "found")


def ingest_records(conn, records: list[dict]) -> int:
    """
    Generic ingest: [{cik, role, source, outcome, name, title, linkedin_url,
    name_masked}]. Any 'email' key is ignored on purpose.
    """
    n = 0
    for r in records:
        cik, role, source = r["cik"].zfill(10), r["role"], r["source"]
        if role not in ROLES or source not in ("clay", "apollo"):
            log.warning("ignoring record with role=%r source=%r", role, source)
            continue
        if r.get("outcome") == "found":
            save_contact(conn, cik, role, source, r)
        else:
            record_attempt(conn, cik, role, source, "not_found", r.get("note", ""))
        n += 1
    conn.commit()
    return n


def ingest_clay(conn, path: str) -> int:
    """
    Parse a Clay 'Find People at Company' result file (a get-task-context dump),
    pick the CFO/Controller and the data buyer from the people Clay returned, and
    record found / not_found for each. Clay returns only the ~10 most senior
    people, so 'not found' here means 'not among them', which is why Apollo is the
    fallback rather than a conclusion.
    """
    by_domain = {m["domain"]: cik for cik, m in
                 json.loads(common.PROJECT_ROOT.joinpath("clay_domains.json").read_text()).items()
                 if m.get("domain")}
    raw = json.loads(open(path, encoding="utf-8").read())
    records = []
    for ent in raw["entities"]:
        domain = ent["inputs"].get("Company Domain")
        cik = by_domain.get(domain)
        enrich = next(iter(ent["enrichments"].values()))
        if not cik or enrich.get("state") != "completed" or not enrich.get("value"):
            continue
        value = json.loads(enrich["value"])
        key = next((k for k in value if k.startswith("Find people at company")), None)
        people = [{"name": p.get("fullName"), "title": p.get("jobTitle"),
                   "linkedin_url": p.get("linkedInUrl")}
                  for p in (value.get(key) or {}).get("people", [])] if key else []
        for role in ROLES:
            hit = pick_role(people, role)
            records.append({"cik": cik, "role": role, "source": "clay",
                            "outcome": "found" if hit else "not_found",
                            "note": "" if hit else f"not among the {len(people)} senior people Clay returned",
                            **(hit or {})})
    return ingest_records(conn, records)


# ─────────────────────────────────────────────────────────────────────────────
# Part B: openers
# ─────────────────────────────────────────────────────────────────────────────

OPENER_SYSTEM = """\
You write the first line of a cold outreach message. Rules:
- Under 40 words. One or two plain, friendly sentences.
- Refer to the company's own filing (name the form and the month, e.g. "your 10-K \
filed in August").
- Use ONLY facts present in the input. Do not invent numbers, names, tools, \
deadlines or events. Do not state a number that is not in the input.
- No product pitch: no mention of software, platforms, demos, calls or meetings.
- Framing depends on the category:
  enterprise: the audit and the remediation timeline of the weakness they disclosed.
  mid_market: catching data issues early, before they turn into a filing disclosure.
Return only the sentence(s), no quotation marks, no preface."""

BANNED = re.compile(r"\b(software|platform|solution|demo|book a|schedule a|call|meeting|"
                    r"our product|our tool|we help|we offer)\b", re.I)
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December")


def opener_input(lead: dict) -> dict:
    y, m, _ = lead["filing_date"].split("-")
    return {
        "company": lead["company_name"],
        "category": lead["category"],
        "weakness_type": lead["weakness_type"],
        "affected_area": lead["affected_area"],
        "evidence_quote_from_the_filing": lead["evidence_quote"],
        "filing": f"{lead['form_type']} filed in {MONTHS[int(m) - 1]} {y}",
    }


def check_opener(text: str, facts: dict) -> str | None:
    """Return a reason to reject the opener, or None if it passes."""
    words = len(text.split())
    if words >= 40:
        return f"{words} words (limit is under 40)"
    if BANNED.search(text):
        return "sounds like a pitch"
    blob = json.dumps(facts)
    for num in re.findall(r"\d+", text):
        if num not in blob:
            return f"contains a number not in the input: {num}"
    if not re.search(r"10-K|8-K|filing|annual report", text, re.I):
        return "does not refer to the filing"
    return None


class HaikuWriter:
    name = HAIKU

    def __init__(self):
        import anthropic
        self.client = anthropic.Anthropic(api_key=common.anthropic_api_key())

    def write(self, facts: dict, feedback: str | None = None) -> tuple[str, int, int]:
        content = json.dumps(facts, indent=1)
        if feedback:    # one corrective retry: say exactly what the last attempt got wrong
            content += f"\n\nYour previous attempt was rejected: {feedback}. Rewrite it, keeping it under 35 words."
        resp = self.client.messages.create(
            model=self.name, max_tokens=150, temperature=0, system=OPENER_SYSTEM,
            messages=[{"role": "user", "content": content}])
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return text.strip().strip('"'), resp.usage.input_tokens, resp.usage.output_tokens


class DryRunWriter:
    name = "dryrun-opener"

    def write(self, facts: dict, feedback: str | None = None) -> tuple[str, int, int]:
        frame = ("the audit and remediation timeline" if facts["category"] == "enterprise"
                 else "catching data issues early")
        return (f"Your {facts['filing']} mentions a {facts['weakness_type']} weakness "
                f"in {facts['affected_area']}, so I thought I would reach out about {frame}.", 0, 0)


# ─────────────────────────────────────────────────────────────────────────────

def contacts_text(conn, cik: str) -> str:
    rows = conn.execute("SELECT name, title FROM contacts WHERE cik=? ORDER BY role", (cik,)).fetchall()
    return "; ".join(f"{r['name']} ({r['title']})" for r in rows)


def main() -> int:
    parser = common.base_parser(__doc__)
    parser.add_argument("--dry-run", action="store_true", help="stand-in openers, no API calls")
    parser.add_argument("--max-spend", type=float, default=common.DEFAULT_PROJECT_CAP,
                        help="cumulative project spend ceiling in dollars")
    parser.add_argument("--force", action="store_true", help="redraft openers that already exist")
    parser.add_argument("--todo", action="store_true", help="print the contact lookups still needed")
    parser.add_argument("--ingest", metavar="FILE", help="JSON list of contact records")
    parser.add_argument("--ingest-clay", metavar="FILE", help="a Clay Find-People result file")
    args = parser.parse_args()

    common.setup_logging(args.verbose)
    common.ensure_dirs()
    conn = common.db(args.db)

    # ── Contact-plumbing commands: no spend, then exit ───────────────────────
    if args.todo:
        print(json.dumps(todo(conn, TOP_N_CONTACTS), indent=1))
        return 0
    if args.ingest or args.ingest_clay:
        n = (ingest_records(conn, json.loads(open(args.ingest).read())) if args.ingest
             else ingest_clay(conn, args.ingest_clay))
        log.info("ingested %d contact records", n)
        return 0

    with common.RunLogger(conn, "route", args) as run:
        leads = approved_leads(conn)
        held = conn.execute("SELECT status, COUNT(*) n FROM v_lead_status "
                            "WHERE status IN ('pending_review','skipped') GROUP BY status").fetchall()
        for r in held:
            log.info("held back (not routed): %d %s", r["n"], r["status"])
        if args.limit:
            leads = leads[: args.limit]
        run.records_in = len(leads)

        # Make sure skipped-for-no-domain is on record for any top-N lead.
        todo(conn, TOP_N_CONTACTS)

        writer = DryRunWriter() if args.dry_run else HaikuWriter()
        baseline, spend, written, rejected = common.spend_total(conn), 0.0, 0, 0

        for lead in leads:
            have = conn.execute("SELECT category, model FROM openers WHERE cik=?",
                                (lead["cik"],)).fetchone()
            # Reusable if drafted by a real model for the SAME category. A manual
            # re-categorisation in review.py changes the framing, so it redrafts.
            if (have and not args.force and have["category"] == lead["category"]
                    and not have["model"].startswith("dryrun")):
                continue

            facts = opener_input(lead)
            projected = extract.cost_of(HAIKU, 600, 100)
            if not args.dry_run and baseline + spend + projected > args.max_spend:
                log.warning("STOPPING: next call would cross the $%.2f project cap", args.max_spend)
                run.status = "stopped_max_spend"
                break

            try:
                text, tin, tout = writer.write(facts)
            except Exception as exc:    # noqa: BLE001
                if type(exc).__name__ in ("AuthenticationError", "PermissionDeniedError"):
                    log.error("STOPPED: the Anthropic API key was rejected. Put a valid key in "
                              ".env as ANTHROPIC_API_KEY and re-run; nothing was spent.")
                    run.status, run.notes = "failed", "API key rejected"
                    break
                common.log_error(conn, "route", "api_error", str(exc)[:500],
                                 accession=lead["cik"], model=writer.name)
                rejected += 1
                continue
            cost = 0.0 if writer.name.startswith("dryrun") else extract.cost_of(writer.name, tin, tout)
            spend += cost

            problem = check_opener(text, facts)
            if problem:
                # One retry, told what was wrong. Both attempts are billed and counted.
                try:
                    text, tin2, tout2 = writer.write(facts, feedback=problem)
                    spend += 0.0 if writer.name.startswith("dryrun") else extract.cost_of(writer.name, tin2, tout2)
                    tin, tout = tin + tin2, tout + tout2
                    cost = 0.0 if writer.name.startswith("dryrun") else extract.cost_of(writer.name, tin, tout)
                    problem = check_opener(text, facts)
                except Exception as exc:    # noqa: BLE001
                    problem = f"retry failed: {str(exc)[:120]}"
            if problem:
                common.log_error(conn, "route", "opener_rejected", problem,
                                 accession=lead["cik"], model=writer.name, raw_response=text)
                rejected += 1
                continue

            conn.execute(
                """INSERT INTO openers (cik, opener, category, model, word_count, in_tok,
                                        out_tok, cost_usd, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT (cik) DO UPDATE SET opener=excluded.opener,
                       category=excluded.category, model=excluded.model,
                       word_count=excluded.word_count, in_tok=excluded.in_tok,
                       out_tok=excluded.out_tok, cost_usd=excluded.cost_usd,
                       created_at=excluded.created_at""",
                (lead["cik"], text, lead["category"], writer.name, len(text.split()),
                 tin, tout, cost, common.utcnow()))
            # A success clears any earlier rejection for this lead, so `errors` only
            # holds problems that are still true.
            conn.execute("DELETE FROM errors WHERE stage='route' AND accession=?", (lead["cik"],))
            conn.commit()
            written += 1
            log.info("  opener for %-28s (%s, %d words)", lead["company_name"][:28],
                     lead["category"], len(text.split()))

        run.cost_usd = spend
        run.records_out = written

        # ── routed_leads.csv: enterprise first, then best fit ────────────────
        leads.sort(key=lambda l: (l["category"] != "enterprise", -l["fit_score"]))
        # A dry run must never overwrite the real file with stand-in openers.
        path = common.OUTPUT_DIR / ("routed_leads.dryrun.csv" if args.dry_run else "routed_leads.csv")
        cols = ["company", "ticker", "category", "confidence", "final_model", "needs_review",
                "fit_score", "weakness_type", "evidence_quote", "filing_url",
                "contacts", "opener"]
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            for l in leads:
                op = conn.execute("SELECT opener FROM openers WHERE cik=?", (l["cik"],)).fetchone()
                w.writerow({"company": l["company_name"], "ticker": l["ticker"],
                            "category": l["category"], "confidence": f"{l['confidence']:.2f}",
                            "final_model": l["final_model"],
                            "needs_review": "true" if l["needs_review"] else "false",
                            "fit_score": l["fit_score"], "weakness_type": l["weakness_type"],
                            "evidence_quote": l["evidence_quote"], "filing_url": l["filing_url"],
                            "contacts": contacts_text(conn, l["cik"]),
                            "opener": op["opener"] if op else ""})

        log.info("")
        log.info("STAGE 9 RESULTS")
        log.info("  approved leads routed      %4d", len(leads))
        log.info("  openers drafted this run   %4d   rejected %d   cost $%.4f", written, rejected, spend)
        log.info("  contacts on file           %4d", conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0])
        log.info("  wrote %s", path)

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
