#!/usr/bin/env python3
"""
STAGE 7 — classify.py

Decide whether each lead belongs to the ENTERPRISE sales motion or the
MID-MARKET motion, using two tiers of model so the expensive one is only paid
for when the cheap one is unsure.

    python classify.py --dry-run          # whole flow, no API calls, no cost
    python classify.py --limit 3          # try three leads first
    python classify.py                    # all leads

HOW THE TWO TIERS WORK
  1. Haiku reads the lead and answers {category, confidence, reasoning}.
  2. If Haiku's confidence is below 0.9, the SAME lead goes to Sonnet 5 and
     Sonnet's answer is kept. We record which model made the final call.
  Most leads should stay on Haiku. The expensive model is a second opinion for
  the ones where the signals disagree (e.g. a 230-person bank with a Chief Data
  Officer: small, but regulated and with formal data leadership).

WHAT THE MODEL SEES
Only facts we actually have: headcount, revenue, industry, regulatory exposure,
the weakness type and area, and the Clay signals. "Not seen" is passed along as
"unknown", never as "absent", because the Clay lookups only sample a company's
most senior people and a handful of job postings.

SPEND CAP
The cap is cumulative across the whole project (see common.spend_total). It is
checked before every call, and the run stops cleanly when the next call would
cross it.
"""

from __future__ import annotations

import json
import sys
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

import common
import extract                      # reuses pricing and the JSON-fence unwrapper
import leads as leadlib
from common import log

HAIKU = "claude-haiku-4-5-20251001"
SONNET = "claude-sonnet-5"
THRESHOLD = 0.9                     # below this, escalate (and later, human review)


# ─────────────────────────────────────────────────────────────────────────────
# Response schema. Pydantic is the boundary between "the model said something"
# and "we have a verdict": a category outside the two allowed values, or a
# confidence outside 0-1, is rejected into the errors table, never stored.
# ─────────────────────────────────────────────────────────────────────────────

class Verdict(BaseModel):
    category: Literal["enterprise", "mid_market"]
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = Field(min_length=1, max_length=500)


SYSTEM_PROMPT = """\
You classify sales leads for a company that sells DATA QUALITY software. Each lead \
is a public company that disclosed a material weakness in its financial controls \
tied to data accuracy, completeness or reconciliation. Decide which sales motion fits:

- enterprise: a long, multi-stakeholder sale into a sizeable data organization.
- mid_market: a shorter sale to a small team, often one or two buyers.

Guidance:
- Very small companies (for example under 100 employees) with tiny data teams \
usually buy like mid-market, even though they filed a material weakness.
- Large companies, and regulated companies (banks, insurers, healthcare, pharma) \
with formal data leadership such as a Chief Data Officer, are enterprise.
- Treat size, revenue and regulation as evidence to weigh, not as hard cutoffs. \
Signals can disagree (a small but regulated bank with a CDO); lower your \
confidence when they do.
- "none seen" or "not collected" means UNKNOWN, not absent. The lookups only \
sampled the most senior people and a few job postings. Do not infer that a \
company lacks a data team or tooling from silence.
- Use only the facts provided. If a key fact such as headcount is missing, say so \
and lower your confidence.
- Reserve confidence of 0.9 or more for leads where the signals clearly agree.

Return ONLY valid JSON, no markdown and no commentary:
{"category": "enterprise" | "mid_market", "confidence": 0.0-1.0, \
"reasoning": "one sentence"}"""


def lead_facts(lead: dict) -> dict:
    """The compact fact sheet sent to the model. Every token here is paid for."""
    if lead.get("cdo_title"):
        leadership = f"{lead['cdo_title']} (found)"
    elif lead.get("people_sampled"):
        leadership = (f"none seen among {lead['people_sampled']} senior people sampled "
                      "(unknown, not proof of absence)")
    else:
        leadership = "not collected"

    stack = sorted({t for k in ("warehouse_signals", "tooling_signals",
                                "dq_tool_signals", "catalog_signals")
                    for t in (lead.get(k) or {})})
    return {
        "company": lead["company_name"],
        "employees": lead.get("headcount"),
        "annual_revenue_usd": lead.get("revenue"),
        "industry": lead.get("industry"),
        "regulatory_exposure": lead.get("regulatory_exposure"),
        "weakness_type": lead["weakness_type"],
        "affected_area": lead["affected_area"],
        "weakness_already_remediated": bool(lead["is_remediated"]),
        "data_leadership": leadership,
        "data_stack_mentions": stack or "none seen in sampled job postings (unknown)",
    }


# ─────────────────────────────────────────────────────────────────────────────
# Backends
# ─────────────────────────────────────────────────────────────────────────────

class AnthropicTier:
    """One model tier. Returns (parsed_json, input_tokens, output_tokens)."""

    def __init__(self, model: str):
        import anthropic            # imported here so --dry-run needs no SDK/key
        self.name = model
        self.client = anthropic.Anthropic(api_key=common.anthropic_api_key())

    def run(self, facts: dict) -> tuple[dict, int, int]:
        kwargs = {
            "model": self.name,
            "max_tokens": 300,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": json.dumps(facts, indent=1)}],
        }
        # Same per-model rules learned in Stage 3: Haiku accepts temperature (so
        # answers are reproducible); Sonnet 5 rejects it with a 400 and thinks by
        # default, which a short classification neither needs nor should pay for.
        if self.name.startswith("claude-haiku"):
            kwargs["temperature"] = 0
        elif self.name.startswith(("claude-sonnet-5", "claude-opus")):
            kwargs["thinking"] = {"type": "disabled"}

        resp = self.client.messages.create(**kwargs)
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return (extract.parse_json_response(text),
                resp.usage.input_tokens, resp.usage.output_tokens)


class DryRunTier:
    """
    A deterministic stand-in so the whole stage can be exercised for $0.

    The 'haiku' stub is deliberately unsure about mid-sized companies, so the
    escalation path actually runs; the 'sonnet' stub is a little more decisive.
    It is a plumbing test, not a classifier.
    """

    def __init__(self, tier: str):
        self.tier = tier
        self.name = f"dryrun-{tier}"

    def run(self, facts: dict) -> tuple[dict, int, int]:
        hc = facts["employees"]
        regulated = facts["regulatory_exposure"] == "High"
        has_cdo = "(found)" in facts["data_leadership"]
        if hc is not None and hc >= 1000:
            cat, conf = "enterprise", 0.95
        elif hc is not None and hc < 100:
            cat, conf = "mid_market", 0.93
        elif regulated and has_cdo:
            cat, conf = "enterprise", 0.70 if self.tier == "haiku" else 0.82
        else:
            cat, conf = "mid_market", 0.72 if self.tier == "haiku" else 0.85
        return ({"category": cat, "confidence": conf,
                 "reasoning": f"dry-run stub ({self.tier}): headcount={hc}"}, 0, 0)


# ─────────────────────────────────────────────────────────────────────────────

# A rejected API key (HTTP 401/403) is not a problem with one lead: every later call
# would fail the same way. validated() records it here and the main loop stops.
FATAL: list[str] = []


def validated(conn, tier, facts: dict, lead: dict):
    """
    Run one tier and validate. Returns (Verdict|None, in_tok, out_tok, cost).

    A malformed response is logged to `errors` and reported as None. It was still
    billed, so tokens and cost are returned either way for honest accounting.
    """
    try:
        raw, tin, tout = tier.run(facts)
    except Exception as exc:        # noqa: BLE001 - one bad lead must not stop the run
        if type(exc).__name__ in ("AuthenticationError", "PermissionDeniedError"):
            FATAL.append(str(exc)[:300])
            return None, 0, 0, 0.0
        common.log_error(conn, "classify", "api_error", str(exc)[:500],
                         accession=lead["cik"], model=tier.name)
        return None, 0, 0, 0.0

    cost = 0.0 if tier.name.startswith("dryrun") else extract.cost_of(tier.name, tin, tout)
    try:
        return Verdict(**raw), tin, tout, cost
    except (ValidationError, TypeError) as exc:
        # For this stage the `accession` column of `errors` holds the CIK.
        common.log_error(conn, "classify", "pydantic_validation", str(exc)[:500],
                         accession=lead["cik"], model=tier.name,
                         raw_response=json.dumps(raw)[:2000])
        return None, tin, tout, cost


def main() -> int:
    parser = common.base_parser(__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="no API calls, no cost: deterministic stand-in models")
    parser.add_argument("--max-spend", type=float, default=common.DEFAULT_PROJECT_CAP,
                        help="cumulative project spend ceiling in dollars "
                             f"(default {common.DEFAULT_PROJECT_CAP:.2f}), counting "
                             "everything already spent by every stage")
    parser.add_argument("--threshold", type=float, default=THRESHOLD,
                        help=f"escalate to Sonnet below this confidence (default {THRESHOLD})")
    parser.add_argument("--force", action="store_true",
                        help="re-classify leads that already have a real verdict")
    args = parser.parse_args()

    common.setup_logging(args.verbose)
    conn = common.db(args.db)

    haiku = DryRunTier("haiku") if args.dry_run else AnthropicTier(HAIKU)
    sonnet = DryRunTier("sonnet") if args.dry_run else AnthropicTier(SONNET)

    with common.RunLogger(conn, "classify", args) as run:
        todo = leadlib.load_leads(conn)

        if not args.force:
            # A dry-run verdict is a placeholder, never "done": a real run replaces it.
            done = {r["cik"] for r in conn.execute(
                "SELECT cik FROM classified WHERE final_model NOT LIKE 'dryrun%'")}
            before = len(todo)
            todo = [l for l in todo if l["cik"] not in done]
            if before != len(todo):
                log.info("skipping %d already classified (use --force to redo)",
                         before - len(todo))
        if args.limit:
            todo = todo[: args.limit]

        run.records_in = len(todo)
        baseline = common.spend_total(conn)
        log.info("leads=%d  tiers: %s -> %s below %.2f  cap=$%.2f (already spent $%.4f)%s",
                 len(todo), haiku.name, sonnet.name, args.threshold,
                 args.max_spend, baseline, "  [DRY RUN]" if args.dry_run else "")

        spend = 0.0
        stayed = escalated = failed = 0
        cost = {"haiku": 0.0, "sonnet": 0.0}
        flips = 0                                   # Sonnet disagreed with Haiku

        for i, lead in enumerate(todo, 1):
            facts = lead_facts(lead)

            # Budget check BEFORE the call, using a generous token estimate.
            projected = 0.0 if args.dry_run else extract.cost_of(haiku.name, 900, 120)
            if not args.dry_run and baseline + spend + projected > args.max_spend:
                log.warning("STOPPING: next call would cross the $%.2f project cap "
                            "(spent $%.4f overall). Progress so far is saved.",
                            args.max_spend, baseline + spend)
                run.status = "stopped_max_spend"
                break

            hv, h_in, h_out, h_cost = validated(conn, haiku, facts, lead)
            spend += h_cost
            cost["haiku"] += h_cost
            if FATAL:
                break
            if hv is None:
                failed += 1                         # logged to errors; no verdict stored
                continue

            final, final_model = hv, haiku.name
            sv = None
            s_in = s_out = 0
            s_cost = 0.0
            did_escalate = hv.confidence < args.threshold

            if did_escalate:
                projected = 0.0 if args.dry_run else extract.cost_of(sonnet.name, 900, 120)
                if not args.dry_run and baseline + spend + projected > args.max_spend:
                    log.warning("cap reached before Sonnet re-check of %s; keeping "
                                "Haiku's answer (it will go to review)",
                                lead["company_name"])
                else:
                    sv, s_in, s_out, s_cost = validated(conn, sonnet, facts, lead)
                    if FATAL:
                        break
                    spend += s_cost
                    cost["sonnet"] += s_cost
                    if sv is not None:
                        # The spec: keep Sonnet's answer and record who made the call.
                        final, final_model = sv, sonnet.name
                        flips += int(sv.category != hv.category)
                    # If Sonnet's reply was malformed, Haiku's (low-confidence)
                    # answer stands and lands in the review queue on its own.
                escalated += 1
            else:
                stayed += 1

            conn.execute(
                """
                INSERT INTO classified (
                    cik, company_name, category, confidence, reasoning, final_model,
                    haiku_category, haiku_confidence, haiku_reasoning,
                    sonnet_category, sonnet_confidence, escalated,
                    haiku_in_tok, haiku_out_tok, haiku_cost,
                    sonnet_in_tok, sonnet_out_tok, sonnet_cost, classified_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (cik) DO UPDATE SET
                    company_name=excluded.company_name, category=excluded.category,
                    confidence=excluded.confidence, reasoning=excluded.reasoning,
                    final_model=excluded.final_model,
                    haiku_category=excluded.haiku_category,
                    haiku_confidence=excluded.haiku_confidence,
                    haiku_reasoning=excluded.haiku_reasoning,
                    sonnet_category=excluded.sonnet_category,
                    sonnet_confidence=excluded.sonnet_confidence,
                    escalated=excluded.escalated,
                    haiku_in_tok=excluded.haiku_in_tok, haiku_out_tok=excluded.haiku_out_tok,
                    haiku_cost=excluded.haiku_cost,
                    sonnet_in_tok=excluded.sonnet_in_tok, sonnet_out_tok=excluded.sonnet_out_tok,
                    sonnet_cost=excluded.sonnet_cost, classified_at=excluded.classified_at
                """,
                (lead["cik"], lead["company_name"], final.category, final.confidence,
                 final.reasoning, final_model,
                 hv.category, hv.confidence, hv.reasoning,
                 sv.category if sv else None, sv.confidence if sv else None,
                 int(did_escalate), h_in, h_out, h_cost, s_in, s_out, s_cost,
                 common.utcnow()))
            conn.commit()

            log.info("  [%d/%d] %-30s %-10s %.2f  via %s%s", i, len(todo),
                     lead["company_name"][:30], final.category, final.confidence,
                     "sonnet" if final_model == sonnet.name else "haiku",
                     f"  (haiku said {hv.category} {hv.confidence:.2f})" if did_escalate else "")

        run.records_out = stayed + escalated
        run.cost_usd = spend
        if FATAL:
            run.status, run.notes = "failed", "API key rejected: " + FATAL[0]
            log.error("STOPPED: the Anthropic API key was rejected (%s). Put a valid key in "
                      ".env as ANTHROPIC_API_KEY and re-run; nothing was spent.", FATAL[0][:90])

        log.info("")
        log.info("STAGE 7 RESULTS")
        log.info("  stayed on Haiku               %4d   cost $%.4f", stayed, cost["haiku"])
        log.info("  escalated to Sonnet           %4d   cost $%.4f  (Haiku's own call on "
                 "these is counted above)", escalated, cost["sonnet"])
        log.info("  Sonnet changed Haiku's answer %4d", flips)
        log.info("  malformed -> errors table     %4d", failed)
        log.info("  THIS RUN                      $%.4f   project total $%.4f of $%.2f cap",
                 spend, baseline + spend, args.max_spend)

    conn.close()
    return 2 if FATAL else 0


if __name__ == "__main__":
    sys.exit(main())
